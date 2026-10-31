"""Staging and reading review records (SPEC §5.2.5): `challenge new/edit/show/uses`, `task
new/edit/show`, `use review/review-all` and `review list`. Library functions only; cli.py maps them to
commands.

Staging writes only `.kblam/review-staging/<ID>.yaml` and receipts under `.kblam/review-receipts/`
(receipts.py); it never touches the review root, the registry or tree.hash. Everything that installs
or changes an installed record (put, decide, rebind, `challenge pin`, `review index`) is
review_write.py's.

Conventions for every function here:
- A refusal raises store.StoreError with a message that names what kblam parsed and the command that
  fixes it (§5.2.5 Diagnostics); cli maps it to exit 1. A bad argument (a malformed ID, a name that is
  not a §5.2.2 name, `--lines` not `A-B` with 1 <= A <= B) is also a StoreError.
- Staging functions run under writes.locked(cfg, "<command>", mutating=False): a journal is recovered,
  a root change is not refused. Read-only functions (show, uses, list) take no lock.
- Records are serialised with records.dump; field order is records.KEYS[kind]; `created` is today
  (_today(), which tests monkeypatch) as a datetime.date; `schema` is records.SCHEMA; `status` is
  "open"; `decisions` is [].
- The staged file is `cfg.review_staging_dir / f"{rec_id}.yaml"`, created with open(..., "xb").
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from kblam import (decisions, gitpin, k13, k14, k15, matching, paths, receipts, records, registry,
                   writes)
from kblam.config import Config
from kblam.finding import ID_RE as FINDING_ID_RE
from kblam.finding import fingerprint, normalise_newlines
from kblam.sources import FileRef, SourceReader, State, sha256_hex
from kblam.store import StoreError, display_path, history_names
from kblam.view import load_view


def _today() -> date:
    return date.today()


def allocate_record_id(cfg: Config, prefix: str) -> str:
    """The next ID of kind `prefix` ("source-challenge", "claim-task" or "checked-use"), four digits or
    more: one above the highest number of that prefix among the record files in the review root (any
    file whose name matches records.FILENAME_RE, in any folder under the root), the staged files in
    `.kblam/review-staging/`, the registry (registry.read_ids; a ValueError becomes StoreError), the
    allocation receipts in `.kblam/review-receipts/` (an abandoned draft keeps its receipt, and receipts
    are never rewritten), and the record files in the git history of the review root on any ref
    (store.history_names; without git it adds nothing). Numbering is per prefix: source-challenge-0001
    and claim-task-0001 coexist. Call it under the lock."""
    if prefix not in records.KINDS:
        raise StoreError(f"{prefix!r} is not a record kind (source-challenge, claim-task or checked-use)")
    numbers = []
    for text in _allocated_ids(cfg):
        match = records.ID_RE.fullmatch(text)
        if match is not None and match.group(1) == prefix:
            numbers.append(int(match.group(2)))
    return f"{prefix}-{max(numbers, default=0) + 1:04d}"


def _allocated_ids(cfg: Config):
    """Every ID that already holds a number: the record files of the review root, the staged files, the
    registry's entries, the receipts' file names (an abandoned draft keeps its number) and the record
    files the review root's git history holds (a record that was committed and removed keeps its)."""
    for directory in (cfg.review_path, cfg.review_staging_dir):
        for path in _files(directory):
            match = records.FILENAME_RE.match(path.name)
            if match:
                yield match.group(1)
    for name in history_names(cfg, cfg.review_dir):
        match = records.FILENAME_RE.match(name)
        if match:
            yield match.group(1)
    for path in _files(cfg.review_receipts_dir):
        yield path.name.split(".", 1)[0]
    try:
        registered = registry.read_ids(cfg)
    except ValueError as exc:
        raise StoreError(str(exc)) from exc
    yield from sorted(registered or set())


def _files(directory: Path) -> list[Path]:
    """Every file at any depth under `directory`, sorted; [] when it does not exist."""
    return sorted(path for path in directory.rglob("*") if path.is_file()) if directory.is_dir() else []


# --- challenges ---------------------------------------------------------------------------------


def challenge_new(cfg: Config, source_path: str, lines: tuple[int, int], by: str,
                  rev: str | None = None) -> Path:
    """`kblam challenge new <source-path> --lines A-B --by NAME [--rev COMMIT]`: stage
    source-challenge-NNNN.yaml and return its path.

    Refuses: a path paths.syntax_problem refuses; a path that does not resolve inside the repository;
    a resolved target under a protected root (paths.protected: findings/, the review root, .kblam/,
    history_dirs: "never a source"); a binary source (a NUL byte, or not UTF-8: "a binary source cannot
    be challenged in schema 1"); lines outside the source's LF text (matching.line_starts; same wording
    as matching's out-of-range message); an assertion that matching.assertion_match finds more than once
    within the lines (ambiguous). Without --rev, additionally a directory and a missing file.

    Without --rev the working file is read. With --rev COMMIT the file is read as committed at COMMIT in
    its own Git worktree (a hash, a branch, a tag or HEAD~N): gitpin.blob_at_rev supplies the bytes, and
    the working file may differ or be missing. It refuses a directory in the working tree, a path in no
    worktree, a worktree outside the repository, a rev that names no commit there, a path absent at that
    commit, and a directory, symlink or submodule there. The assertion is captured from the blob's LF
    text and the digest is the blob's, so the record pins the version the assertion was read at;
    gitpin.auto_pin is not consulted.

    Writes the record: `source` = {path as given with `\\` turned to `/` and a leading `./` dropped,
    sha256 of the raw bytes read (the working file's, or the blob's with --rev), repo/commit/blob from
    the pin found (gitpin.auto_pin without --rev, gitpin.blob_at_rev with) or all null, snapshot null,
    assertion: {lines: [A, B], text: lines A-B of the LF text joined without a final newline, sha256: of
    that text's UTF-8, occurrence: from assertion_match}}; `proposition` "", `scope` [],
    `classification` "", `basis` [], `usable` "", `limits` "", `linked_findings` []. The allocation
    receipt (receipts.write_allocation) is written first, then the staged file, so a failed staging
    leaves only a numbering gap:
    {"id", "created" (ISO string), "creator", "source": the six reference keys as written,
     "captured": {"lines": [A, B], "text": the captured text}}.
    review_write.put_record checks a first put against exactly this receipt.
    """
    first, last = _line_range(lines)
    _check_name(by, "--by")
    with writes.locked(cfg, "challenge new", mutating=False):
        if rev is None:
            raw = _read_source(cfg, source_path)
            digest = sha256_hex(raw)
            pin = gitpin.auto_pin(cfg, source_path, digest)
        else:
            target = _source_target(cfg, source_path)
            if target.is_dir():
                raise StoreError(f"{source_path} is a directory in the working tree, so a challenge on "
                                 f"the file it was at {rev} could not be installed; challenge the file "
                                 f"that holds the assertion; if no file holds it now, leave it as it is "
                                 f"and tell the user")
            found = gitpin.blob_at_rev(cfg, target, rev)
            refusal = _rev_refusal(source_path, rev, found, target.is_file())
            if refusal is not None:
                raise StoreError(refusal)
            raw, digest, pin = found.data, sha256_hex(found.data), found.pin
        text = _challengeable_text(raw)
        captured, occurrence = _capture(text, (first, last))
        rec_id = allocate_record_id(cfg, "source-challenge")
        today = _today()
        source = {
            "path": _as_written(source_path),
            "sha256": digest,
            "repo": pin.repo if pin is not None else None,
            "commit": pin.commit if pin is not None else None,
            "blob": pin.blob if pin is not None else None,
            "snapshot": None,
            "assertion": {"lines": [first, last], "text": captured,
                          "sha256": sha256_hex(captured.encode("utf-8")), "occurrence": occurrence},
        }
        data = {"schema": records.SCHEMA, "id": rec_id, "created": today, "creator": by,
                "status": "open", "source": source, "proposition": "", "scope": [],
                "classification": "", "basis": [], "usable": "", "limits": "",
                "linked_findings": [], "decisions": []}
        receipts.write_allocation(cfg, rec_id, {
            "id": rec_id, "created": today.isoformat(), "creator": by,
            "source": {key: source[key] for key in records.REF_KEYS},
            "captured": {"lines": [first, last], "text": captured}})
        staged = _stage(cfg, "source-challenge", rec_id, data)
    return staged


