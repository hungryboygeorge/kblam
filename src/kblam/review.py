"""`.kblam/review.jsonl` and the commands around it: check, check --pending, audit, resolve (SPEC §6.4,
§6.5, §7; M5).

One JSON object per line, one line per item. A `review` item is a verdict that fired in review mode
(or a reject verdict found on a finding already in the tree); a `rejected` item is a decider reject
verdict that refused a `put` (§6.4) — its finding is staged, so it is not in the tree and never
fails `validate`; an `unchecked` item is a finding whose check could not get an answer to every
decider question. An open review or unchecked item makes `kblam validate` fail. Items close
automatically when a side's fingerprint changes (the put of the edited finding re-checks the
pair), by `kblam resolve --distinct`, or, for unchecked items, when a check of that finding gets
every answer. A rejected item closes when a put of its finding succeeds or its staged fingerprint
changes. `kblam resolve` also records a resolution in the committed kblam.resolutions.jsonl
(resolutions.py), keyed by the sides' state hashes, which every later check honours.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from kblam import resolutions
from kblam.check import (CONFLICT, QUANTITY_CONFLICT, RESTATES, REVISION, SAME_FACT, Checker, CheckResult,
                         Verdict, not_raised_rule)
from kblam.config import Config
from kblam.finding import (FILENAME_RE, ID_RE, Finding, fingerprint, fingerprint_as, id_number, is_v1_fingerprint,
                           parse_finding)
from kblam.decider import CACHE_NAME, PairCache, Side
from kblam.view import KBView, load_view
from kblam.writes import locked

REVIEW_NAME = "review.jsonl"
# §6.4: the decider verdicts that refuse a write. `quantity_conflict` is code, not the decider, and records nothing.
DECIDER_REJECTS = (SAME_FACT, CONFLICT, REVISION)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ReviewError(Exception):
    """A review-workflow request that cannot be carried out; the message says what to do instead."""


@dataclass
class ReviewItem:
    id: str
    kind: str                       # review | rejected | unchecked
    status: str                     # open | closed
    new_id: str
    new_fp: str
    existing_id: str | None = None  # review and rejected items on a pair
    existing_fp: str | None = None
    verdict: str | None = None      # review and rejected items
    winner: str | None = None
    p: float | None = None
    confidence: float | None = None
    noul: float | None = None
    message: str = ""
    created: str = ""
    closed: str | None = None
    close_reason: str | None = None
    # M6.10: each side's state hash (SPEC §6.5), so a resolution can be recorded for a side that is
    # not in the tree (a rejected item's staged finding); and, for a rejected item closed by a put,
    # the fingerprint that went in (`kblam items --reworded`, SPEC §7). None in items written earlier.
    new_state: str | None = None
    existing_state: str | None = None
    closed_fp: str | None = None

    @property
    def open(self) -> bool:
        return self.status == "open"

    def close(self, reason: str) -> None:
        self.status, self.closed, self.close_reason = "closed", _now(), reason

    def describe(self, withdrawable: bool = False) -> str:
        if self.kind == "unchecked":
            return (f"unchecked {self.id} {self.new_id}: {self.message}; run kblam check --pending once the "
                    f"decision model is reachable")
        who = self.new_id + (f" vs {self.existing_id}" if self.existing_id else "")
        scores = ", ".join(f"{k} {v:.2f}" for k, v in (("p", self.p), ("confidence", self.confidence),
                                                       ("noul", self.noul)) if v is not None)
        shown = f"{self.verdict} {who}" + (f" ({scores})" if scores else "")
        # §6.4: a pair is misread when its findings state distinct facts, a revision item when its
        # finding states a fact directly
        misread = (f"{self.new_id} states a fact directly rather than correcting an earlier claim"
                   if self.verdict == REVISION else "the two findings state distinct facts")
        stop = "" if self.message.endswith((".", "?", "!")) else "."  # a message may be whole sentences
        if self.kind == "rejected":
            if withdrawable:
                return (f"rejected {self.id} {shown}: {self.message}{stop} The put was refused, and {self.new_id} "
                        f"is no longer staged: send {self.id} to the librarian, which closes it only when "
                        f"{self.new_id} will not be installed "
                        f"(kblam resolve {self.id} --withdrawn \"<reason>\")")
            return (f"rejected {self.id} {shown}: {self.message}{stop} The put was refused: send {self.id} to the "
                    f"librarian, which resolves it only when {misread} "
                    f"(kblam resolve {self.id} --distinct \"<reason>\")")
        if self.verdict == QUANTITY_CONFLICT:
            return (f"review {self.id} {shown}: {self.message}{stop} Edit a finding: if the two findings measure "
                    f"different things, rename the quantity in one of them; otherwise make them give one value")
        if self.verdict == REVISION:
            return (f"review {self.id} {shown}: {self.message}{stop} Edit a finding, or if {misread}: "
                    f"kblam resolve {self.id} --distinct \"<reason>\"")
        return (f"review {self.id} {shown}: {self.message}{stop} Edit a finding, or if they are distinct: "
                f"kblam resolve {self.id} --distinct \"<reason>\"")


def _short_hash(parts: list) -> str:
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()[:8]


def item_id_of(item: ReviewItem) -> str:
    """The ID a check gives an item on these sides at these fingerprints (`_item_id`, `unchecked_item`).
    kblam upgrade gives a re-keyed item this ID, so a later check raising it finds it (SPEC §6.4, §7)."""
    if item.kind == "unchecked":
        return "U-" + _short_hash([item.new_id, item.new_fp])
    return "R-" + _short_hash([item.verdict, item.existing_id, item.existing_fp, item.new_id, item.new_fp])


def _item_id(v: Verdict) -> str:
    """§6.4: the verdict and both (ID, fingerprint) sides, so raising an open item again does not
    duplicate it. A rejected item hashes the same parts as the review item for that pair."""
    return "R-" + _short_hash([v.verdict, v.existing_id, v.existing_fp, v.new_id, v.new_fp])


def review_item(v: Verdict) -> ReviewItem:
    return ReviewItem(_item_id(v), "review", "open", v.new_id, v.new_fp, v.existing_id, v.existing_fp, v.verdict,
                      v.winner, v.p, v.confidence, v.noul, v.message, _now(),
                      new_state=v.new_state, existing_state=v.existing_state)


def rejected_item(v: Verdict) -> ReviewItem:
    """A decider reject verdict that refused a `put` (§6.4). The finding is staged, so this item is
    recorded and printed but never fails `validate`; only a put of the finding closes it. It carries
    the sides' state hashes, so it can be resolved while its finding is not in the tree."""
    return ReviewItem(_item_id(v), "rejected", "open", v.new_id, v.new_fp, v.existing_id, v.existing_fp, v.verdict,
                      v.winner, v.p, v.confidence, v.noul, v.message, _now(),
                      new_state=v.new_state, existing_state=v.existing_state)


