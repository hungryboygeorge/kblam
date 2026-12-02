"""The decider check (SPEC §6; M5): candidate pairs, quantity comparison and the §6.4 decision policy.

Candidate selection (§6.1), scope gating and quantity comparison (§6.3) are code. Similar findings
are scored by a local ollama embedding when one is available and by BM25 otherwise, with one
mechanism for the whole check (§6.1 Choosing, M6.7). The decider is asked only the questions an
enabled verdict reads: a KB whose `[decider.thresholds]` enables no verdict sends nothing, and only
§6.3 applies. A verdict that the committed resolutions (kblam.resolutions.jsonl, §6.4) cover is
suppressed. Each check is logged to `.kblam/checks.jsonl` (IDs, fingerprints and verdicts; never
finding text).
"""

from __future__ import annotations

import json
import math
import re
import sys
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import PurePosixPath

from kblam import decider_prompts, resolutions
from kblam.config import CONFIG_NAME, Config, ConfigError
from kblam.decider import (
    CACHE_NAME,
    CallLog,
    DeciderClient,
    DeciderSettings,
    DeciderUnavailable,
    PairCache,
    Side,
    cache_key,
    decider_settings,
)
from kblam.embed import EmbedUnavailable, Embedder, probe, title_and_claim
from kblam.finding import Finding, fingerprint, id_number, plain_data, split_scope
from kblam.rules import reported_label
from kblam.view import KBView

CHECK_LOG_NAME = "checks.jsonl"
STAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"  # decider.CallLog.write prepends `ts` in this form (UTC)


def fallback_checks_since(cfg: Config, since: float) -> list[str]:
    """Finding IDs with a decider check after `since` (epoch seconds) that ran on the BM25 fallback.

    The latest fallback record per finding decides; a later embedding record does not clear it, because
    the line's claim is that a check since `since` ran on the fallback. A fallback is `similarity`
    starting "bm25 (" — the label a failed embedding attempt leaves. Plain "bm25" is the mechanism a KB
    with `embedding_model = ""` configured, not a fallback, and never counts. Records are read from
    .kblam/checks.jsonl; a malformed line is skipped."""
    try:
        lines = (cfg.state_dir / CHECK_LOG_NAME).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    latest: dict[str, float] = {}
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        similarity, finding_id = record.get("similarity"), record.get("finding_id")
        if not (isinstance(similarity, str) and similarity.startswith("bm25 (")
                and isinstance(finding_id, str) and finding_id):
            continue
        stamp = record.get("ts")
        if not isinstance(stamp, str):
            continue
        try:
            when = datetime.strptime(stamp, STAMP_FORMAT).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        if when <= since:
            continue
        if finding_id not in latest or when >= latest[finding_id]:
            latest[finding_id] = when
    return sorted(latest)


SAME_FACT = "same_fact"
RESTATES = "restates_and_extends"
CONFLICT = "cannot_both_be_true"
REVISION = "revision"
QUANTITY_CONFLICT = "quantity_conflict"
LOW_CONFIDENCE = "low_confidence"
RELATION_VERDICTS = (SAME_FACT, CONFLICT, RESTATES)  # relation options a threshold can make fire
MODES = ("reject", "review")
BATCH_SIZE = 500  # answers per progress line in `kblam audit`

# §6.1 similarity: BM25 over each finding's title and claim paragraph.
BM25_K1 = 1.2
BM25_B = 0.75
TOKEN_RE = re.compile(r"[\w./-]+")  # \w: letters, digits and _ (Unicode)
TRAILING_PUNCTUATION = ".-/"
# Lucene's English stop set (EnglishAnalyzer.ENGLISH_STOP_WORDS_SET): small, fixed and project-neutral.
STOP_WORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "if", "in", "into", "is", "it",
    "no", "not", "of", "on", "or", "such", "that", "the", "their", "then", "there", "these", "they",
    "this", "to", "was", "will", "with",
})


# --- §6.4 policy ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Threshold:
    mode: str
    p: float | None = None           # relation verdicts
    confidence: float | None = None
    noul: float | None = None        # revision


@dataclass(frozen=True)
class Policy:
    """`[decider.thresholds]`. A verdict with no entry is disabled. Each question's thresholds hold for the
    wording whose id they record (§6.2, §6.4): relation_prompt_id and revision_prompt_id, or, in a table
    written before M6.10, the combined prompt_id, which stands for both questions while it is current."""

    served_model: str | None
    prompt_id: str | None                   # the combined id; None when each question's id is recorded
    verdicts: dict[str, Threshold]
    low_confidence_review: float | None
    relation_prompt_id: str | None = None
    revision_prompt_id: str | None = None

    @property
    def asks_relation(self) -> bool:
        return any(v in self.verdicts for v in RELATION_VERDICTS) or self.low_confidence_review is not None

    @property
    def asks_revision(self) -> bool:
        return REVISION in self.verdicts

    @property
    def enabled(self) -> bool:
        return self.asks_relation or self.asks_revision


def _unit_number(where: str, value) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 1:
        raise ConfigError(f"{CONFIG_NAME}: [decider.thresholds] {where} must be a number from 0 to 1, got {value!r}")
    return float(value)


# §6.2: the id of each question's wording, as `[decider.thresholds]` records it; (key, question, the default's id)
QUESTION_IDS = (("relation_prompt_id", decider_prompts.RELATION_KEY, "6d79e4e0e409"),
                ("revision_prompt_id", decider_prompts.REVISION_KEY, "d9a34c823fe3"))