def challenge_edit(cfg: Config, rec_id: str) -> Path:
    """`kblam challenge edit source-challenge-…`: stage a byte-for-byte copy of the installed source
    challenge and write its edit-base receipt (receipts.write_edit_base with the sha256 of the installed
    bytes). Refuses: not a source challenge ID; no installed record
    (`<review root>/challenges/<ID>.yaml`); a record that does not parse; an `id` that differs from the
    file name's ID (nothing is staged: kblam validate names the step that fixes the installed file); a
    status other than open ("source-challenge-0001 is <status>; only an open challenge can be edited");
    a staged copy already present (name it, and say to edit that copy and put it, or delete it to start
    again)."""
    with writes.locked(cfg, f"challenge edit {rec_id}", mutating=False):
        return _edit(cfg, "source-challenge", rec_id)


def challenge_show(cfg: Config, rec_id: str) -> str:
    """`kblam challenge show source-challenge-…`: the text to print (final newline included), read from
    the installed record with one sources.SourceReader over load_view(cfg). Lines, in this order: the ID
    and status; "subject digest: <64 hex>" (decisions.subject_digest); the source path, its version (the
    pin's blob, or the snapshot path, or "provisional") and its state (sources.State value, plus the
    resolver's message when not available); the assertion lines and text; the proposition, scope and
    classification; each basis entry (path, state, locator, role, provenance); usable; limits; linked
    findings; each decision (date, by, status, reason, evidence paths, bind prefix of 12 hex). A
    malformed record is refused (StoreError naming the file and saying to run kblam validate)."""
    _check_id(rec_id, "source-challenge")
    rec = _installed(cfg, "source-challenge", rec_id)
    view = load_view(cfg)
    reader = SourceReader(cfg, view)
    info = k13.challenge_info(view, reader, rec)
    data = rec.data
    source = _mapping(data.get("source"))
    assertion = _mapping(source.get("assertion"))

    out = [f"{rec.id} {rec.status}",
           f"subject digest: {info.digest or ''}",
           f"source: {_text(source.get('path'))}",
           f"version: {_version_text(source)}",
           f"state: {_state_text(info.resolved)}",
           f"assertion: lines {_range_text(assertion.get('lines'))}"]
    text = assertion.get("text")
    if isinstance(text, str) and text:
        out += [f"  {line}" for line in text.split("\n")]
    _field(out, "proposition", data.get("proposition"))
    out.append(f"scope: {_joined(data.get('scope'))}")
    _field(out, "classification", data.get("classification"))
    out.append("basis:")
    out += _basis_lines(reader, data.get("basis"), source)
    _field(out, "usable", data.get("usable"))
    _field(out, "limits", data.get("limits"))
    out.append(f"linked findings: {_joined(data.get('linked_findings'))}")
    out.append("decisions:")
    out += _decision_lines(data.get("decisions"))
    return "\n".join(out) + "\n"


def challenge_uses(cfg: Config, rec_id: str) -> str:
    """`kblam challenge uses source-challenge-…`: one line per k14.challenge_relations entry (the text to
    print, final newline included): the finding ID and path:line, the excerpt ordinal (for an excerpt),
    the relation and level in words (error, warning, or "covered by checked-use-0003"), and the command.
    When the challenge is not confirmed, one line saying so ("source-challenge-0001 is open; only a
    confirmed challenge affects findings"). Refuses an unknown or malformed record."""
    _check_id(rec_id, "source-challenge")
    rec = _installed(cfg, "source-challenge", rec_id)
    if rec.status != "confirmed":
        return f"{rec_id} is {rec.status}; only a confirmed challenge affects findings\n"
    view = load_view(cfg)
    reader = SourceReader(cfg, view)
    relations = k14.challenge_relations(view, reader, rec_id)
    lines = [_relation_line(relation) for relation in relations]
    if not lines:
        lines = [f"no finding excerpt or reference relates to {rec_id}"]
    return "\n".join(lines) + "\n"


# --- tasks --------------------------------------------------------------------------------------


def task_new(cfg: Config, finding_id: str, kind: str, by: str, proponent: str) -> Path:
    """`kblam task new F-… --kind replication|confirmation --by NAME --proponent NAME`: stage
    claim-task-NNNN.yaml bound to the finding and return its path.

    Refuses: a malformed finding ID; kind not in records.TASK_KINDS; a finding absent from findings/,
    present more than once, or not parsing (finding.ok false: "run kblam validate"). Writes `kind`,
    `finding`, `claim_fingerprint` (finding.fingerprint), `base_file_sha256` (sha256 of the finding
    file's raw bytes), blank `question` "", `method` "", `outcomes` {supports: "", refutes: "",
    inconclusive: ""}, `controls` [], `stop` "", `expected_evidence` []. Allocation receipt:
    {"id", "created", "creator", "proponent", "kind", "finding", "claim_fingerprint",
     "base_file_sha256"}.
    """
    _check_finding_id(finding_id)
    if kind not in records.TASK_KINDS:
        raise StoreError(f"--kind {kind!r} is not one of {', '.join(records.TASK_KINDS)}")
    _check_name(by, "--by")
    _check_name(proponent, "--proponent")
    with writes.locked(cfg, "task new", mutating=False):
        view = load_view(cfg)
        finding = _finding_once(cfg, view, finding_id)
        rec_id = allocate_record_id(cfg, "claim-task")
        today = _today()
        printed = fingerprint(finding, cfg.scope_separator)
        digest = sha256_hex(finding.raw)
        data = {"schema": records.SCHEMA, "id": rec_id, "created": today, "creator": by,
                "proponent": proponent, "status": "open", "kind": kind, "finding": finding_id,
                "claim_fingerprint": printed, "base_file_sha256": digest, "question": "", "method": "",
                "outcomes": {key: "" for key in records.OUTCOME_KEYS}, "controls": [], "stop": "",
                "expected_evidence": [], "decisions": []}
        receipts.write_allocation(cfg, rec_id, {
            "id": rec_id, "created": today.isoformat(), "creator": by, "proponent": proponent,
            "kind": kind, "finding": finding_id, "claim_fingerprint": printed,
            "base_file_sha256": digest})
        staged = _stage(cfg, "claim-task", rec_id, data)
    return staged