def unchecked_item(result: CheckResult) -> ReviewItem:
    item_id = "U-" + _short_hash([result.finding_id, result.fingerprint])
    reasons = sorted({line.split(": ", 1)[-1] for line in result.unavailable})
    message = (f"the decision model could not answer {len(result.unavailable)} question(s) for this finding "
               f"({'; '.join(reasons)})")
    return ReviewItem(item_id, "unchecked", "open", result.finding_id, result.fingerprint, message=message,
                      created=_now())


# --- the file ---------------------------------------------------------------------------------


def _path(cfg: Config):
    return cfg.state_dir / REVIEW_NAME


def load_items(cfg: Config) -> list[ReviewItem]:
    path = _path(cfg)
    if not path.is_file():
        return []
    items = []
    fields = set(ReviewItem.__dataclass_fields__)
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            if not isinstance(record, dict) or not fields >= set(record):
                raise ValueError("not a review item")
            items.append(ReviewItem(**record))
        except (ValueError, TypeError) as exc:
            raise ReviewError(f".kblam/{REVIEW_NAME}:{number} cannot be read ({exc}); it is written only by "
                              f"kblam, so restore it or delete the line and run kblam check") from None
    return items


def save_items(cfg: Config, items: list[ReviewItem]) -> None:
    from kblam.store import atomic_write  # avoid an import cycle

    text = "".join(json.dumps(asdict(i), sort_keys=True, ensure_ascii=False) + "\n" for i in items)
    atomic_write(_path(cfg), text.encode("utf-8"))


def current_fingerprints(view: KBView) -> dict[str, str]:
    """Fingerprint of each finding whose ID is used once and which parses."""
    counts: dict[str, int] = {}
    for f in view.findings:
        counts[f.file_id] = counts.get(f.file_id, 0) + 1
    separator = view.cfg.scope_separator
    return {f.file_id: fingerprint(f, separator) for f in view.findings if f.ok and counts[f.file_id] == 1}