def parse_policy(thresholds: dict) -> Policy:
    """SPEC §9 `[decider.thresholds]`: served_model, the prompt ids, one inline table per verdict, and
    optional low_confidence_review. The prompt ids are relation_prompt_id and revision_prompt_id, one
    per question (§6.2), or the combined prompt_id recorded before M6.10, but not both styles. An
    enabled verdict needs served_model and the id of every question an enabled verdict reads."""
    if "prompt_version" in thresholds:
        raise ConfigError(f"{CONFIG_NAME}: [decider.thresholds] prompt_version is gone: "
                          f"{decider_prompts.PROMPT_MOVED}")
    allowed = ("served_model", "relation_prompt_id", "revision_prompt_id", "prompt_id", "low_confidence_review",
               *RELATION_VERDICTS, REVISION)
    unknown = sorted(set(thresholds) - set(allowed))
    if unknown:
        raise ConfigError(f"{CONFIG_NAME}: unknown [decider.thresholds] key(s) {', '.join(unknown)}; "
                          f"allowed: {', '.join(allowed)}")
    per_question = [key for key, _question, _default in QUESTION_IDS if key in thresholds]
    if "prompt_id" in thresholds and per_question:
        raise ConfigError(f"{CONFIG_NAME}: [decider.thresholds] records both prompt_id and "
                          f"{' and '.join(per_question)}. prompt_id is the id of the whole prompt, recorded before "
                          f"each question had its own; record relation_prompt_id and revision_prompt_id (kblam "
                          f"prompt-id prints them) and delete prompt_id")
    verdicts = {}
    for name in (*RELATION_VERDICTS, REVISION):
        if name not in thresholds:
            continue
        entry = thresholds[name]
        need = ("noul", "mode") if name == REVISION else ("p", "confidence", "mode")
        if not isinstance(entry, dict) or set(entry) != set(need):
            shape = ("{ noul = 0.75, mode = \"reject\" }" if name == REVISION
                     else "{ p = 0.67, confidence = 0.59, mode = \"reject\" }")
            raise ConfigError(f"{CONFIG_NAME}: [decider.thresholds] {name} must be {shape}")
        if entry["mode"] not in MODES:
            raise ConfigError(f"{CONFIG_NAME}: [decider.thresholds] {name} mode must be one of "
                              f"{', '.join(MODES)}, got {entry['mode']!r}")
        numbers = {k: _unit_number(f"{name}.{k}", entry[k]) for k in need if k != "mode"}
        verdicts[name] = Threshold(mode=entry["mode"], **numbers)
    low = thresholds.get("low_confidence_review")
    if low is not None:
        low = _unit_number("low_confidence_review", low)

    served, prompt = thresholds.get("served_model"), thresholds.get("prompt_id")
    policy = Policy(served, prompt, verdicts, low, thresholds.get("relation_prompt_id"),
                    thresholds.get("revision_prompt_id"))
    if policy.enabled:
        if not isinstance(served, str) or not served:
            raise ConfigError(f"{CONFIG_NAME}: [decider.thresholds] served_model must name the served model "
                              f"the thresholds were calibrated on, e.g. \"liquid/d1.3-ultra-20261130\"")
        if "prompt_id" in thresholds:  # the combined id stands for both questions
            if not isinstance(prompt, str) or not prompt:
                raise ConfigError(f"{CONFIG_NAME}: [decider.thresholds] prompt_id must be the id of the prompt these "
                                  f"thresholds were calibrated on, as kblam prompt-id prints it, "
                                  f"e.g. \"4dda2f781f12\"")
            return policy
        enabled = {decider_prompts.RELATION_KEY: policy.asks_relation,
                   decider_prompts.REVISION_KEY: policy.asks_revision}
        for key, question, default in QUESTION_IDS:
            value = thresholds.get(key)
            if enabled[question] and (not isinstance(value, str) or not value):
                raise ConfigError(f"{CONFIG_NAME}: [decider.thresholds] {key} must be the id of the prompt's "
                                  f"{question} question these thresholds were calibrated on, as kblam prompt-id "
                                  f"prints it (its \"{question}:\" line), e.g. \"{default}\"")
    return policy


# --- §6.1 candidates --------------------------------------------------------------------------


def _meta(finding: Finding) -> dict:
    return finding.meta if isinstance(finding.meta, dict) else {}


def scope_parts(values, separator: str = "/") -> frozenset[str]:
    """A scope value containing `separator` stands for each of its parts, and with "" no value splits
    ([kb] scope_separator, SPEC §4, §9)."""
    return frozenset(split_scope(values, separator))


def scopes_overlap(a, b, separator: str = "/", wildcard: str = "any") -> bool:
    """`wildcard` overlaps every scope, and with "" none does; otherwise the part sets must intersect
    ([kb] scope_separator and scope_wildcard, SPEC §6.1 Scope gating, §9). A check passes its view's
    configuration; the defaults are [kb]'s."""
    pa, pb = scope_parts(a, separator), scope_parts(b, separator)
    if wildcard and (wildcard in pa or wildcard in pb):
        return True
    return bool(pa & pb)


def _scope(finding: Finding) -> list:
    scope = plain_data(_meta(finding).get("scope"))
    if isinstance(scope, str):
        return [scope]
    return scope if isinstance(scope, list) else []


def _hex(digits: str) -> str:
    return f"0x{int(digits, 16):X}"


def _anchor(text: str) -> str:
    text = " ".join(text.split())
    match = re.fullmatch(r"0[xX]([0-9A-Fa-f]+)", text)
    return _hex(match.group(1)) if match else text.casefold()


def anchors_of(finding: Finding) -> frozenset[str]:
    """Declared anchors only. Hex is compared by value (0x001a2b3c == 0x1A2B3C); other anchors
    case-insensitively with whitespace runs collapsed."""
    declared = _meta(finding).get("anchors")
    if not isinstance(declared, list):
        return frozenset()
    return frozenset(_anchor(a) for a in declared if isinstance(a, str) and a.strip())


def _evidence(finding: Finding) -> list[PurePosixPath]:
    items = _meta(finding).get("evidence")
    if not isinstance(items, list):
        return []
    paths = []
    for item in items:
        if isinstance(item, str) and item.strip():
            paths.append(PurePosixPath(item.strip().replace("\\", "/").rstrip("/")))
    return paths


def _shared_evidence(a: list[PurePosixPath], b: list[PurePosixPath]) -> list[str]:
    """Evidence paths of `a` that equal, contain or sit inside one of `b`'s."""
    return sorted({p.as_posix() for p in a for q in b if p == q or p in q.parents or q in p.parents})