def task_edit(cfg: Config, rec_id: str) -> Path:
    """`kblam task edit claim-task-…`: as challenge_edit, for an open task under `<review root>/tasks/`."""
    with writes.locked(cfg, f"task edit {rec_id}", mutating=False):
        return _edit(cfg, "claim-task", rec_id)


def task_show(cfg: Config, rec_id: str) -> str:
    """`kblam task show claim-task-…`: ID, status, "subject digest: <64 hex>", kind, finding, proponent,
    the binding and whether it still holds (k15.task_binding_problems: each problem printed), question,
    method, outcomes, controls, stop, expected evidence, and the decisions as for challenge_show."""
    _check_id(rec_id, "claim-task")
    rec = _installed(cfg, "claim-task", rec_id)
    view = load_view(cfg)
    data = rec.data

    out = [f"{rec.id} {rec.status}",
           f"subject digest: {decisions.subject_digest(rec.kind, data)}",
           f"kind: {_text(data.get('kind'))}",
           f"finding: {_text(data.get('finding'))}",
           f"proponent: {_text(data.get('proponent'))}"]
    out.append(f"binding: fingerprint {_text(data.get('claim_fingerprint'))}, file sha256 "
               f"{_text(data.get('base_file_sha256'))}")
    problems = k15.task_binding_problems(view, rec)
    if problems:
        out += [f"binding: {problem}" for problem in problems]
    else:
        out.append("binding: current")
    _field(out, "question", data.get("question"))
    _field(out, "method", data.get("method"))
    outcomes = _mapping(data.get("outcomes"))
    for key in records.OUTCOME_KEYS:
        _field(out, f"outcomes.{key}", outcomes.get(key))
    out.append(f"controls: {_joined(data.get('controls'))}")
    _field(out, "stop", data.get("stop"))
    out.append(f"expected evidence: {_joined(data.get('expected_evidence'))}")
    out.append("decisions:")
    out += _decision_lines(data.get("decisions"))
    return "\n".join(out) + "\n"


# --- uses ---------------------------------------------------------------------------------------


def use_review(cfg: Config, challenge_id: str, finding_id: str, ordinal: int, by: str,
               proponent: str) -> Path:
    """`kblam use review source-challenge-… F-… <excerpt-ordinal> --by NAME --proponent NAME`: stage
    checked-use-NNNN.yaml and return its path.

    Preconditions, each refused with its own message: the challenge is installed, parses and is
    confirmed; its source is available (k13.challenge_info(...).available); the finding is installed
    once and parses; an excerpt exists at `ordinal` (matching.finding_matches, 1-based); it is a
    verified text match (ExcerptMatch.verified; a binary-exempt excerpt never qualifies); and the
    challenge affects it: (challenge ID, match.key, match.tag_sha256) is in
    k14.affected_triples(view, reader, finding_id). One SourceReader for all of it.

    Writes `challenge`, `challenge_bind` (the challenge's subject digest), `finding`,
    `finding_fingerprint`, `finding_file_sha256`, `citation` {ordinal, path: match.path, range:
    list(match.range), tag_sha256: match.tag_sha256}, blank `disposition` "" and `reason` "".
    Allocation receipt: {"id", "created", "creator", "proponent", "challenge", "challenge_bind",
    "finding", "finding_fingerprint", "finding_file_sha256", "citation"}.
    """
    _check_id(challenge_id, "source-challenge")
    _check_finding_id(finding_id)
    if not (isinstance(ordinal, int) and not isinstance(ordinal, bool) and ordinal >= 1):
        raise StoreError(f"excerpt ordinal {ordinal!r} must be an integer >= 1")
    _check_name(by, "--by")
    _check_name(proponent, "--proponent")
    with writes.locked(cfg, "use review", mutating=False):
        view = load_view(cfg)
        reader = SourceReader(cfg, view)
        _rec, info = _use_challenge(
            cfg, view, reader, challenge_id,
            retry=f"kblam use review {challenge_id} {finding_id} {ordinal} --by {by} "
                  f"--proponent {proponent}")
        finding, match = _use_target(cfg, view, reader, challenge_id, finding_id, ordinal)
        rec_id = allocate_record_id(cfg, "checked-use")
        data, allocation = _use_record(cfg, info, challenge_id, finding_id, finding, match, by,
                                       proponent, rec_id, _today())
        receipts.write_allocation(cfg, rec_id, allocation)
        staged = _stage(cfg, "checked-use", rec_id, data)
    return staged


@dataclass(frozen=True)
class StagedUse:
    """One checked use `use review-all` staged: its file, the finding excerpt it binds and the relation
    K14 found for that excerpt ("same" or "other")."""
    path: Path
    finding: str
    ordinal: int
    relation: str


@dataclass(frozen=True)
class HandledUse:
    """One affected excerpt `use review-all` did not stage: a current use covers it (`use`), an open
    use names it (`use` and `proponent`), or a staged file already does (`path`)."""
    finding: str
    ordinal: int
    use: str = ""
    proponent: str = ""
    path: Path | None = None


@dataclass(frozen=True)
class UseBatch:
    """What `use review-all` found and did for one challenge: the uses it staged, the excerpts already
    handled (covered by a current use, named by an open one, or staged already) and how many warnings
    need no use at all."""
    staged: tuple[StagedUse, ...] = ()
    covered: tuple[HandledUse, ...] = ()
    open: tuple[HandledUse, ...] = ()
    staged_already: tuple[HandledUse, ...] = ()
    warnings: int = 0