def reconcile(items: list[ReviewItem], fps: dict[str, str]) -> None:
    """Close open items whose findings no longer have the fingerprints the item was raised at. A
    rejected item is left alone: its finding is staged, so it is never in `fps`, and put closes it."""
    for item in items:
        if not item.open or item.kind == "rejected":
            continue
        for side, fp in ((item.new_id, item.new_fp), (item.existing_id, item.existing_fp)):
            if side is not None and fps.get(side) != fp:
                item.close(f"{side} changed" if side in fps else f"{side} is no longer in the KB")
                break


def open_items(cfg: Config, view: KBView) -> list[ReviewItem]:
    """Open review and unchecked items against the tree in `view` (read-only: auto-closing is not
    written back). Rejected items are not against the tree and never fail `validate`."""
    items = load_items(cfg)
    reconcile(items, current_fingerprints(view))
    return [i for i in items if i.open and i.kind != "rejected"]


def _claim_lines(cfg: Config, item: ReviewItem, view: KBView, finding_id: str, then_state: str,
                 cache: dict) -> list[str]:
    """One side's claim at the state the pair was resolved at, and now. `cache` is keyed by (finding ID,
    state hash) and kept for one command, so each git walk runs at most once per command. git never makes
    the command fail: a walk that cannot run prints the "unknown" line (the ack precedent, SPEC §7)."""
    from kblam.gitdir import git_common_dir  # a filesystem read, like the hook's fast path
    from kblam.store import GitUnavailable, claim_at_state  # avoid an import cycle: store imports review

    key = (finding_id, then_state)
    if key not in cache:
        try:
            cache[key] = claim_at_state(cfg, finding_id, then_state)
        except Exception as exc:  # any git failure degrades the display; it never fails put, check or items
            cache[key] = exc
    then = cache[key]
    if isinstance(then, Exception):
        if isinstance(then, GitUnavailable) and git_common_dir(cfg.repo_root) is None:
            lines = [f"{finding_id} claim then: unknown, because the knowledge base is not in a git repository"]
        else:
            lines = [f"{finding_id} claim then: unknown, because git could not be read ({then})"]
    elif then is None:
        lines = [f"{finding_id} claim then: not in the history of HEAD (that version was never committed)"]
    else:
        lines = [f"{finding_id} claim then: \"{then}\""]
    if item.kind == "rejected" and finding_id == item.new_id:
        lines.append(f"{finding_id} claim now: the staged version that was refused")  # no tree copy exists
    else:
        installed = [f for f in view.findings if f.file_id == finding_id]
        if len(installed) == 1:
            lines.append(f"{finding_id} claim now: \"{installed[0].claim}\"")
        elif installed:  # a merge of two clones can leave two files with one ID: neither is "the" finding
            lines.append(f"{finding_id} claim now: unknown, because {len(installed)} findings have this ID; "
                         f"kblam validate names them")
        else:
            lines.append(f"{finding_id} claim now: not in the knowledge base")
    return lines


def history_lines(cfg: Config, item: ReviewItem, view: KBView, ledger: list[resolutions.Resolution],
                  cache: dict) -> list[str]:
    """How the pair `item` raises was resolved earlier, and the claim each side changed from (SPEC §6.4,
    M6.12): [] for an item that is not open, is not on a pair, or whose pair was never resolved distinct.
    `ledger` is kblam.resolutions.jsonl in file order; `cache` is kept for one command. Never raises: a git
    failure becomes the "unknown" line, and the caller's exit status is unchanged."""
    if item.kind not in ("review", "rejected") or not item.open or item.existing_id is None:
        return []
    earlier = resolutions.earlier_distinct(ledger, item.new_id, item.existing_id)
    if earlier is None:
        return []
    lines = [f"earlier: {item.new_id} and {item.existing_id} were resolved as distinct on {earlier.date} "
             f"(UTC): \"{earlier.reason}\""]
    resolved_states = {side[0]: side[1] for side in earlier.sides}
    for finding_id, state in ((item.new_id, item.new_state), (item.existing_id, item.existing_state)):
        if state is None or resolved_states.get(finding_id) == state:
            continue  # item written before M6.10, or the side's claim and scope are as they were then
        lines += _claim_lines(cfg, item, view, finding_id, resolved_states[finding_id], cache)
    return lines


@dataclass
class Recorded:
    result: CheckResult
    opened: list[ReviewItem]           # review items open for this result's verdicts
    unchecked: ReviewItem | None
    closed: list[ReviewItem] = field(default_factory=list)  # items a not-raised rule closed