def _depends(finding: Finding) -> set[str]:
    depends = _meta(finding).get("depends_on")
    return {str(k) for k in depends} if isinstance(depends, dict) else set()


def tokens(text: str) -> list[str]:
    """Lowercased runs of letters, digits, `_`, `.`, `-` and `/`, trailing `.`, `-` and `/` stripped,
    stop words dropped, no stemming: `0x1A2B3C`, `MX-200` and `foo_bar()` stay whole."""
    out = []
    for match in TOKEN_RE.finditer(text.lower()):
        token = match.group(0).rstrip(TRAILING_PUNCTUATION)
        if token and token not in STOP_WORDS:
            out.append(token)
    return out


def _document(finding: Finding) -> list[str]:
    return tokens(title_and_claim(finding))


class Corpus:
    """BM25 statistics over every readable finding in a view (the whole KB, every topic)."""

    def __init__(self, view: KBView):
        self.view = view
        self.postings: dict[str, list[tuple[str, int]]] = {}   # token -> [(finding path, term frequency)]
        self.lengths: dict[str, int] = {}
        for finding in view.findings:
            if not finding.ok or not finding.file_id:
                continue
            document = _document(finding)
            self.lengths[finding.path] = len(document)
            for token, count in sorted(Counter(document).items()):
                self.postings.setdefault(token, []).append((finding.path, count))
        self.average = sum(self.lengths.values()) / len(self.lengths) if self.lengths else 0.0

    def scores(self, query: list[str]) -> dict[str, float]:
        """BM25 of `query` against each document, by finding path; absent means 0. Each query token
        counts once. IDF is ln(1 + (N - n + 0.5) / (n + 0.5)), positive for every token that occurs,
        so a document scores 0 exactly when it shares no token with the query. Tokens are summed in
        sorted order, so equal documents score exactly equal."""
        total = len(self.lengths)
        scores: dict[str, float] = {}
        for token in sorted(set(query)):
            postings = self.postings.get(token)
            if not postings:
                continue
            idf = math.log(1 + (total - len(postings) + 0.5) / (len(postings) + 0.5))
            for path, count in postings:
                norm = 1 - BM25_B + BM25_B * self.lengths[path] / self.average
                scores[path] = scores.get(path, 0.0) + idf * count * (BM25_K1 + 1) / (count + BM25_K1 * norm)
        return scores


@dataclass(frozen=True)
class Similarity:
    """The similar ranking for one check (SPEC §6.1): every other finding's raw score by path, the
    topic bonus to apply, and the label `checks.jsonl` records.

    One mechanism scores the whole check. Embeddings carry no topic bonus and exclude nobody — a
    paraphrase that shares no token is exactly what they are for. BM25 adds `topic_bonus` times the
    top score to same-topic findings and never makes an unlinked finding with no shared token a
    candidate."""

    label: str                  # "embed <model>" | "bm25 (<reason>)" | "bm25"
    scores: dict[str, float]    # finding path -> raw score; absent means 0
    topic_bonus: float
    embedding: bool


@dataclass(frozen=True)
class Candidate:
    finding: Finding
    finding_id: str
    fingerprint: str
    depends: bool               # a depends_on edge in either direction
    anchors: tuple[str, ...]    # shared declared anchors
    evidence: tuple[str, ...]   # shared evidence paths
    similar: float              # the mechanism's raw score: cosine, or BM25 (0 = no shared token)
    bonus: float                # topic_bonus x the top score, for a similar finding in the same topic
    link_bonus: float           # link_bonus x the top score, once, for a shared anchor or evidence path
    scope_overlap: bool
    embedding: bool             # scored by an embedding, so the reason names the cosine

    @property
    def linked(self) -> bool:
        return self.depends or bool(self.anchors) or bool(self.evidence)

    @property
    def score(self) -> float:
        return self.similar + self.bonus + self.link_bonus

    def reasons(self) -> list[str]:
        """The links, then, for every candidate but a dependency, the score and its terms (zero
        terms omitted; with no bonus, just the raw score)."""
        out = ["depends_on"] if self.depends else []
        out += [f"anchor {a}" for a in self.anchors] + [f"evidence {e}" for e in self.evidence]
        if self.depends:
            return out
        if not self.bonus and not self.link_bonus:
            return out + [f"similar {self.similar:.4f}" + (" (embed)" if self.embedding else "")]
        terms = [("embed" if self.embedding else "bm25", self.similar), ("topic", self.bonus),
                 ("link", self.link_bonus)]
        detail = " + ".join(f"{name} {value:.4f}" for name, value in terms if value)
        return out + [f"similar {self.score:.4f} ({detail})"]


@dataclass
class Selection:
    candidates: list[Candidate] = field(default_factory=list)       # scopes overlap, within the budget
    over_budget: list[Candidate] = field(default_factory=list)      # scopes overlap, ranked past the budget
    different_scope: list[Candidate] = field(default_factory=list)  # disjoint scopes: the decider is not asked


def _rank(c: Candidate) -> tuple:
    # SPEC §6.1 (M6.8): dependencies first, then every other finding; within each, by score with its
    # bonuses, and by ID among equal scores.
    return (not c.depends, -c.score, id_number(c.finding_id))