def use_review_all(cfg: Config, challenge_id: str, by: str, proponent: str,
                   findings: tuple[str, ...] = ()) -> UseBatch:
    """`kblam use review-all source-challenge-… --by NAME --proponent NAME [--finding F-…]`: stage one
    checked use for every excerpt a confirmed challenge affects and no use covers or names yet, and
    return what it found.

    One lock, one view and one SourceReader for the whole run. Refuses like `use review`, with the same
    texts: the challenge is not installed, does not parse, is not confirmed (an open one names the
    confirmation; a rejected or stale one names the reopen and then the confirmation, the only route
    back) or has no available source. `findings` restricts the run to the named findings and refuses
    one with no excerpt relation at all. Every pair is checked with `use_review`'s own per-pair checks
    before anything is written, so a refusal writes nothing.

    An excerpt is not staged when: a current use covers it (k14 level "current"); an installed open use
    names it (the approving decision is what clears it); or a staged checked-use file in
    `.kblam/review-staging/` names it (a run that was interrupted, or a `use review` staged by hand). A
    range overlap and an evidence or prose reference are warnings: counted, never staged. Each staged
    pair gets the next checked-use ID and an allocation receipt, as `use review` writes them; an OSError
    while writing stops the run with a StoreError naming the pairs already staged and the command that
    stages the rest.
    """
    _check_id(challenge_id, "source-challenge")
    _check_name(by, "--by")
    _check_name(proponent, "--proponent")
    wanted: list[str] = []
    for finding_id in findings:
        _check_finding_id(finding_id)
        wanted.append(finding_id)
    with writes.locked(cfg, "use review-all", mutating=False):
        view = load_view(cfg)
        reader = SourceReader(cfg, view)
        retry = (f"kblam use review-all {challenge_id} --by {_shell_word(by)} --proponent "
                 f"{_shell_word(proponent)}")
        for finding_id in dict.fromkeys(wanted):
            retry += f" --finding {finding_id}"
        _rec, info = _use_challenge(cfg, view, reader, challenge_id, retry=retry)
        relations = k14.challenge_relations(view, reader, challenge_id)
        if wanted:
            excerpt_findings = {relation.finding for relation in relations
                                if relation.ordinal is not None}
            for finding_id in wanted:
                if finding_id not in excerpt_findings:
                    raise StoreError(
                        f"{finding_id} has no excerpt {challenge_id} affects; kblam challenge uses "
                        f"{challenge_id} lists what it affects")
            keep = set(wanted)
            relations = [relation for relation in relations if relation.finding in keep]
        open_uses = _open_uses(view)
        staged_files = _staged_uses(cfg)
        to_stage: list[k14.Relation] = []
        covered: list[HandledUse] = []
        open_rows: list[HandledUse] = []
        staged_rows: list[HandledUse] = []
        warnings = 0
        for relation in relations:
            if relation.ordinal is None:       # an evidence or prose reference, not an excerpt
                warnings += 1
                continue
            if relation.level == "current":
                covered.append(HandledUse(relation.finding, relation.ordinal, use=relation.use or ""))
                continue
            if relation.relation == "range":   # a candidate line overlap: a warning, never a use
                warnings += 1
                continue
            key = (challenge_id, relation.finding, relation.ordinal)
            open_use = open_uses.get(key)
            if open_use is not None:
                open_rows.append(HandledUse(
                    relation.finding, relation.ordinal, use=open_use.id or "",
                    proponent=_text(_mapping(open_use.data).get("proponent"))))
                continue
            staged_path = staged_files.get(key)
            if staged_path is not None:
                staged_rows.append(HandledUse(relation.finding, relation.ordinal, path=staged_path))
                continue
            to_stage.append(relation)
        targets = [_use_target(cfg, view, reader, challenge_id, relation.finding, relation.ordinal)
                   for relation in to_stage]   # every pair checked before anything is written
        staged: list[StagedUse] = []
        today = _today()
        for (finding, match), relation in zip(targets, to_stage, strict=True):
            rec_id = allocate_record_id(cfg, "checked-use")
            data, allocation = _use_record(cfg, info, challenge_id, relation.finding, finding, match,
                                           by, proponent, rec_id, today)
            path = cfg.review_staging_dir / f"{rec_id}.yaml"
            existed = path.exists()
            try:
                receipts.write_allocation(cfg, rec_id, allocation)
                _stage(cfg, "checked-use", rec_id, data)
            except OSError as exc:
                if not existed:
                    path.unlink(missing_ok=True)     # a partial staged file this run created
                raise StoreError(
                    f"staged {len(staged)} of {len(to_stage)} checked uses for {challenge_id}, then "
                    f"could not write {exc.filename or path} ({exc.strerror or exc}); the staged ones "
                    f"are complete drafts: run kblam use review-all {challenge_id} again with the same "
                    f"options to stage the rest (it skips the ones already staged)") from exc
            staged.append(StagedUse(path=path, finding=relation.finding, ordinal=relation.ordinal,
                                    relation=relation.relation))
        batch = UseBatch(staged=tuple(staged), covered=tuple(covered), open=tuple(open_rows),
                         staged_already=tuple(staged_rows), warnings=warnings)
    return batch


def format_use_batch(batch: UseBatch, challenge_id: str) -> str:
    """The text `kblam use review-all` prints for `batch` (final newline included): the staged paths
    with their finding excerpt and relation, the excerpts already handled, the warning count and the
    next steps. Only the sections that have rows print; the next steps print when a use was staged or
    an earlier run's staged file was found."""
    out: list[str] = []
    if batch.staged:
        out.append(f"kblam use review-all: staged {len(batch.staged)} checked use(s) for {challenge_id}, "
                   f"one for each excerpt it affects that no use covers or names yet:")
        out += [f"  {row.path}  {row.finding} excerpt {row.ordinal} ({_relation_words(row.relation)})"
                for row in batch.staged]
    handled = (*batch.covered, *batch.open, *batch.staged_already)
    if handled:
        if not batch.staged:
            out.append(f"kblam use review-all: nothing staged for {challenge_id}: every excerpt it "
                       f"affects is covered, named by an open use or already staged.")
        out.append("kblam use review-all: already handled, nothing staged for:")
        out += [f"  {row.finding} excerpt {row.ordinal}: covered by {row.use}, which is approved and "
                f"current" for row in batch.covered]
        out += [f"  {row.finding} excerpt {row.ordinal}: {row.use} names it and is open; an agent other "
                f"than its proponent{f' ({row.proponent})' if row.proponent else ''} approves it: kblam "
                f"review list --open prints its digest D, then kblam review decide {row.use} --status "
                f"approved --by NAME --reason TEXT --expect D (if kblam review list --open shows it "
                f"stale, run kblam review rebind {row.use} --by NAME --reason TEXT --expect D first)"
                for row in batch.open]
        out += [f"  {row.finding} excerpt {row.ordinal}: already staged at {row.path}; fill it and put "
                f"it as below" for row in batch.staged_already]
    if not handled and not batch.staged:
        out.append(f"kblam use review-all: {challenge_id} affects no finding excerpt that needs a use; "
                   f"nothing staged.")
    if batch.warnings:
        out.append(f"kblam use review-all: {batch.warnings} warning(s) for {challenge_id} need no use (a "
                   f"line range that only overlaps the challenged lines, or a mention in evidence or "
                   f"prose); kblam challenge uses {challenge_id} lists them.")
    if batch.staged or batch.staged_already:
        out.append("Next, for each staged file: if the finding no longer needs the excerpt, or relies on "
                   "the challenged reading, edit the finding instead (kblam edit F-NNNN) and delete the "
                   "staged file. Otherwise fill its disposition (unaffected_raw_bytes: the excerpt is "
                   "still used only for the bytes it prints; rewritten_claim: the claim no longer relies "
                   "on the challenged reading) and its reason, then put it: kblam put <path>. Then an "
                   "agent other than the proponent approves each one: kblam review list --open prints "
                   "its digest D, then kblam review decide checked-use-NNNN --status approved --by NAME "
                   "--reason TEXT --expect D.")
    return "\n".join(out) + "\n"