def record(cfg: Config, view: KBView, results: list[CheckResult], *, reject_as_review: bool) -> list[Recorded]:
    """Write what checks found into review.jsonl; call under the lock, with `view` the tree as it now is.

    Review-mode verdicts become review items; reject verdicts too when `reject_as_review` (the finding
    is already in the tree). A result missing any answer opens an unchecked item; a complete one
    closes the finding's unchecked items and is remembered in pairs.sqlite for `kblam check`.

    The file is a log (SPEC §6.4, M6.12): at most one open line per item ID, and a closed line is never
    replaced or dropped, so a re-raise whose ID has only closed lines appends a new open line after them.
    """
    cache = PairCache(cfg.state_dir / CACHE_NAME)
    items = load_items(cfg)
    findings = _findings_by_id(view)
    out = []
    for result in results:
        opened = []
        closed = []
        for verdict in result.verdicts:
            if verdict.mode == "reject" and not reject_as_review:
                continue
            item = review_item(verdict)
            previous = next((i for i in items if i.id == item.id and i.open), None)
            if previous is not None and previous.kind == item.kind:
                item = previous
            else:
                if previous is not None:  # an open line of another kind at this ID: close it, keep the record
                    previous.close(f"superseded by a later item at {item.new_fp[:12]}, never adjudicated")
                items.append(item)
            opened.append(item)
        for rule in result.not_raised:  # the pair's shape now rules the verdict out (§6.4, M6.12)
            previous = next((i for i in items if i.id == review_item(rule.verdict).id and i.open), None)
            if previous is None or previous.kind != "review":
                continue
            previous.close(f"not raised any more: {rule.why}")
            rule.closed_id = previous.id
            closed.append(previous)
        closed_here = {id(i) for i in closed}
        for item in items:  # the item's own direction closes too, whichever of the pair was put (M6.12)
            if not (item.open and item.kind == "review" and item.verdict == RESTATES
                    and item.existing_id is not None):
                continue
            if result.finding_id not in (item.new_id, item.existing_id) or id(item) in closed_here:
                continue
            existing, new = findings.get(item.existing_id), findings.get(item.new_id)
            if existing is None or new is None:  # missing, or the ID is ambiguous: no rule to evaluate
                continue
            rule = not_raised_rule(cfg, existing, new)
            if rule is None:
                continue
            item.close(f"not raised any more: {rule[1]}")
            closed.append(item)
            closed_here.add(id(item))
            pair = {item.new_id, item.existing_id}
            for stated in result.not_raised:  # one printed line: the sentence says it closed the item
                if stated.closed_id is None and {stated.verdict.new_id, stated.verdict.existing_id} == pair:
                    stated.closed_id = item.id
                    break
        unchecked = None
        if result.unavailable:
            unchecked = unchecked_item(result)
            previous = next((i for i in items if i.id == unchecked.id and i.open), None)
            if previous is not None and previous.kind == "unchecked":
                previous.message = unchecked.message  # the latest failure's reason
                unchecked = previous
            else:
                if previous is not None:
                    previous.close(f"superseded by a later item at {unchecked.new_fp[:12]}, never adjudicated")
                items.append(unchecked)
        else:
            for item in items:
                if item.open and item.kind == "unchecked" and item.new_id == result.finding_id:
                    item.close("checked")
            if result.decider_enabled:
                cache.mark_checked(result.finding_id, result.fingerprint)
        out.append(Recorded(result, opened, unchecked, closed))
    reconcile(items, current_fingerprints(view))
    save_items(cfg, items)
    return out


def record_rejected(cfg: Config, check: CheckResult) -> list[ReviewItem]:
    """`put` was refused by the decider check (§6.4): record each rejecting verdict as a rejected item and
    close the finding's open rejected items raised at another fingerprint of the staged file. An item
    already open on the same verdict, pair and kind is left as it stands, except that one recorded before
    M6.10 gains the sides' state hashes, which resolving it needs; an open line of another kind at the
    same ID (`check` or `audit` raised its review item for a finding still in the tree) is left as it
    stands too: a refused put records nothing over it.

    The file is a log: a closed line is never replaced, so a refused put whose item was closed before
    appends a new rejected item. A `quantity_conflict` records nothing. Call under the lock; `findings/`
    is untouched."""
    items = load_items(cfg)
    reopened, closed, stamped = [], [], False
    for verdict in check.verdicts:
        if verdict.mode != "reject" or verdict.verdict not in DECIDER_REJECTS:
            continue
        item = rejected_item(verdict)
        previous = next((i for i in items if i.id == item.id and i.open), None)
        if previous is not None and previous.kind == "rejected":
            item = previous  # the same verdict on the same pair at the same fingerprints
            if item.new_state is None:  # recorded before M6.10: add what kblam resolve records (§6.4)
                item.new_state, item.existing_state, stamped = verdict.new_state, verdict.existing_state, True
        elif previous is not None:
            # An open line of another kind at this ID was raised by a check for a finding still in the tree;
            # a refused put replaces nothing, so it stays exactly as it stands.
            continue
        else:
            items.append(item)
            reopened.append(item)
    for item in items:
        if (item.open and item.kind == "rejected" and item.new_id == check.finding_id
                and item.new_fp != check.fingerprint):
            item.close(f"superseded by a later item at {check.fingerprint[:12]}, never adjudicated"
                       if is_v1_fingerprint(item.new_fp) else "the staged finding changed")
            closed.append(item)
    if reopened or closed or stamped:
        save_items(cfg, items)
    return reopened