def select_candidates(view: KBView, finding: Finding, max_candidates: int, topic_bonus: float,
                      similarity: Similarity | None = None, *, link_bonus: float) -> Selection:
    """The dependencies, then the other findings by score, ranked (SPEC §6.1). A shared anchor or
    evidence path adds `link_bonus` times the top raw score, once. `similarity` is the check's one
    mechanism; without one this scores BM25 over `view`. A finding is never its own candidate, and in
    BM25 a finding with no link and no shared token is never one."""
    if similarity is None:
        similarity = Similarity("bm25", Corpus(view).scores(_document(finding)), topic_bonus, embedding=False)
    topic = _meta(finding).get("topic")
    anchors = anchors_of(finding)
    evidence = _evidence(finding)
    depends = _depends(finding)
    scope = _scope(finding)
    raw = similarity.scores
    others = [o for o in view.findings if o.ok and o.file_id and o.file_id != finding.file_id]
    top = max((raw.get(o.path, 0.0) for o in others), default=0.0)
    matched = []
    for other in others:
        similar = raw.get(other.path, 0.0)
        same_topic = topic is not None and _meta(other).get("topic") == topic
        shared_anchors = tuple(sorted(anchors & anchors_of(other)))
        shared_evidence = tuple(_shared_evidence(evidence, _evidence(other)))
        candidate = Candidate(
            finding=other,
            finding_id=other.file_id,
            fingerprint=fingerprint(other, view.cfg.scope_separator),
            depends=other.file_id in depends or finding.file_id in _depends(other),
            anchors=shared_anchors,
            evidence=shared_evidence,
            similar=similar,
            bonus=similarity.topic_bonus * top if same_topic and similar > 0 else 0.0,
            link_bonus=link_bonus * top if shared_anchors or shared_evidence else 0.0,
            scope_overlap=scopes_overlap(scope, _scope(other), view.cfg.scope_separator,
                                         view.cfg.scope_wildcard),
            embedding=similarity.embedding,
        )
        # BM25 excludes a finding that shares no token; an embedding excludes none (SPEC §6.1)
        if candidate.linked or similarity.embedding or similar > 0:
            matched.append(candidate)
    matched.sort(key=_rank)
    overlapping = [c for c in matched if c.scope_overlap]
    return Selection(candidates=overlapping[:max_candidates], over_budget=overlapping[max_candidates:],
                     different_scope=[c for c in matched if not c.scope_overlap])


# --- §6.3 quantities --------------------------------------------------------------------------


@dataclass(frozen=True)
class QuantityConflict:
    name: str
    existing_value: float
    existing_unit: str
    new_value: float
    new_unit: str


def _quantities(finding: Finding) -> list[tuple[str, str, float, str]]:
    """(normalised name, name as written, value, unit) for each well-formed quantity."""
    items = _meta(finding).get("quantities")
    out = []
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        name, value = item.get("name"), item.get("value")
        if not isinstance(name, str) or not name.strip():
            continue
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        unit = item.get("unit")
        unit = " ".join(unit.split()) if isinstance(unit, str) else ""
        out.append((" ".join(name.split()).casefold(), " ".join(name.split()), float(value), unit))
    return out


def _differ(a: float, b: float, tolerance: float) -> bool:
    return not math.isclose(a, b, rel_tol=tolerance, abs_tol=0.0) if tolerance else a != b


def quantity_conflicts(existing: Finding, new: Finding, tolerance: float) -> list[QuantityConflict]:
    """Same-named quantities whose units differ or whose values differ by more than `tolerance`
    (relative). Names match case-insensitively with whitespace runs collapsed."""
    conflicts = []
    theirs = _quantities(existing)
    for key, name, value, unit in _quantities(new):
        for other_key, _other_name, other_value, other_unit in theirs:
            if key == other_key and (unit != other_unit or _differ(value, other_value, tolerance)):
                conflicts.append(QuantityConflict(name, other_value, other_unit, value, unit))
    return conflicts


# --- verdicts ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    """One verdict that fired. `mode` is the effective one (after a model/prompt mismatch downgrade).
    Each side is named by its ID, its fingerprint, which items carry, and its state hash (§6.5), which
    resolutions are keyed by."""

    verdict: str
    mode: str
    new_id: str
    new_fp: str
    existing_id: str | None     # None for revision
    existing_fp: str | None
    message: str
    winner: str | None = None
    p: float | None = None
    confidence: float | None = None
    noul: float | None = None
    new_state: str | None = None
    existing_state: str | None = None   # None for revision

    def scores(self) -> str:
        parts = []
        if self.p is not None:
            parts.append(f"p {self.p:.2f}")
        if self.confidence is not None:
            parts.append(f"confidence {self.confidence:.2f}")
        if self.noul is not None:
            parts.append(f"noul {self.noul:.2f}")
        return ", ".join(parts)

    def shown(self) -> str:
        """`<verdict> <new> vs <existing> (scores)`: the head of describe(), without the message."""
        who = self.new_id + (f" vs {self.existing_id}" if self.existing_id else "")
        scores = self.scores()
        return f"{self.verdict} {who}" + (f" ({scores})" if scores else "")

    def describe(self) -> str:
        """`<verdict> <new> vs <existing> (scores): message`, without the mode."""
        return f"{self.shown()}: {self.message}"


@dataclass
class NotRaised:
    """A restates_and_extends verdict on a pair the rule below rules out, so it is not raised: the two
    findings are linked through depends_on, or the existing one is reported and the new one is not.
    `reason` is `depends_on` or `reported`; `closed_id` is set by review.record when it closes the
    review item an earlier check raised for this verdict."""

    verdict: Verdict
    reason: str
    why: str
    closed_id: str | None = None

    def describe(self) -> str:
        closed = f" It closed {self.closed_id}, which an earlier check raised." if self.closed_id else ""
        return (f"{self.verdict.shown()}, because {self.why}.{closed} The contradiction and same-fact "
                f"checks still ran; nothing to do.")


def _format_value(value: float, unit: str) -> str:
    text = f"{value:g}"
    return f"{text} {unit}" if unit else text


def _message(verdict: str, existing: str | None, *, p: float | None = None, winner: str | None = None,
             confidence: float | None = None, quantity: QuantityConflict | None = None) -> str:
    if verdict == SAME_FACT:
        return f"{existing} already states this; edit {existing} instead (kblam edit {existing})"
    if verdict == CONFLICT:
        return (f"probable conflict with {existing} (p={p:.2f}): rewrite {existing} in place so it states the "
                f"current fact, or correct this finding")
    if verdict == RESTATES:
        return f"this restates {existing} and adds detail; move the detail into {existing} (kblam edit {existing})"
    if verdict == REVISION:
        return ("this reads as a correction; rewrite the original finding instead. A negation opener (\"X does "
                "not carry Y\") or \"the KB states the opposite:\" can trigger this; state the current fact "
                "directly, for example \"X carries Z\".")
    if verdict == LOW_CONFIDENCE:
        return (f"the decision model could not place this against {existing} "
                f"(winner {winner}, confidence {confidence:.2f}); read both")
    q = quantity
    return (f"{existing} gives {q.name} = {_format_value(q.existing_value, q.existing_unit)} and this finding "
            f"gives {_format_value(q.new_value, q.new_unit)}; rewrite {existing} in place, correct this finding, "
            f"or rename the quantity if they measure different things")


@dataclass
class CheckResult:
    finding_id: str
    fingerprint: str
    command: str
    similarity: str                                           # checks.jsonl §6.1: "embed <model>" or "bm25 (<reason>)"
    candidates: list[str] = field(default_factory=list)       # finding IDs asked about (or compared)
    over_budget: list[str] = field(default_factory=list)
    different_scope: list[str] = field(default_factory=list)
    verdicts: list[Verdict] = field(default_factory=list)     # fired and not resolved as distinct
    suppressed: list[Verdict] = field(default_factory=list)   # fired, but a resolution covers it (§6.4)
    not_raised: list[NotRaised] = field(default_factory=list)  # restates on a linked or reported pair
    unavailable: list[str] = field(default_factory=list)      # questions the decider could not answer, with the reason
    mismatch: str | None = None                               # re-calibration warning (§6.4)
    decider_enabled: bool = True

    @property
    def rejected(self) -> list[Verdict]:
        return [v for v in self.verdicts if v.mode == "reject"]

    @property
    def complete(self) -> bool:
        return not self.unavailable


# --- the checker ------------------------------------------------------------------------------


# The checker's answers are keyed, like the pair cache, by the sides' state hashes (§6.5).
def _relation_key(existing_state: str, new_state: str) -> tuple:
    return ("relation", existing_state, new_state)


def _revision_key(new_state: str) -> tuple:
    return ("revision", new_state)


def _question(verdict: str) -> str:
    """The decider question a decider verdict answers (§6.2): `revision` its own, every other the relation's."""
    return decider_prompts.REVISION_KEY if verdict == REVISION else decider_prompts.RELATION_KEY