def _relation_words(relation: str) -> str:
    """The parenthetical a staged path line adds: what the excerpt does with the challenged text."""
    return {"same": "quotes the challenged version",
            "other": "quotes its text from another version of the source"}[relation]


# --- listing ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ListedRecord:
    id: str
    kind: str          # "source-challenge" | "claim-task" | "checked-use"
    status: str
    digest: str        # the subject digest, 64 hex
    subject: str       # source challenge: "<source path>:<A>-<B>"; claim task: "<kind> of <finding>";
                       # checked use: "<challenge> in <finding> excerpt <ordinal>"
    current: bool      # source challenge: source available; claim task: task_binding_problems is [];
                       # checked use: use_binding_problems is [] (the status is shown separately)


def review_list(cfg: Config, *, only_open: bool = False) -> list[ListedRecord]:
    """`kblam review list [--open]`: every installed, parsed record with a valid ID, in (kind order
    source-challenge, claim-task, checked-use; then ID number) order; with only_open, those whose status
    is open. A record that does not
    parse is skipped (K13 reports it)."""
    view = load_view(cfg)
    reader = SourceReader(cfg, view)
    listed = []
    for rec in view.records:
        if rec.kind not in records.KINDS or not isinstance(rec.data, dict):
            continue
        if rec.id is None or records.ID_RE.fullmatch(rec.id) is None:
            continue
        status = rec.status or ""
        if only_open and status != "open":
            continue
        listed.append(ListedRecord(id=rec.id, kind=rec.kind, status=status,
                                   digest=decisions.subject_digest(rec.kind, rec.data),
                                   subject=_subject(rec), current=_current(view, reader, rec)))
    listed.sort(key=lambda item: (_KIND_ORDER[item.kind], _id_number(item.id), item.id))
    return listed


def format_listed(item: ListedRecord) -> str:
    """One `review list` line: "<ID> <kind word> <status> <digest[:12]> <subject> <current|stale>",
    where the kind word is decisions.KIND_WORDS[kind]."""
    state = "current" if item.current else "stale"
    return (f"{item.id} {decisions.KIND_WORDS[item.kind]} {item.status} {item.digest[:12]} "
            f"{item.subject} {state}")


_KIND_ORDER = {"source-challenge": 0, "claim-task": 1, "checked-use": 2}


def _id_number(rec_id: str) -> int:
    number = rec_id.rsplit("-", 1)[-1]
    return int(number) if number.isdigit() else 0


def _subject(rec) -> str:
    """The subject a `review list` line shows (SPEC §5.2.5): what the record is about, from its own
    fields, as best they can be read."""
    data = rec.data
    if rec.kind == "source-challenge":
        source = _mapping(data.get("source"))
        assertion = _mapping(source.get("assertion"))
        return f"{_text(source.get('path'))}:{_range_text(assertion.get('lines'))}"
    if rec.kind == "claim-task":
        return f"{_text(data.get('kind'))} of {_text(data.get('finding'))}"
    citation = _mapping(data.get("citation"))
    return (f"{_text(data.get('challenge'))} in {_text(data.get('finding'))} excerpt "
            f"{_number_text(citation.get('ordinal'))}")


def _current(view, reader, rec) -> bool:
    """Whether the record's subject still holds as it was bound: a source challenge's source is
    available, a claim task's and a checked use's bindings all hold (the status is shown separately)."""
    if rec.kind == "source-challenge":
        return k13.challenge_info(view, reader, rec).available
    if rec.kind == "claim-task":
        return not k15.task_binding_problems(view, rec)
    return not k13.use_binding_problems(view, reader, rec)


# --- shared staging, reading and refusal helpers -------------------------------------------------


def _stage(cfg: Config, kind: str, rec_id: str, data: dict) -> Path:
    """Write the staged record as records.dump of `data`, in records.KEYS order: the file is new, so
    open(..., "xb") refuses to overwrite a copy an author is editing."""
    path = cfg.review_staging_dir / f"{rec_id}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "xb") as handle:
        handle.write(records.dump({key: data[key] for key in records.KEYS[kind]}))
    return path


def _edit(cfg: Config, kind: str, rec_id: str) -> Path:
    """`challenge edit` and `task edit`: stage a byte-for-byte copy of an open installed record.

    An installed record whose `id` differs from its file name's ID is refused before anything is staged:
    the copy would carry the same bad `id`, `put` would refuse it (the ID is not a free field), and with
    the copy deleted the author would only stage it again, so the refusal names the check that fixes the
    installed file instead (kblam validate, and the step its line for the file gives)."""
    word = decisions.KIND_WORDS[kind]
    _check_id(rec_id, kind)
    folder = records.KINDS[kind]
    shown = f"{cfg.review_dir}/{folder}/{rec_id}.yaml"
    installed = cfg.review_path / folder / f"{rec_id}.yaml"
    if not installed.is_file():
        raise StoreError(f"{rec_id} is not installed at {shown}; kblam {word} new writes a new one, and "
                         f"kblam review list shows what is there")
    raw = installed.read_bytes()
    rec = records.parse_record(shown, raw)
    if rec.data is None:
        raise StoreError(f"{shown} did not parse ({rec.error}); run kblam validate and do what its line "
                         f"for {shown} says; once it is fixed, run kblam {word} edit {rec_id} again")
    if rec.data.get("id") != rec_id:
        raise StoreError(
            f"the installed record {shown} {records.id_text(rec.data.get('id'))}, but its file name's "
            f"ID is {rec_id}, so kblam will not stage a copy of it. Run kblam validate and do what its "
            f"line for {shown} says; once it is fixed, run kblam {word} edit {rec_id} again")
    staged = cfg.review_staging_dir / f"{rec_id}.yaml"
    if staged.exists():
        raise StoreError(f"{rec_id} is already staged at {display_path(cfg, staged)}; edit that copy and "
                         f"put it, or delete it to start again")
    if rec.status != "open":
        raise StoreError(f"{rec_id} is {rec.status}; only an open {word} can be edited")
    staged.parent.mkdir(parents=True, exist_ok=True)
    with open(staged, "xb") as handle:
        handle.write(raw)
    receipts.write_edit_base(cfg, rec_id, sha256_hex(raw))
    return staged


def _installed(cfg: Config, kind: str, rec_id: str, retry: str = ""):
    """The parsed record installed at `<review root>/<kind folder>/<ID>.yaml`, or a StoreError naming the
    file and the command that writes one. `retry` is the command the caller was running, named again for
    an installed file that does not parse: fixed once, it can be run again."""
    shown = f"{cfg.review_dir}/{records.KINDS[kind]}/{rec_id}.yaml"
    path = cfg.review_path / records.KINDS[kind] / f"{rec_id}.yaml"
    if not path.is_file():
        raise StoreError(f"{rec_id} is not installed at {shown}; {_new_command(kind)}")
    rec = records.parse_record(shown, path.read_bytes())
    if rec.data is None:
        again = f"; once it is fixed, run {retry} again" if retry else ""
        raise StoreError(f"{shown} did not parse ({rec.error}); run kblam validate and do what its line "
                         f"for {shown} says{again}")
    return rec