def close_rejected(cfg: Config, finding_id: str, fp: str) -> list[ReviewItem]:
    """A successful `put` of `finding_id` closes its open rejected items (§6.4), recording `fp`, the fingerprint
    that went in, as each item's `closed_fp`: `kblam items --reworded` compares it with the one rejected (§7)."""
    items = load_items(cfg)
    closed = []
    for item in items:
        if item.open and item.kind == "rejected" and item.new_id == finding_id:
            item.close(f"{finding_id} was put")
            item.closed_fp = fp
            closed.append(item)
    if closed:
        save_items(cfg, items)
    return closed


def close_items_on(cfg: Config, finding_id: str, reason: str,
                   items: list[ReviewItem] | None = None) -> list[ReviewItem]:
    """Close every open review, rejected and unchecked item with `finding_id` on either side, for `reason`:
    `kblam rm` removed the finding, so nothing about it is left to decide (§7). `items` is the file as the
    caller read it under the lock (read again when None). Call under the lock."""
    items = load_items(cfg) if items is None else items
    closed = []
    for item in items:
        if item.open and finding_id in (item.new_id, item.existing_id):
            item.close(reason)
            closed.append(item)
    if closed:
        save_items(cfg, items)
    return closed


# --- commands ---------------------------------------------------------------------------------


def _findings_by_id(view: KBView) -> dict:
    fps = current_fingerprints(view)
    return {f.file_id: f for f in view.findings if f.file_id in fps}


def check_findings(cfg: Config, ids: list[str] | None, *, command: str = "check",
                   client_factory=None) -> list[Recorded]:
    """`kblam check [F-…]`: check the named findings, or every finding with no complete check at its
    current fingerprint. Nothing under findings/ is written."""
    view = load_view(cfg)
    by_id = _findings_by_id(view)
    if ids:
        for finding_id in ids:
            if not ID_RE.match(finding_id):
                raise ReviewError(f"{finding_id!r} is not a finding ID like F-0137")
            if finding_id not in by_id:
                raise ReviewError(f"{finding_id} is not a readable finding in {cfg.findings_dir}/; run kblam validate")
        targets = [by_id[i] for i in dict.fromkeys(ids)]
    with Checker(cfg, client_factory) as checker:
        if not ids:
            targets = [f for f in by_id.values()
                       if not checker.cache.was_checked(f.file_id, fingerprint(f, cfg.scope_separator))]
        results = [checker.check(view, f, command) for f in targets]  # the decider is asked outside the lock
    with locked(cfg, command, mutating=False):
        return record(cfg, load_view(cfg), results, reject_as_review=True)


def check_pending(cfg: Config, *, client_factory=None) -> list[Recorded]:
    """`kblam check --pending`: re-run the check of each finding with an open unchecked item."""
    view = load_view(cfg)
    by_id = _findings_by_id(view)
    pending = [i.new_id for i in open_items(cfg, view) if i.kind == "unchecked"]
    targets = [by_id[i] for i in dict.fromkeys(pending) if i in by_id]
    with Checker(cfg, client_factory) as checker:
        results = [checker.check(view, f, "check --pending") for f in targets]
    with locked(cfg, "check --pending", mutating=False):
        return record(cfg, load_view(cfg), results, reject_as_review=True)


def audit(cfg: Config, *, client_factory=None, progress=None) -> list[Recorded]:
    """`kblam audit`: ask the candidate pairs with no cache entry for the current state hashes, model
    and each question's prompt id (§6.5), and record what fires. `progress(phase, done, total)`
    reports the asking."""
    view = load_view(cfg)
    with Checker(cfg, client_factory) as checker:
        results = checker.audit(view, progress=progress)
    with locked(cfg, "audit", mutating=False):
        return record(cfg, load_view(cfg), results, reject_as_review=True)