def not_raised_rule(cfg: Config, existing: Finding, new: Finding) -> tuple[str, str] | None:
    """(reason, why) when §6.4 (M6.12) rules a restates_and_extends verdict out in this direction: the
    findings are linked through depends_on (either way), or `existing` is reported and `new` is not, since
    no finding may build on a reported one and its detail cannot move there. None otherwise. `new` and
    `existing` play the verdict's roles, so the `reported` clause keeps its direction."""
    existing_id, new_id = existing.file_id, new.file_id
    if existing_id in _depends(new):
        return "depends_on", (f"{new_id} lists {existing_id} in depends_on, so it is meant to build on "
                              f"{existing_id}")
    if new_id in _depends(existing):
        return "depends_on", (f"{existing_id} lists {new_id} in depends_on, so it is meant to build on "
                              f"{new_id}")
    reported = reported_label(cfg)
    if reported and _meta(existing).get("label") == reported and _meta(new).get("label") != reported:
        return "reported", (f"{existing_id} is {reported}: no finding may build on it, so the detail cannot "
                            f"move into it")
    return None


class Checker:
    """Runs §6 checks. Answers are kept for the checker's life, so put's under-lock pass reuses its
    pre-lock answers even where the pair cache would not (it never stores a mismatched model's answer).
    Use as a context manager, or call close().

    The similar ranking's mechanism is chosen once, on the first selection, and holds for every pair
    of every check this checker runs: an ollama embedding when it is there, otherwise BM25 (§6.1
    Choosing). So a put embeds before it takes the lock and, under the lock, only what the tree gained
    meanwhile — the cache decides that, not a second decision."""

    def __init__(self, cfg: Config, client_factory=None):
        self.cfg = cfg
        self.settings: DeciderSettings = decider_settings(cfg)
        self.policy = parse_policy(self.settings.thresholds)
        self.cache = PairCache(cfg.state_dir / CACHE_NAME)
        self.log = CallLog(cfg.state_dir / CHECK_LOG_NAME)
        self._factory = client_factory or DeciderClient
        self._client: DeciderClient | None = None
        self._answers: dict[tuple, object] = {}   # key -> RelationResult | RevisionResult | DeciderUnavailable
        self._corpus: Corpus | None = None        # BM25 statistics, for the last view selected against
        self._embedder: Embedder | None = None    # set once the embedding mechanism is chosen
        self._embedding: bool | None = None       # None until the choice is made
        self._bm25_reason: str | None = None      # why BM25, when the choice was a fallback

    def __enter__(self) -> Checker:
        return self

    def _side(self, finding: Finding) -> Side:
        """`finding` as the decider sees it, with its fingerprint under this KB's scope separator (SPEC §5.1)."""
        return Side.of(finding, self.cfg.scope_separator)

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def client(self) -> DeciderClient:
        if self._client is None:
            self._client = self._factory(self.cfg)
        return self._client

    # --- asking ---------------------------------------------------------------------------------

    def _ask(self, relation_pairs: list[tuple[Side, Side]], revisions: list[Side], *, progress=None) -> None:
        """Ask every question this checker has no answer to yet, once per state: sides that the decider sees
        alike share an answer (§6.5). A failed question keeps its DeciderUnavailable, so put does not retry
        it under the lock; `check --pending` retries it.

        `progress(phase, done, total)`, when given, is called before a phase and after each batch of
        BATCH_SIZE answers; `audit` uses it for its progress line."""
        pairs: dict[tuple, tuple[Side, Side]] = {}
        for e, n in relation_pairs:
            key = _relation_key(e.state_hash, n.state_hash)
            if key not in self._answers:
                pairs.setdefault(key, (e, n))
        sides: dict[tuple, Side] = {}
        for n in revisions:
            key = _revision_key(n.state_hash)
            if key not in self._answers:
                sides.setdefault(key, n)
        if not pairs and not sides:
            return
        client = self.client()
        if pairs:
            items = list(pairs.items())
            if progress:
                progress("relation", 0, len(items))
            for start in range(0, len(items), BATCH_SIZE):
                batch = items[start:start + BATCH_SIZE]
                for key, got in zip((key for key, _ in batch),
                                    client.ask_relations([pair for _, pair in batch],
                                                         workers=self.settings.workers)):
                    self._answers[key] = got
                if progress:
                    progress("relation", min(start + BATCH_SIZE, len(items)), len(items))
        if sides:
            items = list(sides.items())
            if progress:
                progress("revision", 0, len(items))
            for start in range(0, len(items), BATCH_SIZE):
                batch = items[start:start + BATCH_SIZE]
                for key, got in zip((key for key, _ in batch),
                                    client.ask_revisions([side for _, side in batch],
                                                         workers=self.settings.workers)):
                    self._answers[key] = got
                if progress:
                    progress("revision", min(start + BATCH_SIZE, len(items)), len(items))

    def _questions(self, finding: Finding, selection: Selection) -> tuple[list[tuple[Side, Side]], list[Side]]:
        new = self._side(finding)
        pairs = ([(self._side(c.finding), new) for c in selection.candidates] if self.policy.asks_relation
                 else [])
        return pairs, [new] if self.policy.asks_revision else []

    def similarity_label(self) -> str:
        """The `similarity` field of `checks.jsonl` for this checker's checks (§6.1)."""
        self._choose()
        if self._embedding:
            return f"embed {self.settings.embedding_model}"
        return f"bm25 ({self._bm25_reason})" if self._bm25_reason else "bm25"

    def _choose(self) -> None:
        """Choose the mechanism once (§6.1 Choosing): the embedding when `embedding_model` names a
        model ollama has, otherwise BM25. A failure prints one line naming the reason; `""` is a
        configuration, not a failure, so it is quiet. Neither is an error, and neither leaves a write
        unchecked."""
        if self._embedding is not None:
            return
        self._embedding = False
        name = self.settings.embedding_model
        if not name:
            return
        try:
            model = probe(self.settings.ollama_url, name)
        except EmbedUnavailable as exc:
            self._fall_back(exc)
            return
        self._embedder, self._embedding = Embedder(self.cfg, self.settings, model), True

    def _fall_back(self, exc: EmbedUnavailable) -> None:
        """A probe or embed request that failed sends the whole check back to BM25."""
        self._embedder, self._embedding, self._bm25_reason = None, False, str(exc)
        print(f"similarity: BM25 ({exc})", file=sys.stderr)

    def _similarity(self, view: KBView, finding: Finding) -> Similarity:
        """The similar ranking of `finding` against `view`, scored by this checker's one mechanism."""
        self._choose()
        if self._embedding:
            try:
                scores = self._embedder.scores(view, finding)
            except EmbedUnavailable as exc:
                self._fall_back(exc)
            else:
                # no topic bonus and no zero-score exclusion: every finding is eligible (§6.1)
                return Similarity(f"embed {self.settings.embedding_model}", scores, 0.0, embedding=True)
        if self._corpus is None or self._corpus.view is not view:
            self._corpus = Corpus(view)
        return Similarity(self.similarity_label(), self._corpus.scores(_document(finding)),
                          self.settings.topic_bonus, embedding=False)

    def select(self, view: KBView, finding: Finding) -> Selection:
        """§6.1 candidates: the dependencies, then the other findings by score with bonuses."""
        return select_candidates(view, finding, self.settings.max_candidates, self.settings.topic_bonus,
                                 self._similarity(view, finding), link_bonus=self.settings.link_bonus)

    def prefetch(self, view: KBView, finding: Finding) -> None:
        """Ask the questions a check of `finding` against `view` needs, without deciding (put asks
        before it takes the lock)."""
        if self.policy.enabled:
            self._ask(*self._questions(finding, self.select(view, finding)))

    # --- deciding -------------------------------------------------------------------------------

    def _mismatch(self, served: set[str], asked: set[str]) -> tuple[set[str], str | None]:
        """§6.4 Model or prompt mismatch, for a check that used answers to the questions `asked`
        ("relation", "revision") from the models `served`: the questions whose verdicts are demoted to
        review, and the warning naming what differs. A served model other than the thresholds' demotes
        every decider verdict of the check; a question whose wording has another id than the one recorded for
        it demotes only that question's (§6.2). A combined prompt_id, recorded before M6.10, vouches for
        both questions while it is the current prompt's id, and for neither once it is not."""
        policy, settings = self.policy, self.settings
        if not asked:
            return set(), None
        problems, demoted = [], set()
        if policy.prompt_id is not None:
            if policy.prompt_id != settings.prompt_id:
                problems.append(f"prompt {settings.prompt_id} (thresholds: {policy.prompt_id})")
                demoted |= asked
        else:
            for question, current, recorded in (
                    (decider_prompts.RELATION_KEY, settings.relation_prompt_id, policy.relation_prompt_id),
                    (decider_prompts.REVISION_KEY, settings.revision_prompt_id, policy.revision_prompt_id)):
                if question in asked and current != recorded:
                    problems.append(f"{question} prompt {current} (thresholds: {recorded})")
                    demoted.add(question)
        other = sorted(s for s in served if s != policy.served_model)
        if other:
            problems.append(f"served model {', '.join(other)} (thresholds: {policy.served_model})")
            demoted |= asked
        if not problems:
            return set(), None
        if demoted == asked:
            effect = "No decider verdict of this check rejects: every one that fires is a review item"
        elif decider_prompts.RELATION_KEY in demoted:
            effect = (f"No verdict of the relation question ({', '.join(RELATION_VERDICTS)}) rejects: every one "
                      f"that fires is a review item. The revision question's thresholds still apply")
        else:
            effect = ("No revision verdict rejects: one that fires is a review item. The relation question's "
                      "thresholds still apply")
        return demoted, (f"the [decider.thresholds] in {CONFIG_NAME} were calibrated on {policy.served_model}, but "
                         f"this check used {' and '.join(problems)}. {effect}. Re-calibrate (SPEC §10) and "
                         f"update [decider.thresholds]")

    def _relation_verdicts(self, existing: Side, new: Side, answer) -> list[Verdict]:
        winner, confidence = answer.winner, answer.confidence
        p = answer.probabilities.get(winner, 0.0)
        threshold = self.policy.verdicts.get(winner) if winner in RELATION_VERDICTS else None
        if threshold and p >= threshold.p and confidence >= threshold.confidence:
            return [Verdict(winner, threshold.mode, new.finding_id, new.fingerprint, existing.finding_id,
                            existing.fingerprint, _message(winner, existing.finding_id, p=p),
                            winner=winner, p=p, confidence=confidence,
                            new_state=new.state_hash, existing_state=existing.state_hash)]
        return []

    def _low_confidence(self, existing: Side, new: Side, answer) -> list[Verdict]:
        low = self.policy.low_confidence_review
        if low is None or answer.confidence >= low:
            return []
        p = answer.probabilities.get(answer.winner, 0.0)
        return [Verdict(LOW_CONFIDENCE, "review", new.finding_id, new.fingerprint, existing.finding_id,
                        existing.fingerprint,
                        _message(LOW_CONFIDENCE, existing.finding_id, winner=answer.winner,
                                 confidence=answer.confidence),
                        winner=answer.winner, p=p, confidence=answer.confidence,
                        new_state=new.state_hash, existing_state=existing.state_hash)]

    @staticmethod
    def _resolved(verdict: Verdict, resolved: dict) -> bool:
        """§6.4 Resolutions: a verdict on a pair is suppressed by a `distinct` resolution on the unordered
        pair of (ID, state hash) sides, a revision verdict by a `not_revision` one on its side. No
        resolution covers a quantity_conflict (§6.3). `resolved` is the committed log, by resolutions.key.
        Resolutions recorded before M6.10 in pairs.sqlite count once kblam upgrade has moved them there."""
        if verdict.verdict == QUANTITY_CONFLICT:
            return False
        new = (verdict.new_id, verdict.new_state)
        if verdict.existing_id is None:
            return resolutions.key(resolutions.NOT_REVISION, [new]) in resolved
        existing = (verdict.existing_id, verdict.existing_state)
        return resolutions.key(resolutions.DISTINCT, [new, existing]) in resolved

    def _not_raised(self, verdict: Verdict, findings: dict[str, Finding],
                    new_finding: Finding) -> NotRaised | None:
        """§6.4 (M6.12): a restates_and_extends verdict on a pair is not raised when the findings are
        linked through depends_on (either way), or when the existing finding is reported and the new one
        is not: no finding may build on a reported one, so its detail cannot move there. Asked after the
        low-confidence fallback, so an answer never becomes a low_confidence item through this rule."""
        if verdict.verdict != RESTATES or verdict.existing_id is None:
            return None
        rule = not_raised_rule(self.cfg, findings[verdict.existing_id], new_finding)
        return None if rule is None else NotRaised(verdict, *rule)

    def _decide(self, result: CheckResult, new: Side, new_finding: Finding,
                pairs: list[tuple[Finding, list[QuantityConflict]]],
                ask_revision: bool, resolved: dict, ledger: list[resolutions.Resolution]) -> None:
        """Fill result.verdicts / suppressed / not_raised / unavailable / mismatch from the answers held.
        `resolved` is the committed resolutions, by resolutions.key; `ledger` is the same file in file
        order, for the earlier-distinct lookup (§6.4, M6.12)."""
        served: set[str] = set()
        asked: set[str] = set()    # the questions whose answers this check used
        decider_fired: list[Verdict] = []
        fired: list[Verdict] = []
        for existing_finding, conflicts in pairs:
            existing = self._side(existing_finding)
            on_pair = [Verdict(QUANTITY_CONFLICT, "reject", new.finding_id, new.fingerprint, existing.finding_id,
                               existing.fingerprint, _message(QUANTITY_CONFLICT, existing.finding_id, quantity=q),
                               new_state=new.state_hash, existing_state=existing.state_hash)
                       for q in conflicts]
            answer = self._answers.get(_relation_key(existing.state_hash, new.state_hash))
            if isinstance(answer, DeciderUnavailable):
                result.unavailable.append(f"relation {new.finding_id} vs {existing.finding_id}: {answer}")
            elif answer is not None:
                served.add(answer.call.served_model)
                asked.add(decider_prompts.RELATION_KEY)
                relation = self._relation_verdicts(existing, new, answer)
                if not relation and not on_pair:
                    relation = self._low_confidence(existing, new, answer)
                decider_fired += relation
            fired += on_pair
        if ask_revision:
            answer = self._answers.get(_revision_key(new.state_hash))
            if isinstance(answer, DeciderUnavailable):
                result.unavailable.append(f"revision {new.finding_id}: {answer}")
            elif answer is not None:
                served.add(answer.call.served_model)
                asked.add(decider_prompts.REVISION_KEY)
                threshold = self.policy.verdicts[REVISION]
                if answer.noul >= threshold.noul:
                    decider_fired.append(Verdict(REVISION, threshold.mode, new.finding_id, new.fingerprint,
                                                 None, None, _message(REVISION, None), noul=answer.noul,
                                                 new_state=new.state_hash))

        demoted, result.mismatch = self._mismatch(served, asked)
        decider_fired = [replace(v, mode="review") if _question(v.verdict) in demoted else v for v in decider_fired]
        findings = {existing_finding.file_id: existing_finding for existing_finding, _c in pairs}
        for verdict in fired + decider_fired:
            rule = self._not_raised(verdict, findings, new_finding)
            if rule is not None:  # a resolved and filtered verdict is printed once, as not raised
                result.not_raised.append(rule)
            elif self._resolved(verdict, resolved):
                result.suppressed.append(verdict)
            elif (verdict.mode == "reject" and verdict.verdict in (SAME_FACT, CONFLICT)
                  and verdict.existing_id is not None
                  and resolutions.earlier_distinct(ledger, verdict.new_id, verdict.existing_id) is not None):
                # §6.4 (M6.12): a reject on a pair an adjudicator already judged distinct at other state
                # hashes no longer strands the edit. The put goes in and leaves an open review item, which
                # fails validate until it is settled; a pair never resolved keeps today's reject.
                result.verdicts.append(replace(verdict, mode="review"))
            else:
                result.verdicts.append(verdict)

    def check(self, view: KBView, finding: Finding, command: str) -> CheckResult:
        """Candidates, quantity comparison, decider questions and the §6.4 decision for `finding` against
        the other findings in `view`. Reject verdicts are returned as such; callers that cannot
        refuse a write (check, audit) record them as review items."""
        ledger = resolutions.load(self.cfg)  # a damaged log stops the check before the decider
        resolved = resolutions.by_key(ledger)
        selection = self.select(view, finding)
        new = self._side(finding)
        result = CheckResult(finding.file_id, new.fingerprint, command,
                             similarity=self.similarity_label(),
                             candidates=[c.finding_id for c in selection.candidates],
                             over_budget=[c.finding_id for c in selection.over_budget],
                             different_scope=[c.finding_id for c in selection.different_scope],
                             decider_enabled=self.policy.enabled)
        if self.policy.enabled:
            self._ask(*self._questions(finding, selection))
        tolerance = self.settings.quantity_rel_tolerance
        pairs = [(c.finding, quantity_conflicts(c.finding, finding, tolerance)) for c in selection.candidates]
        asked = {c.finding_id for c in selection.candidates}
        scope = _scope(finding)
        for other in view.findings:  # §6.3 is code: every finding whose scope overlaps, candidate or not
            if (not other.ok or not other.file_id or other.file_id == finding.file_id or other.file_id in asked
                    or not scopes_overlap(scope, _scope(other), view.cfg.scope_separator,
                                          view.cfg.scope_wildcard)):
                continue
            conflicts = quantity_conflicts(other, finding, tolerance)
            if conflicts:
                result.candidates.append(other.file_id)
                pairs.append((other, conflicts))
        self._decide(result, new, finding, pairs, self.policy.asks_revision, resolved, ledger)
        self._log(result, selection)
        return result

    def audit(self, view: KBView, *, progress=None) -> list[CheckResult]:
        """`kblam audit`: ask every candidate pair and revision question that has no cache entry for the
        current state hashes, model and question's prompt id (§6.5), and decide on those. A pair counts
        as asked when either direction is cached; a new pair is asked with the higher ID as `new`."""
        ledger = resolutions.load(self.cfg)  # a damaged log stops the audit before the decider
        resolved = resolutions.by_key(ledger)
        findings = [f for f in view.findings if f.ok and f.file_id]
        expected = self.settings.expected_served_model

        def cached(kind: str, existing_state: str, new_state: str) -> bool:
            return self.cache.contains(cache_key(self.settings, kind, existing_state, new_state), expected)

        by_new: dict[str, list[Finding]] = {}
        seen: set[frozenset[str]] = set()
        revisions: list[Finding] = []
        if self.policy.asks_relation:
            for finding in findings:
                for c in self.select(view, finding).candidates:
                    pair = frozenset({finding.file_id, c.finding_id})
                    if pair in seen:
                        continue
                    seen.add(pair)
                    state_new, state_c = self._side(finding).state_hash, self._side(c.finding).state_hash
                    if cached("relation", state_c, state_new) or cached("relation", state_new, state_c):
                        continue
                    existing, new = sorted([finding, c.finding], key=lambda f: id_number(f.file_id))
                    by_new.setdefault(new.file_id, []).append(existing)
        if self.policy.asks_revision:
            revisions = [f for f in findings if not cached("revision", "", self._side(f).state_hash)]

        by_id = {f.file_id: f for f in findings}
        targets = sorted(set(by_new) | {f.file_id for f in revisions}, key=id_number)
        relation_pairs = [(self._side(e), self._side(by_id[n])) for n in targets for e in by_new.get(n, [])]
        self._ask(relation_pairs, [self._side(f) for f in revisions], progress=progress)

        results = []
        revision_ids = {f.file_id for f in revisions}
        for finding_id in targets:
            finding = by_id[finding_id]
            new = self._side(finding)
            result = CheckResult(finding_id, new.fingerprint, "audit",
                                 similarity=self.similarity_label(),
                                 candidates=[e.file_id for e in by_new.get(finding_id, [])])
            self._decide(result, new, finding, [(e, []) for e in by_new.get(finding_id, [])],
                         finding_id in revision_ids, resolved, ledger)
            self._log(result, None)
            results.append(result)
        return results

    def _log(self, result: CheckResult, selection: Selection | None) -> None:
        record = {
            "kind": "check", "command": result.command, "finding_id": result.finding_id,
            "fingerprint": result.fingerprint, "similarity": result.similarity,
            "decider_enabled": result.decider_enabled,
            "different_scope": result.different_scope, "over_budget": result.over_budget,
            "verdicts": [{"verdict": v.verdict, "mode": v.mode, "existing_id": v.existing_id,
                          "existing_fp": v.existing_fp, "p": v.p, "confidence": v.confidence, "noul": v.noul}
                         for v in result.verdicts],
            "suppressed": [{"verdict": v.verdict, "existing_id": v.existing_id} for v in result.suppressed],
            "not_raised": [{"verdict": r.verdict.verdict, "existing_id": r.verdict.existing_id, "reason": r.reason}
                           for r in result.not_raised],
            "unavailable": len(result.unavailable), "mismatch": result.mismatch is not None,
        }
        if selection is not None:
            record["candidates"] = [{"id": c.finding_id, "fp": c.fingerprint, "reasons": c.reasons()}
                                    for c in selection.candidates]
        else:
            record["candidates"] = [{"id": i} for i in result.candidates]
        self.log.write(record)