def _new_command(kind: str) -> str:
    """The §5.2.5 command that allocates a record of `kind`."""
    return {
        "source-challenge": "kblam challenge new <source-path> --lines A-B --by NAME",
        "claim-task": "kblam task new <finding> --kind replication|confirmation --by NAME --proponent NAME",
        "checked-use": "kblam use review <challenge> <finding> <ordinal> --by NAME --proponent NAME",
    }[kind]


def _finding_once(cfg: Config, view, finding_id: str):
    """The one parsing finding with this file ID (task new and use review both bind one), or a
    StoreError: absent, present more than once, or not parsing."""
    found = [finding for finding in view.findings if finding.file_id == finding_id]
    if not found:
        raise StoreError(f"{finding_id} is not in {cfg.findings_dir}/; write it with kblam new and "
                         f"kblam put")
    if len(found) > 1:
        raise StoreError(f"{finding_id} is the ID of {len(found)} findings in {cfg.findings_dir}/; run "
                         f"kblam validate")
    if not found[0].ok:
        raise StoreError(f"{finding_id} does not parse; run kblam validate")
    return found[0]


def _use_challenge(cfg: Config, view, reader, challenge_id: str, retry: str):
    """The installed, confirmed challenge with an available source that a use is staged against, and its
    k13.ChallengeInfo, or a StoreError: not installed, not parsing (`retry` is the command to run again
    once it is fixed), not confirmed (the step depends on the status) or its source unavailable."""
    rec = _installed(cfg, "source-challenge", challenge_id, retry=retry)
    info = k13.challenge_info(view, reader, rec)
    if not info.confirmed:
        raise StoreError(_not_confirmed(challenge_id, rec.status))
    if not info.available:
        reason = info.resolved.message if info.resolved is not None else "the record has no source"
        path = _text(_mapping(rec.data.get("source")).get("path"))
        raise StoreError(
            f"{challenge_id}'s source is not available ({reason}); restore the version "
            f"{challenge_id} was judged on, or retire it (kblam review decide {challenge_id} "
            f"--status stale --by NAME --reason TEXT --expect D) and write a new challenge "
            f"(kblam challenge new {path} --lines A-B --by NAME)")
    return rec, info


def _not_confirmed(challenge_id: str, status) -> str:
    """Why a use needs a confirmed challenge, and the step that gets there: a rejected or stale one has
    no direct route (decisions.transition_problem), so it names the reopen and then the confirmation,
    or says no use is needed; every other status keeps the confirmation step (an open one's works, and
    a status kblam does not know is K13's to report)."""
    if status not in ("rejected", "stale"):
        return (f"{challenge_id} is {status}; only a confirmed challenge can be used (kblam review "
                f"decide {challenge_id} --status confirmed --by NAME --reason TEXT --expect D)")
    return (f"{challenge_id} is {status}; only a confirmed challenge can be used, and a {status} "
            f"challenge cannot be confirmed directly. If it should be judged again, reopen it (kblam "
            f"review decide {challenge_id} --status open --by NAME --reason TEXT --expect D), then "
            f"confirm it; otherwise no use is needed")


def _use_target(cfg: Config, view, reader, challenge_id: str, finding_id: str, ordinal: int):
    """The finding and the excerpt a use is staged for, after every per-pair check both staging
    commands make, or a StoreError with that check's message: the finding is installed once and parses;
    an excerpt exists at `ordinal`; it is a verified text match (never a hex byte rendering or
    binary-exempt); and the challenge affects it."""
    finding = _finding_once(cfg, view, finding_id)
    matches = matching.finding_matches(view, reader, finding)
    match = next((item for item in matches if item.ordinal == ordinal), None)
    if match is None:
        raise StoreError(f"{finding_id} has no excerpt {ordinal}; it has {len(matches)} verbatim "
                         f"tags (kblam use review {challenge_id} {finding_id} <ordinal> --by NAME "
                         f"--proponent NAME)")
    if match.is_hex:
        raise StoreError(f"excerpt {ordinal} of {finding_id} is a hex byte rendering, which never "
                         f"qualifies as a use")
    if match.binary:
        raise StoreError(f"excerpt {ordinal} of {finding_id} is binary-exempt, and a binary-exempt "
                         f"excerpt never qualifies as a use")
    if not match.verified:
        raise StoreError(f"excerpt {ordinal} of {finding_id} is not a verified text match "
                         f"({match.problem}); fix the excerpt or its citation, then run kblam use "
                         f"review again")
    if (challenge_id, match.key, match.tag_sha256) not in k14.affected_triples(view, reader, finding_id):
        raise StoreError(f"{challenge_id} does not affect excerpt {ordinal} of {finding_id} "
                         f"({match.path}:{_range_text(match.range)}); kblam challenge uses "
                         f"{challenge_id} lists what it affects")
    return finding, match


def _use_record(cfg: Config, info, challenge_id: str, finding_id: str, finding, match, by: str,
                proponent: str, rec_id: str, today: date) -> tuple[dict, dict]:
    """The staged checked-use record and its allocation receipt, as `use review` writes them: bound to
    the challenge's subject digest, the finding and the excerpt, with blank `disposition` and `reason`."""
    citation = {"ordinal": match.ordinal, "path": match.path, "range": list(match.range),
                "tag_sha256": match.tag_sha256}
    data = {"schema": records.SCHEMA, "id": rec_id, "created": today, "creator": by,
            "proponent": proponent, "status": "open", "challenge": challenge_id,
            "challenge_bind": info.digest, "finding": finding_id,
            "finding_fingerprint": fingerprint(finding, cfg.scope_separator),
            "finding_file_sha256": sha256_hex(finding.raw), "citation": citation,
            "disposition": "", "reason": "", "decisions": []}
    allocation = {"id": rec_id, "created": today.isoformat(), "creator": by, "proponent": proponent,
                  "challenge": challenge_id, "challenge_bind": info.digest, "finding": finding_id,
                  "finding_fingerprint": data["finding_fingerprint"],
                  "finding_file_sha256": data["finding_file_sha256"], "citation": citation}
    return data, allocation


def _use_key(data: dict) -> tuple | None:
    """(challenge, finding, excerpt ordinal) a checked use's record names, or None when the record does
    not hold all three in a usable shape."""
    citation = _mapping(data.get("citation"))
    ordinal = citation.get("ordinal")
    challenge, finding = data.get("challenge"), data.get("finding")
    if (isinstance(challenge, str) and isinstance(finding, str)
            and isinstance(ordinal, int) and not isinstance(ordinal, bool)):
        return challenge, finding, ordinal
    return None


def _open_uses(view) -> dict[tuple, object]:
    """The open installed checked use naming each (challenge, finding, excerpt ordinal), by key, in
    view order: a pair an open use names is not staged again, because a second use covers nothing the
    open one does not (k14._CurrentUses.open_for)."""
    found = {}
    for rec in view.records:
        if rec.kind != "checked-use" or rec.status != "open" or not isinstance(rec.data, dict):
            continue
        key = _use_key(rec.data)
        if key is not None:
            found.setdefault(key, rec)
    return found