def _state_in_tree(cfg: Config, item: ReviewItem, findings: dict[str, Finding], fps: dict[str, str],
                   finding_id: str, fp: str, *, withdraw_hint: bool = False) -> str:
    """The state hash of one side of an item recorded before M6.10, which carries none: the state of
    `finding_id` in the tree, when it is there at the item's fingerprint. The fingerprint covers the
    claim and the scope, so that is the state the decider was asked about."""
    if fps.get(finding_id) == fp:
        return Side.of(findings[finding_id], "").state_hash  # the state hash reads no fingerprint
    staged = _staged_finding(cfg, finding_id)
    if staged is None:
        if withdraw_hint:
            raise ReviewError(
                f"{item.id} was recorded by an older kblam, without the state hash a resolution records for "
                f"{finding_id}, and {finding_id} is not in the knowledge base at the fingerprint the item was raised "
                f"at ({fp}), and no staged copy is left, so neither --reaffirm nor --distinct can close it. If "
                f"{item.new_id} was withdrawn and will not be installed, run kblam resolve {item.id} --withdrawn "
                f"REASON")
        raise ReviewError(
            f"{item.id} was recorded by an older kblam, without the state hash a resolution records for "
            f"{finding_id}, and {finding_id} is not in the knowledge base at the fingerprint the item was raised "
            f"at ({fp}), and no staged copy is left, so neither --reaffirm nor --distinct can close it yet. "
            f"Leave it as it is and tell the user")
    raise ReviewError(
        f"{item.id} was recorded by an older kblam, without the state hash a resolution records for "
        f"{finding_id}, and {finding_id} is not in the knowledge base at the fingerprint the item was raised at "
        f"({fp}). kblam put {staged} again: a put that is still refused prints the "
        f"item to resolve, with the state hashes a resolution needs")


def _staged_path(cfg: Config, finding_id: str) -> Path | None:
    """The staged copy of `finding_id` in `.kblam/staging`, or None when none is staged. A rejected item's
    new finding is never installed, so a refused put can only be run again on a staged file."""
    if not cfg.staging_dir.is_dir():
        return None
    for path in sorted(cfg.staging_dir.rglob("F-*.md")):
        match = FILENAME_RE.match(path.name)
        if match and match.group(1) == finding_id:
            return path
    return None


def _staged_finding(cfg: Config, finding_id: str) -> str | None:
    """The staged copy of `finding_id`, spelled for a printed command (repository-relative, shell-quoted),
    or None when none is staged."""
    path = _staged_path(cfg, finding_id)
    if path is None:
        return None
    from kblam.review_stage import _shell_word  # avoid an import cycle: review_stage imports store
    from kblam.store import display_path  # avoid an import cycle: store imports review
    return _shell_word(display_path(cfg, path))


def withdrawable(cfg: Config, item: ReviewItem, view: KBView) -> bool:
    """A rejected item `kblam resolve --withdrawn` can close: its finding was never installed and no staged
    copy is left."""
    return (item.kind == "rejected" and item.open
            and _staged_path(cfg, item.new_id) is None
            and not any(f.file_id == item.new_id for f in view.findings))


def _staged_finding_at(cfg: Config, path: Path) -> Finding | None:
    """The staged finding at `path`, read and parsed, or None when the file cannot be read or parsed."""
    from kblam.store import display_path  # avoid an import cycle: store imports review
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    finding = parse_finding(display_path(cfg, path), raw)
    return finding if finding.ok else None


def _staged_matches(cfg: Config, path: Path, recorded: str) -> bool:
    """Whether the staged file at `path` is the version recorded in an item's `new_fp`. The fingerprint is
    computed in that value's format, so a staged copy recorded before fingerprint v2 still matches (SPEC §5.1)."""
    finding = _staged_finding_at(cfg, path)
    return finding is not None and fingerprint_as(recorded, finding, cfg.scope_separator) == recorded


def resolve(cfg: Config, item_id: str, reason: str | None = None, *,
            reaffirm: bool = False, withdrawn: bool = False, merged_into: str | None = None) -> list[ReviewItem]:
    """`kblam resolve <id> --distinct "<reason>"`: close a review or rejected item the decider misread and
    append its resolution to the committed kblam.resolutions.jsonl (§6.4 Resolutions), so its sides are
    not raised again, on any clone, until a claim or scope changes: `distinct` on both sides' (ID, state
    hash) for an item on a pair, `not_revision` on the finding's side for a `revision` item. A rejected
    item's staged finding then puts through. A quantity_conflict is refused: no resolution covers one
    (§6.3). Returns every item it closed: the open review and rejected items on the same (ID, fingerprint)
    sides, quantity conflicts excepted.

    With `reaffirm` and no `reason`, `kblam resolve <id> --reaffirm` records the pair's earlier resolution
    again at the item's current state hashes, quoting the first reason and date rather than asking an
    adjudicator to retype them: for an item the decider raised again after a claim or scope edit that leaves the two
    facts distinct. Only a review item on a pair can be reaffirmed (a revision item has one side; a rejected
    item's finding is not installed, so --distinct is the command that puts it through).

    With `withdrawn`, `reason` says why the rejected item's finding was withdrawn and will not be installed:
    `kblam resolve <id> --withdrawn "<reason>"` closes that one item, in this machine's .kblam/review.jsonl
    only, and writes nothing to kblam.resolutions.jsonl. It applies only to a rejected item whose finding was
    never installed and whose staged copy is gone; `merged_into` names the finding that now states what it
    stated, for a later reader."""
    if reason is not None:
        reason = " ".join(reason.split())
    with locked(cfg, f"resolve {item_id}", mutating=False):
        items = load_items(cfg)
        view = load_view(cfg)
        fps = current_fingerprints(view)
        reconcile(items, fps)
        matches = [i for i in items if i.id == item_id]
        # the file is a log (M6.12): an ID may have closed lines before its open one, so prefer the open line
        item = next((i for i in matches if i.open), matches[-1] if matches else None)
        if item is None:
            raise ReviewError(f"no item {item_id} in .kblam/{REVIEW_NAME}; kblam validate lists the open ones")
        if item.kind == "unchecked":
            raise ReviewError(f"{item_id} is an unchecked item; it closes when kblam check --pending gets an "
                              f"answer to every decider question")
        if not item.open:
            raise ReviewError(f"{item_id} is already closed ({item.close_reason})")
        if item.verdict == QUANTITY_CONFLICT:
            raise ReviewError(
                f"{item_id} is a quantity_conflict, which code found and no resolution covers: "
                f"{item.new_id} and {item.existing_id} give one named quantity different values. If the two "
                f"findings measure different things, rename the quantity in one of them; otherwise edit a finding "
                f"so they give one value (kblam edit {item.existing_id} or kblam edit {item.new_id})")
        if withdrawn:
            if item.kind != "rejected":
                misread = (f"{item.new_id} states a fact directly rather than correcting an earlier claim"
                           if item.verdict == REVISION else "the two findings state distinct facts")
                raise ReviewError(
                    f"{item_id} is a {item.kind} item, whose finding is in the knowledge base, so --withdrawn does "
                    f"not apply. If {misread}, run kblam resolve {item_id} --distinct REASON")
            if not reason:
                raise ReviewError(f"--withdrawn needs a reason: say why {item.new_id} was withdrawn and will not "
                                  f"be installed")
            if merged_into is not None:
                if not ID_RE.match(merged_into):
                    raise ReviewError(f"--merged-into {merged_into!r} is not a finding ID like F-0137")
                if merged_into == item.new_id:
                    raise ReviewError(
                        f"--merged-into names the finding that now states what {item.new_id} stated, so it cannot "
                        f"be {item.new_id} itself")
            if _staged_path(cfg, item.new_id) is not None:
                shown = _staged_finding(cfg, item.new_id)
                raise ReviewError(
                    f"{item_id} is a rejected item whose staged {item.new_id} is still there; run kblam put "
                    f"{shown}: a put that goes in closes it, and one that is refused prints the item to resolve")
            if any(f.file_id == item.new_id for f in view.findings):
                # --distinct fails at _state_in_tree when either side is not in the tree at the item's
                # fingerprint and the item records no state hash for it
                other_side_moved = (item.existing_id is not None and item.existing_state is None
                                    and fps.get(item.existing_id) != item.existing_fp)
                if fps.get(item.new_id) != item.new_fp or other_side_moved:
                    step = "Leave it as it is and tell the user"
                elif item.verdict == REVISION:
                    step = (f"If {item.new_id} states a fact directly rather than correcting an earlier claim, run "
                            f"kblam resolve {item_id} --distinct REASON")
                else:
                    step = (f"If the two findings state distinct facts, run kblam resolve {item_id} --distinct "
                            f"REASON")
                raise ReviewError(
                    f"{item_id} is a rejected item, and {item.new_id} is in the knowledge base, so its side was not "
                    f"withdrawn. {step}")
            item.close(f"withdrawn: {reason}" + (f" (merged into {merged_into})" if merged_into else ""))
            save_items(cfg, items)
            return [item]
        revision = item.verdict == REVISION
        sides = [(item.new_id, item.new_fp, item.new_state)]
        if not revision:
            sides.append((item.existing_id, item.existing_fp, item.existing_state))
        findings = _findings_by_id(view)
        if reaffirm:
            if item.kind == "rejected":
                try:
                    for finding_id, fp, state in sides:
                        if state is None:  # recorded before M6.10: the tree must still hold that version
                            _state_in_tree(cfg, item, findings, fps, finding_id, fp)
                except ReviewError:
                    path = _staged_path(cfg, item.new_id)
                    if path is not None:
                        staged = _staged_finding(cfg, item.new_id)
                        if _staged_matches(cfg, path, item.new_fp):
                            raise ReviewError(
                                f"{item_id} is a rejected item recorded by an older kblam, without the state hashes "
                                f"a resolution needs; the put was refused, so there is nothing to reaffirm. Run "
                                f"kblam put {staged} again: a put that is still refused prints the item to resolve, "
                                f"and a put that goes in closes {item_id}") from None
                        raise ReviewError(
                            f"{item_id} is a rejected item recorded by an older kblam, without the state hashes "
                            f"a resolution needs; the put was refused, so there is nothing to reaffirm, and the "
                            f"staged {item.new_id} has changed since. Run kblam put {staged}: the put closes "
                            f"{item_id}, and a put that is still refused prints the new item to resolve") from None
                    if withdrawable(cfg, item, view):
                        raise ReviewError(
                            f"{item_id} is a rejected item recorded by an older kblam, without the state hashes a "
                            f"resolution needs, and its finding is no longer staged at that version, so neither "
                            f"--reaffirm nor --distinct can close it. If {item.new_id} was withdrawn and will not be "
                            f"installed, run kblam resolve {item_id} --withdrawn REASON") from None
                    raise ReviewError(
                        f"{item_id} is a rejected item recorded by an older kblam, without the state hashes a "
                        f"resolution needs, and its finding is no longer staged at that version, so neither "
                        f"--reaffirm nor --distinct can close it yet. Leave it as it is and tell the user") from None
            if revision:
                raise ReviewError(
                    f"{item_id} is a revision item, which has one side, so there is no pair resolution to "
                    f"reaffirm. If {item.new_id} states a fact directly rather than correcting an earlier "
                    f"claim, run kblam resolve {item_id} --distinct REASON")
            if item.kind == "rejected":
                raise ReviewError(
                    f"{item_id} is a rejected item: the put was refused, so the refused version of {item.new_id} "
                    f"is not installed and there is nothing to reaffirm. If the two findings state different facts, "
                    f"run kblam resolve {item_id} --distinct REASON; an unchanged staged finding then puts through")
            earlier = resolutions.earlier_distinct(resolutions.load(cfg), item.new_id, item.existing_id)
            if earlier is None:
                raise ReviewError(
                    f"{item_id}: {item.new_id} and {item.existing_id} were never resolved as distinct, so there "
                    f"is no earlier resolution to reaffirm. If they state different facts, run kblam resolve "
                    f"{item_id} --distinct REASON")
            reason = resolutions.reaffirmed_reason(earlier)
        elif not reason:
            raise ReviewError(f"--distinct needs a reason: say why {item.new_id} states a fact directly rather "
                              f"than correcting an earlier claim" if revision else
                              "--distinct needs a reason: say why the two findings state different facts")
        states = [(finding_id, state or _state_in_tree(cfg, item, findings, fps, finding_id, fp,
                                                       withdraw_hint=withdrawable(cfg, item, view)))
                  for finding_id, fp, state in sides]
        kind = resolutions.NOT_REVISION if revision else resolutions.DISTINCT
        resolutions.append(cfg, resolutions.resolution(kind, states, reason))
        new = (item.new_id, item.new_fp)
        other = (item.existing_id, item.existing_fp) if item.existing_id else None
        on_sides = {new, other}
        closed = []
        for i in items:
            if i.open and i.kind in ("review", "rejected") and i.verdict != QUANTITY_CONFLICT and {
                    (i.new_id, i.new_fp),
                    (i.existing_id, i.existing_fp) if i.existing_id else None} == on_sides:
                i.close(f"distinct: {reason}")
                closed.append(i)
        save_items(cfg, items)
        return sorted(closed, key=lambda i: (i.id != item_id, id_number(i.new_id)))