def _staged_uses(cfg: Config) -> dict[tuple, Path]:
    """The checked use each file in `.kblam/review-staging/` names, by (challenge, finding, excerpt
    ordinal); a file that does not parse is ignored. The view does not read staging, so this is how a
    pair an earlier run (or a hand-staged `use review`) wrote is skipped rather than staged twice."""
    found = {}
    for path in _files(cfg.review_staging_dir):
        rec = records.parse_record(display_path(cfg, path), path.read_bytes())
        if rec.data is None:
            continue
        key = _use_key(rec.data)
        if key is not None:
            found.setdefault(key, path)
    return found


def _read_source(cfg: Config, source_path: str) -> bytes:
    """The working bytes of a challengeable source, or a StoreError: bad syntax, a path outside the
    repository, a protected root, a directory, or a missing file."""
    target = _source_target(cfg, source_path)
    if target.is_dir():
        raise StoreError(f"{source_path} is a directory, not a file; challenge the file that holds the "
                         f"assertion")
    if not target.is_file():
        raise StoreError(f"{source_path} does not exist; give a path relative to the repository root")
    return target.read_bytes()


def _source_target(cfg: Config, source_path: str) -> Path:
    """The resolved path of a challengeable source, or a StoreError: bad syntax, a path outside the
    repository, or a protected root. The path need not exist and need not be a file."""
    if not isinstance(source_path, str):
        raise StoreError(f"source path {source_path!r} is not a path")
    problem = paths.syntax_problem(source_path)
    if problem is not None:
        raise StoreError(f"{source_path!r} is not a repository-relative path: {problem}")
    try:
        target = paths.resolve(cfg, source_path)
    except paths.PathRefused as exc:
        raise StoreError(f"{source_path!r} cannot be challenged: {exc}") from exc
    where = paths.protected(cfg, target)
    if where is not None:
        raise StoreError(f"{source_path} lies under {_protected_name(cfg, where, target)}, which is never "
                         f"a source; challenge the document the claim came from")
    return target


# Every character a plain git path, rev or folder name uses: a word of only these prints as it is.
_SHELL_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._/@%+=:,~-")


def _shell_word(word: str) -> str:
    """`word` as one POSIX shell word in a printed command: unchanged when every character is in
    [A-Za-z0-9._/@%+=:,~-] and it does not start with `~` or `@` (a leading `~` would expand to a home
    path, and `@` starts a glob qualifier in some shells), else single-quoted, a `'` inside written as
    `'\\''`."""
    if word and word[0] not in "~@" and all(char in _SHELL_SAFE for char in word):
        return word
    return "'" + word.replace("'", "'\\''") + "'"


def _rev_refusal(source_path: str, rev: str, found: gitpin.RevBlob, working: bool) -> str | None:
    """The refusal for a `--rev` read that found no blob, naming the step that fixes it, or None.
    `working` says whether the working file exists; without one there is no step left to name, so the
    message says to leave it as it is. Every command it prints is quoted with _shell_word."""
    where = "this repository" if found.repo == "." else found.repo
    if found.problem == "no_worktree":
        start = (f"{source_path} is not in a Git repository, so there is no commit {rev} to read it "
                 f"from; ")
        if working:
            return start + "run kblam challenge new without --rev to challenge the working file"
        return start + "there is no working file to challenge either, so leave it as it is and tell the user"
    if found.problem == "outside":
        start = (f"{source_path} is in the Git repository at {found.toplevel}, which is outside this "
                 f"repository, so kblam cannot pin it; ")
        if working:
            return start + "run kblam challenge new without --rev to challenge the working file"
        return start + "there is no working file to challenge either, so leave it as it is and tell the user"
    if found.problem == "no_commit":
        return (f"{rev} names no commit in {where}, the Git repository that holds {source_path}; list its "
                f"commits from the repository root with: git -C {_shell_word(found.repo)} log --oneline "
                f"--all -- {_shell_word(found.rel)}")
    if found.problem == "absent":
        return (f"{source_path} does not exist at {rev} (commit {found.commit[:12]}) in {where} (Git "
                f"compares paths case-sensitively, so check the path's case); list the commits that "
                f"changed it from the repository root with: git -C {_shell_word(found.repo)} log "
                f"--oneline --all -- {_shell_word(found.rel)}")
    if found.problem == "not_a_file":
        return (f"{source_path} is not a file at {rev} (commit {found.commit[:12]}): Git records a "
                f"directory, a symlink or a submodule there; challenge the file that holds the "
                f"assertion; if no file holds it now, leave it as it is and tell the user")
    return None


def _protected_name(cfg: Config, where: str, target: Path) -> str:
    """What a refusal names as the protected root `target` lies under: paths.protected gives the class of
    root, and a history path is named as the folder kblam.toml configures, not as the literal word
    "history"."""
    if where == "history":
        for directory in cfg.history_dirs:
            folder = directory.strip("/")
            if folder and _under(target, (cfg.repo_root / folder).resolve(strict=False)):
                return f"{folder}/"
    return {"findings": f"{cfg.findings_dir}/", "review": f"{cfg.review_dir}/", "state": ".kblam/"}.get(
        where, where)


def _under(target: Path, root: Path) -> bool:
    """`target` is `root` or lies under it, case-insensitively on Windows, as paths.paths compares."""
    target_text, root_text = os.path.normcase(str(target)), os.path.normcase(str(root))
    return target_text == root_text or target_text.startswith(root_text.rstrip(os.sep) + os.sep)


def _challengeable_text(raw: bytes) -> str:
    """The source's LF-normalised text, or a StoreError for a binary source: a NUL byte, or not UTF-8."""
    if b"\0" in raw:
        raise StoreError("a binary source cannot be challenged in schema 1")
    try:
        return normalise_newlines(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise StoreError("a binary source cannot be challenged in schema 1") from None


def _capture(text: str, lines: tuple[int, int]) -> tuple[str, int]:
    """(the assertion text, its occurrence) for lines A-B of `text`: the lines joined without a final
    newline, and matching.assertion_match's occurrence among all matches in the whole source. A refused
    location raises StoreError with its own message: lines outside the source (matching's own wording),
    a range that holds no text at all, or an ambiguous match."""
    first, last = lines
    if first < 1 or last < first or last > len(matching.line_starts(text)):
        located = matching.assertion_match(text, "", (first, last))
        raise StoreError(located)       # matching owns the out-of-range wording
    captured = _lines_text(text, first, last)
    if not captured.strip():
        raise StoreError(f"lines {first}-{last} hold no text to challenge")
    located = matching.assertion_match(text, captured, (first, last))
    if isinstance(located, str):
        raise StoreError(located)
    occurrence, _span = located
    return captured, occurrence


def _lines_text(text: str, first: int, last: int) -> str:
    """Lines `first`-`last` of `text` joined with newlines and without a final newline, as
    matching.line_starts and matching.assertion_match bound them; "" when the range is outside it (the
    refusal comes from assertion_match's own wording)."""
    starts = matching.line_starts(text)
    if first < 1 or last < first or last > len(starts):
        return ""
    begin = starts[first - 1]
    end = starts[last] - 1 if last < len(starts) else len(text) - (1 if text.endswith("\n") else 0)
    return text[begin:end]


def _line_range(lines) -> tuple[int, int]:
    """`--lines A-B` as (A, B), 1 <= A <= B; anything else is a StoreError."""
    if (isinstance(lines, (tuple, list)) and len(lines) == 2
            and all(isinstance(n, int) and not isinstance(n, bool) for n in lines)
            and 1 <= lines[0] <= lines[1]):
        return lines[0], lines[1]
    raise StoreError(f"--lines {lines!r} must be A-B with 1 <= A <= B")


def _as_written(source_path: str) -> str:
    """The path as a record keeps it: `\\` turned to `/` and a leading `./` dropped (SPEC §5.2.2)."""
    text = source_path.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _check_id(rec_id, kind: str) -> str:
    if not (isinstance(rec_id, str) and records.ID_RE.fullmatch(rec_id)
            and rec_id.startswith(f"{kind}-")):
        raise StoreError(f"{rec_id!r} is not a {decisions.KIND_WORDS[kind]} ID like {kind}-0001")
    return rec_id


def _check_finding_id(finding_id) -> str:
    if not (isinstance(finding_id, str) and FINDING_ID_RE.fullmatch(finding_id)):
        raise StoreError(f"{finding_id!r} is not a finding ID like F-0137")
    return finding_id


def _check_name(value, what: str) -> str:
    if not (isinstance(value, str) and records.NAME_RE.fullmatch(value)):
        raise StoreError(f"{what} {value!r} is not a name: letters, digits, '.', '_', '@' and '-', "
                         f"starting with a letter or a digit")
    return value


# --- text helpers -------------------------------------------------------------------------------


def _mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def _number_text(value) -> str:
    """An integer as text (a citation's `ordinal`); "" when it is missing or of another type."""
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else ""


def _joined(value) -> str:
    """A list of strings as one line, or "none" when it is empty or not a list."""
    if not isinstance(value, list) or not value:
        return "none"
    return ", ".join(str(item) for item in value)


def _range_text(value) -> str:
    """A range as "63-65" or "0x40"'s offset form [N] -> "N"; "" when it is not a list of integers."""
    if (isinstance(value, (list, tuple)) and value
            and all(isinstance(n, int) and not isinstance(n, bool) for n in value)):
        return "-".join(str(n) for n in value)
    return ""


def _field(out: list[str], label: str, value) -> None:
    """`label: value`, with a multi-line value continued indented under the label; a blank value is left
    as an empty `label:` line (only a malformed record has one)."""
    text = _text(value)
    first, _, rest = text.partition("\n")
    out.append(f"{label}: {first}")
    if rest:
        out += [f"  {line}" for line in rest.split("\n")]


def _version_text(source: dict) -> str:
    """A challenge's source version: the pin's blob ID, the snapshot path, or "provisional"."""
    ref = records.file_ref(source)
    if ref.pin is not None:
        return ref.pin.blob
    if isinstance(ref.snapshot, str) and ref.snapshot:
        return ref.snapshot
    return "provisional"


def _state_text(resolved) -> str:
    """A resolved reference's state, with the resolver's message when it is not available."""
    if resolved is None:
        return "unavailable (the record has no source to resolve)"
    text = resolved.state.value
    if not resolved.state.available and resolved.message:
        text += f" ({resolved.message})"
    return text


def _basis_lines(reader, basis, source: dict) -> list[str]:
    """One line per basis entry: its path, state, locator, role and provenance, then for a computed
    entry one indented line for the script and one per input with their states. A basis entry on the
    source's canonical key and without a pin of its own is read at the source's pin (SPEC §5.2.3)."""
    if not isinstance(basis, list) or not basis:
        return ["  none"]
    pinned_source = records.file_ref(source) if isinstance(source.get("path"), str) else None
    out = []
    for entry in basis:
        if not isinstance(entry, dict):
            out.append(f"  {entry!r}")
            continue
        resolved = reader.resolve(records.file_ref(entry), pinned_source=pinned_source)
        out.append(f"  {_text(entry.get('path'))} {_state_text(resolved)}: "
                   f"{_text(entry.get('locator'))} ({_text(entry.get('role'))}, "
                   f"{_text(entry.get('provenance'))})")
        if entry.get("provenance") == "computed":
            out += _computed_lines(reader, entry)
    return out


def _computed_lines(reader, entry: dict) -> list[str]:
    """A computed basis entry's script and inputs, each with the state it resolves to."""
    lines = []
    script = entry.get("script")
    if isinstance(script, dict):
        lines.append(f"    script {_text(script.get('path'))} {_two_key_state(reader, script)}")
    inputs = entry.get("inputs")
    if isinstance(inputs, list):
        for nested in inputs:
            if isinstance(nested, dict):
                lines.append(f"    input {_text(nested.get('path'))} {_two_key_state(reader, nested)}")
    return lines


def _two_key_state(reader, nested: dict) -> str:
    """The state of a computed entry's `{path, sha256}` reference, as _state_text prints it."""
    path = nested.get("path")
    if not isinstance(path, str):
        return State.UNAVAILABLE.value
    sha256 = nested.get("sha256")
    return _state_text(reader.resolve(FileRef(path, sha256 if isinstance(sha256, str) else None,
                                             None, None, None, None)))


def _decision_lines(entries) -> list[str]:
    """One line per decision: date, by, status, reason, the evidence paths and the bind's 12-hex
    prefix."""
    if not isinstance(entries, list) or not entries:
        return ["  none"]
    out = []
    for entry in entries:
        if not isinstance(entry, dict):
            out.append(f"  {entry!r}")
            continue
        line = (f"  {_text(entry.get('date'))} {_text(entry.get('by'))} "
                f"{_text(entry.get('status'))}: {_text(entry.get('reason'))}")
        evidence = entry.get("evidence")
        if isinstance(evidence, list) and evidence:
            paths_ = ", ".join(_text(item.get("path")) for item in evidence if isinstance(item, dict))
            line += f" [evidence: {paths_}]"
        bind = entry.get("bind")
        if isinstance(bind, str) and bind:
            line += f" bind {bind[:12]}"
        out.append(line)
    return out


def _relation_line(relation: k14.Relation) -> str:
    """One `challenge uses` line: the finding and where it is, the excerpt ordinal, the relation and the
    level in words, and the command that addresses it."""
    where = f"{relation.path}:{relation.line}"
    ordinal = f" excerpt {relation.ordinal}" if relation.ordinal is not None else ""
    level = f"covered by {relation.use}" if relation.use else relation.level
    line = f"{relation.finding} {where}{ordinal} {relation.relation}: {level}"
    return f"{line}; {relation.command}" if relation.command else line
