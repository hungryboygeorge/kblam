"""M6.10 committed resolutions (SPEC §6.4 "Resolutions", §3, §6.3): `kblam resolve` appends to
kblam.resolutions.jsonl on the sides' state hashes, later checks (on any clone) suppress what a
resolution covers and what a pre-M6.10 row of pairs.sqlite covers, a resolution survives an edit the decider
does not see and lapses with the claim or the scope, a quantity_conflict is never suppressed or
resolved, a damaged file fails loudly, and a `revision` item's messages. The scripted decider comes from
test_check.py; nothing here touches the network."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone

import pytest

from kblam import cli, decider_prompts, resolutions
from kblam.config import RESOLUTIONS_NAME, load_config
from kblam.finding import fingerprint, fingerprint_v1, parse_finding
from kblam.decider import PairCache, Side
from kblam.review import (REVIEW_NAME, ReviewItem, current_fingerprints, item_id_of, load_items, save_items)
from kblam.store import edit_finding
from kblam.view import load_view

from test_check import (E1, E2, N, N2, do_put, jkb, kinds, open_ids, quantity, run,  # noqa: F401 (jkb is a fixture)
                        stage)

REASON = "the MX-100 figure is the other warm-up phase"
N_EDITED = "The motor holds a steady output after ninety seconds of warm-up."
E1_EDITED = "The motor draws 1.8 A while the lamp is warming."


def state(claim: str, scope: list[str] | None = None) -> str:
    """The state hash of a side as the fixtures write it (scope [MX-200] unless given)."""
    return decider_prompts.state_hash(decider_prompts.side_state(claim, scope or ["MX-200"]))


def lines(kb) -> list[dict]:
    return [json.loads(line) for line in (kb.root / RESOLUTIONS_NAME).read_text(encoding="utf-8").splitlines()]


def utc_days() -> set[str]:
    return {datetime.now(timezone.utc).strftime("%Y-%m-%d")}


def distinct_rows(kb) -> int:
    with closing(sqlite3.connect(kb.root / ".kblam" / "pairs.sqlite")) as conn:
        return conn.execute("SELECT COUNT(*) FROM distinct_pairs").fetchone()[0]


def legacy_resolution(kb, a: tuple[str, str], b: tuple[str, str] | None, reason: str) -> None:
    """A resolution as kblam recorded it before M6.10: a row of pairs.sqlite on the unordered (ID, v1
    fingerprint) sides, a revision item's second side empty."""
    path = kb.root / ".kblam" / "pairs.sqlite"
    PairCache(path)  # the tables
    first, second = sorted([a, b or ("", "")])
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO distinct_pairs VALUES (?, ?, ?, ?, ?, ?)",
                     (*first, *second, reason, "2026-09-20T10:00:00Z"))


def fingerprint_of(kb, finding_id: str) -> str:
    return Side.of(next(f for f in load_view(kb.cfg).findings if f.file_id == finding_id), "/").fingerprint


def restated(kb) -> str:
    """F-0001 in the tree and F-0002 put over it as a restatement: returns the open review item's ID."""
    kb.add("F-0001", "motor", E1)
    kb.fake.relations[(E1, N)] = ("restates_and_extends", 0.60, 0.70)
    assert run(kb, "put", str(stage(kb, "F-0002", "drift", N))) == 0
    item_id, = open_ids(kb)
    return item_id


def rewrite(kb, finding_id: str, old: str, new: str):
    """`kblam edit` a finding, replace `old` by `new` in the staged copy, and put it."""
    staged = edit_finding(kb.cfg, finding_id)
    text = staged.read_text(encoding="utf-8")
    assert old in text
    staged.write_text(text.replace(old, new), encoding="utf-8", newline="\n")
    return do_put(kb, staged)


# --- what resolve records ------------------------------------------------------------------------


def test_resolving_a_pair_appends_a_distinct_resolution_on_both_state_hashes(jkb, capsys):
    item_id = restated(jkb)
    item, = load_items(jkb.cfg)
    assert (item.new_state, item.existing_state) == (state(N), state(E1))  # the item carries them
    days = utc_days()
    capsys.readouterr()

    assert run(jkb, "resolve", item_id, "--distinct", f"  {REASON}\n") == 0
    out = capsys.readouterr().out
    assert f"kblam resolve: closed {item_id} (restates_and_extends F-0002 vs F-0001): distinct: {REASON}" in out
    assert "recorded the resolution in kblam.resolutions.jsonl; commit it" in out
    text = (jkb.root / RESOLUTIONS_NAME).read_text(encoding="utf-8")
    record = json.loads(text)
    assert text == json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"  # one line, keys sorted
    assert record["sides"] == [["F-0001", state(E1)], ["F-0002", state(N)]]  # sorted
    assert (record["kind"], record["reason"]) == ("distinct", REASON)
    assert record["date"] in days | utc_days()
    assert distinct_rows(jkb) == 0  # pairs.sqlite no longer holds resolutions
    assert run(jkb, "validate") == 0


def test_resolving_a_revision_item_records_not_revision_on_its_one_side(jkb, capsys):
    jkb.fake.nouls[N] = 0.9
    staged = stage(jkb, "F-0001", "drift", N)
    assert run(jkb, "put", str(staged)) == 4
    item, = load_items(jkb.cfg)
    assert (item.kind, item.verdict, item.new_state, item.existing_state) == ("rejected", "revision", state(N), None)

    assert run(jkb, "resolve", item.id, "--distinct", "it gives the warm-up time as measured") == 0
    record, = lines(jkb)
    assert (record["kind"], record["sides"]) == ("not_revision", [["F-0001", state(N)]])
    capsys.readouterr()
    assert run(jkb, "put", str(staged)) == 0  # the unchanged staged finding now goes in
    assert "not raised: revision F-0001" in capsys.readouterr().out


def test_resolve_appends_and_never_rewrites_an_earlier_line(jkb):
    earlier = resolutions.resolution(resolutions.DISTINCT, [("F-0009", "0" * 12), ("F-0008", "1" * 12)], "earlier")
    assert earlier.sides == (("F-0008", "1" * 12), ("F-0009", "0" * 12))
    old = earlier.line().rstrip("\n").encode("utf-8")  # as a merge might leave it: no final newline
    jkb.write(RESOLUTIONS_NAME, old)
    item_id = restated(jkb)
    assert run(jkb, "resolve", item_id, "--distinct", REASON) == 0
    data = (jkb.root / RESOLUTIONS_NAME).read_bytes()
    assert data.startswith(old + b"\n") and data.count(b"\n") == 2
    assert [r["reason"] for r in lines(jkb)] == ["earlier", REASON]


def test_a_crlf_checkout_and_a_line_separator_in_a_reason_still_parse(jkb):
    one = resolutions.resolution(resolutions.NOT_REVISION, [("F-0001", "a" * 12)], "first\u2028line")
    two = resolutions.resolution(resolutions.DISTINCT, [("F-0001", "a" * 12), ("F-0002", "b" * 12)], "second")
    jkb.write(RESOLUTIONS_NAME, (one.line() + two.line()).replace("\n", "\r\n"))
    assert resolutions.load(jkb.cfg) == [one, two]


# --- earlier_distinct: the pair's last resolution, in either order ---------------------------------


def pair_line(kind: str, a: str, b: str, reason: str, day: str = "2026-10-20") -> resolutions.Resolution:
    return resolutions.Resolution(tuple(sorted(((a, "a" * 12), (b, "b" * 12)))), kind, reason, day)


def test_earlier_distinct_matches_the_pair_in_either_order_and_takes_the_last_line():
    first = pair_line(resolutions.DISTINCT, "F-0001", "F-0002", "first", "2026-10-01")
    second = pair_line(resolutions.DISTINCT, "F-0002", "F-0001", "second", "2026-10-02")
    assert resolutions.earlier_distinct([first], "F-0001", "F-0002") is first
    assert resolutions.earlier_distinct([first], "F-0002", "F-0001") is first
    assert resolutions.earlier_distinct([first, second], "F-0002", "F-0001") is second


def test_earlier_distinct_ignores_other_pairs_a_not_revision_line_and_no_match():
    pair = pair_line(resolutions.DISTINCT, "F-0001", "F-0002", "the pair")
    other = pair_line(resolutions.DISTINCT, "F-0002", "F-0003", "another pair")
    revision = resolutions.Resolution((("F-0001", "a" * 12),), resolutions.NOT_REVISION, "not a revision",
                                      "2026-10-03")
    assert resolutions.earlier_distinct([], "F-0001", "F-0002") is None
    assert resolutions.earlier_distinct([other, revision], "F-0001", "F-0002") is None
    assert resolutions.earlier_distinct([pair, other, revision], "F-0001", "F-0002") is pair


# --- the reason a reaffirm line records -----------------------------------------------------------


def test_a_reaffirmed_reason_quotes_a_plain_earlier_line():
    earlier = pair_line(resolutions.DISTINCT, "F-0001", "F-0002",
                        "the warm-up figures are measured on different runs", "2026-09-25")
    assert resolutions.reaffirmed_reason(earlier) == (
        "reaffirmed: the warm-up figures are measured on different runs "
        "(first recorded on 2026-09-25 UTC)")


def test_a_reaffirmed_reason_never_nests_and_keeps_the_original_date():
    earlier = pair_line(resolutions.DISTINCT, "F-0001", "F-0002",
                        "reaffirmed: the pair states distinct facts (first recorded on 2026-09-25 UTC)",
                        "2026-10-20")  # the reaffirm's own date: not the first resolution's
    assert resolutions.reaffirmed_reason(earlier) == (
        "reaffirmed: the pair states distinct facts (first recorded on 2026-09-25 UTC)")


def test_a_reaffirmed_reason_keeps_quotes_and_parentheses_in_the_earlier_reason():
    reason = 'the "warm-up" figures (90 s here, 60 s there) are measured on different runs'
    earlier = pair_line(resolutions.DISTINCT, "F-0001", "F-0002", reason, "2026-09-25")
    assert resolutions.reaffirmed_reason(earlier) == (
        f'reaffirmed: {reason} (first recorded on 2026-09-25 UTC)')


# --- what a resolution suppresses ------------------------------------------------------------------


def test_a_resolution_suppresses_the_pair_in_either_direction(jkb, capsys):
    item_id = restated(jkb)
    assert run(jkb, "resolve", item_id, "--distinct", REASON) == 0
    capsys.readouterr()
    assert run(jkb, "check", "F-0002") == 0
    assert "resolved as distinct, not raised: restates_and_extends F-0002 vs F-0001" in capsys.readouterr().out
    jkb.fake.relations[(N, E1)] = ("same_fact", 0.93, 0.91)  # asked the other way round: the same pair
    assert run(jkb, "check", "F-0001") == 0
    assert "not raised: same_fact F-0001 vs F-0002" in capsys.readouterr().out
    assert open_ids(jkb) == []


@pytest.mark.parametrize("old, new", [
    ("evidence: [evidence/2026-09-22-ratio/]", "evidence: [evidence/2026-09-22-ratio/log.txt]"),
    ("verified: 2026-09-22\n", "verified: 2026-09-22\n" + quantity("warm-up", 90, "s")),
    ("label: observed", "label: inferred"),
    ("title: Title of F-0002", "title: Motor drift after warm-up"),
])
def test_a_resolution_survives_an_edit_decider_does_not_see(jkb, old, new):
    item_id = restated(jkb)
    fingerprint = fingerprint_of(jkb, "F-0002")
    assert run(jkb, "resolve", item_id, "--distinct", REASON) == 0
    result = rewrite(jkb, "F-0002", old, new)
    assert result.ok and result.review == [] and open_ids(jkb) == []
    assert [v.verdict for v in result.check.suppressed] == ["restates_and_extends"]
    if "title" not in old and "label" not in old:  # fingerprint v1 covers neither
        assert result.check.fingerprint != fingerprint  # so it is the state hash that kept the resolution


@pytest.mark.parametrize("old, new", [
    ("warm-up has passed.", "warm-up has passed at 4000 rpm."),
    ("scope: [MX-200]", "scope: [MX-200, MX-100]"),
])
def test_a_resolution_lapses_when_the_claim_or_the_scope_changes(jkb, old, new):
    item_id = restated(jkb)
    assert run(jkb, "resolve", item_id, "--distinct", REASON) == 0
    jkb.fake.relations[(E1, N.replace(old, new))] = ("restates_and_extends", 0.60, 0.70)
    result = rewrite(jkb, "F-0002", old, new)
    assert result.ok and result.check.suppressed == []
    assert [(i.verdict, i.new_id, i.existing_id) for i in result.review] == [
        ("restates_and_extends", "F-0002", "F-0001")]


def test_a_not_revision_resolution_survives_an_evidence_edit_and_lapses_with_the_claim(jkb):
    jkb.fake.nouls[N] = 0.9
    staged = stage(jkb, "F-0001", "drift", N)
    assert do_put(jkb, staged).rejected
    item, = load_items(jkb.cfg)
    assert run(jkb, "resolve", item.id, "--distinct", "it gives the warm-up time as measured") == 0
    assert do_put(jkb, staged).ok
    assert rewrite(jkb, "F-0001", "evidence: [evidence/2026-09-22-ratio/]",
                   "evidence: [evidence/2026-09-22-ratio/log.txt]").ok
    corrected = N.replace("has passed.", "has passed, not the 60 seconds stated before.")
    jkb.fake.nouls[corrected] = 0.95
    result = rewrite(jkb, "F-0001", "warm-up has passed.", "warm-up has passed, not the 60 seconds stated before.")
    assert kinds(result) == [("revision", "reject")]


def test_resolutions_held_in_pairs_sqlite_before_m610_move_with_kblam_upgrade(jkb, capsys):
    """Resolutions recorded before M6.10 are rows of pairs.sqlite on (ID, v1 fingerprint) sides. A command
    that reads resolutions refuses while any is there, kblam upgrade moves them into the committed file, and
    they then suppress what they covered (SPEC §6.4, §7 upgrade)."""
    jkb.add("F-0001", "motor", E1)
    jkb.add("F-0002", "drift", N)
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)
    jkb.fake.nouls[N] = 0.9
    view = load_view(jkb.cfg)
    fp1, fp2 = (fingerprint_v1(next(f for f in view.findings if f.file_id == i)) for i in ("F-0001", "F-0002"))
    legacy_resolution(jkb, ("F-0001", fp1), ("F-0002", fp2), "legacy: distinct warm-up phases")
    legacy_resolution(jkb, ("F-0002", fp2), None, "legacy: a direct statement")  # a revision item's row
    assert run(jkb, "check", "F-0002") == 1
    assert "2 resolution(s) in .kblam/pairs.sqlite" in capsys.readouterr().err
    assert run(jkb, "upgrade") == 0
    assert "moved 2 resolution(s) from .kblam/pairs.sqlite into kblam.resolutions.jsonl" in capsys.readouterr().out
    lines = [json.loads(line) for line in (jkb.root / RESOLUTIONS_NAME).read_text(encoding="utf-8").splitlines()]
    assert sorted((r["kind"], r["reason"]) for r in lines) == [("distinct", "legacy: distinct warm-up phases"),
                                                              ("not_revision", "legacy: a direct statement")]
    assert run(jkb, "check", "F-0002") == 0
    out = capsys.readouterr().out
    assert "not raised: same_fact F-0002 vs F-0001" in out and "not raised: revision F-0002" in out
    assert open_ids(jkb) == []


def test_a_committed_resolution_reaches_another_clone(jkb, tmp_path, capsys):
    item_id = restated(jkb)
    assert run(jkb, "resolve", item_id, "--distinct", REASON) == 0
    clone = tmp_path / "clone"
    shutil.copytree(jkb.root, clone, ignore=shutil.ignore_patterns(".kblam"))  # another machine: no .kblam/
    capsys.readouterr()
    assert cli.main(["--root", str(clone), "check", "F-0002"]) == 0
    assert "resolved as distinct, not raised: restates_and_extends F-0002 vs F-0001" in capsys.readouterr().out
    assert load_items(load_config(root=clone)) == []


# --- quantity conflicts: never suppressed, never resolved (§6.3) ---------------------------------------


def test_no_resolution_suppresses_a_quantity_conflict(jkb):
    jkb.add("F-0001", "motor", E1, extra=quantity("warm-up", 90, "s"))
    staged = stage(jkb, "F-0002", "drift", N, extra=quantity("warm-up", 60, "s"))
    new = Side.of(parse_finding("findings/calibration/F-0002-drift.md", staged.read_bytes()), "/")
    resolutions.append(jkb.cfg, resolutions.resolution(
        resolutions.DISTINCT, [("F-0001", state(E1)), ("F-0002", new.state_hash)], REASON))
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)  # a verdict on the pair that the resolution covers
    result = do_put(jkb, staged)
    assert kinds(result) == [("quantity_conflict", "reject")]
    assert [v.verdict for v in result.check.suppressed] == ["same_fact"]


def conflicting(kb, relation=("unrelated", 0.9, 0.9)) -> dict[str, str]:
    """F-0001 and F-0002 in the tree giving `warm-up` different values; `kblam check F-0002` raises a
    quantity_conflict review item. Returns the open items' IDs by verdict."""
    kb.add("F-0001", "motor", E1, extra=quantity("warm-up", 90, "s"))
    kb.add("F-0002", "drift", N, extra=quantity("warm-up", 60, "s"))
    kb.fake.relations[(E1, N)] = relation
    assert run(kb, "check", "F-0002") == 1
    return {i.verdict: i.id for i in load_items(kb.cfg) if i.open}


def test_resolve_refuses_a_quantity_conflict(jkb, capsys):
    item_id = conflicting(jkb)["quantity_conflict"]
    capsys.readouterr()
    assert run(jkb, "resolve", item_id, "--distinct", "they measure different things") == 1
    err = capsys.readouterr().err
    assert f"{item_id} is a quantity_conflict, which code found and no resolution covers:" in err
    assert "If the two findings measure different things, rename the quantity in one of them" in err
    assert "otherwise edit a finding so they give one value (kblam edit F-0001 or kblam edit F-0002)" in err
    assert open_ids(jkb) == [item_id] and not (jkb.root / RESOLUTIONS_NAME).exists()


def test_resolving_a_pair_leaves_its_quantity_conflict_open(jkb, capsys):
    items = conflicting(jkb, relation=("same_fact", 0.93, 0.91))
    assert sorted(items) == ["quantity_conflict", "same_fact"]
    assert run(jkb, "resolve", items["same_fact"], "--distinct", REASON) == 0
    assert open_ids(jkb) == [items["quantity_conflict"]] and run(jkb, "validate") == 1
    capsys.readouterr()
    assert run(jkb, "check", "F-0002") == 1
    out = capsys.readouterr().out
    assert "not raised: same_fact F-0002 vs F-0001" in out and "review " + items["quantity_conflict"] in out


# --- a damaged file fails loudly -------------------------------------------------------------------

GOOD = resolutions.resolution(resolutions.DISTINCT, [("F-0001", "a" * 12), ("F-0002", "b" * 12)], "ok").line()


def resolution_line(**changes) -> str:
    base = {"sides": [["F-0001", "a" * 12], ["F-0002", "b" * 12]], "kind": "distinct", "reason": "why",
            "date": "2026-09-26"}
    base.update(changes)
    return json.dumps({k: v for k, v in base.items() if v is not None})


@pytest.mark.parametrize("line, problem", [
    ("{not json", "not JSON"),
    ("[]", "not a JSON object with exactly the keys date, kind, reason, sides"),
    (resolution_line(extra=1), "not a JSON object with exactly the keys"),
    (resolution_line(reason=None), "not a JSON object with exactly the keys"),
    (resolution_line(kind="same"), "kind must be distinct or not_revision, got 'same'"),
    (resolution_line(sides=[["F-0001", "a" * 12]]),
     "sides must be 2 [finding ID, state hash] pair(s) for kind distinct"),
    (resolution_line(kind="not_revision"),
     "sides must be 1 [finding ID, state hash] pair(s) for kind not_revision"),
    (resolution_line(sides=[["F-0001", "a" * 8], ["F-0002", "b" * 12]]), "sides must be 2"),  # a fingerprint
    (resolution_line(sides=[["F-1", "a" * 12], ["F-0002", "b" * 12]]), "sides must be 2"),
    (resolution_line(sides="F-0001"), "sides must be 2"),
    (resolution_line(reason=" "), "reason must be a non-empty string"),
    (resolution_line(date="2026-9-26"), "date must be YYYY-MM-DD, got '2026-9-26'"),
    (resolution_line(date="2026-02-30"), "date '2026-02-30' is not a calendar date"),
])
def test_a_line_that_is_not_a_resolution_is_an_error_naming_the_file_and_line(jkb, line, problem):
    jkb.write(RESOLUTIONS_NAME, GOOD + "\n" + line + "\n")  # a blank line is not an error
    with pytest.raises(resolutions.ResolutionError) as caught:
        resolutions.load(jkb.cfg)
    message = str(caught.value)
    assert message.startswith(f"{RESOLUTIONS_NAME}:3: ") and problem in message
    assert f"tell the user to repair {RESOLUTIONS_NAME}:3" in message
    assert "restore the file from git" not in message.lower()


def test_a_file_that_is_not_utf8_is_an_error_naming_the_line(jkb):
    jkb.write(RESOLUTIONS_NAME, GOOD.encode("utf-8") + b'{"reason": "\xff"}\n')
    with pytest.raises(resolutions.ResolutionError, match=f"^{RESOLUTIONS_NAME}:2: not UTF-8 text"):
        resolutions.load(jkb.cfg)


def test_a_damaged_file_stops_every_command_that_reads_it(jkb, capsys):
    item_id = restated(jkb)
    damaged = GOOD + "{not json\n"
    jkb.write(RESOLUTIONS_NAME, damaged)
    capsys.readouterr()
    for args in (["check", "F-0002"], ["audit"], ["put", str(stage(jkb, "F-0003", "tray", E2))],
                 ["resolve", item_id, "--distinct", REASON]):
        assert run(jkb, *args) == 2, args
        assert f"{RESOLUTIONS_NAME}:2: not JSON" in capsys.readouterr().err
    assert (jkb.root / RESOLUTIONS_NAME).read_text(encoding="utf-8") == damaged  # resolve appended nothing
    assert open_ids(jkb) == [item_id]


# --- the wording of a revision item (§6.4) ------------------------------------------------------------


def test_a_revision_items_messages_speak_of_a_direct_statement(jkb, capsys):
    jkb.fake.nouls[N] = 0.9
    assert run(jkb, "put", str(stage(jkb, "F-0001", "drift", N))) == 4
    out = capsys.readouterr().out
    item, = load_items(jkb.cfg)
    assert (f"rejected {item.id} revision F-0001 (noul 0.90): this reads as a correction; rewrite the original "
            f"finding instead. A negation opener (\"X does not carry Y\") or \"the KB states the opposite:\" "
            f"can trigger this; state the current fact directly, for example \"X carries Z\". The put was "
            f"refused: send {item.id} to the librarian, which resolves it only when "
            f"F-0001 states a fact directly rather than correcting an earlier claim "
            f"(kblam resolve {item.id} --distinct \"<reason>\")") in out
    assert "two findings" not in out

    assert run(jkb, "resolve", item.id, "--distinct", "  ") == 1
    assert ("--distinct needs a reason: say why F-0001 states a fact directly rather than correcting an earlier "
            "claim") in capsys.readouterr().err

    review = ReviewItem(**(asdict(item) | {"kind": "review"}))  # as kblam check records it for a finding in the tree
    assert ("Edit a finding, or if F-0001 states a fact directly rather than correcting an earlier claim: "
            f"kblam resolve {item.id} --distinct") in review.describe()


def test_a_pair_items_messages_keep_their_wording(jkb, capsys):
    jkb.add("F-0001", "motor", E1)
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)
    assert run(jkb, "put", str(stage(jkb, "F-0002", "drift", N))) == 4
    item, = load_items(jkb.cfg)
    assert "which resolves it only when the two findings state distinct facts" in capsys.readouterr().out
    assert run(jkb, "resolve", item.id, "--distinct", "") == 1
    assert "--distinct needs a reason: say why the two findings state different facts" in capsys.readouterr().err
    review = ReviewItem(**(asdict(item) | {"kind": "review"}))
    assert "Edit a finding, or if they are distinct: kblam resolve" in review.describe()


# --- items recorded before M6.10 carry no state hashes -----------------------------------------------


def strip_states(kb) -> None:
    items = load_items(kb.cfg)
    for item in items:
        item.new_state = item.existing_state = None
    save_items(kb.cfg, items)


def snapshot(kb) -> dict[str, bytes | None]:
    """The bytes of the review log and the resolution ledger: a refusal must write neither."""
    paths = (kb.cfg.state_dir / REVIEW_NAME, kb.root / RESOLUTIONS_NAME)
    return {str(path): path.read_bytes() if path.exists() else None for path in paths}


def seed_ledger(kb) -> dict[str, bytes | None]:
    """`snapshot` with a resolution on another pair appended first, so the ledger exists and a refusal that
    created one would show."""
    resolutions.append(kb.cfg, resolutions.Resolution(
        (("F-0098", "000000000001"), ("F-0099", "000000000002")), resolutions.DISTINCT,
        "an earlier resolution of another pair", "2026-09-25"))
    return snapshot(kb)


def test_an_older_review_item_is_resolved_with_the_state_hashes_in_the_tree(jkb):
    item_id = restated(jkb)
    strip_states(jkb)
    assert run(jkb, "resolve", item_id, "--distinct", REASON) == 0
    record, = lines(jkb)
    assert record["sides"] == [["F-0001", state(E1)], ["F-0002", state(N)]]


def test_an_older_rejected_item_takes_its_state_hashes_from_the_next_refused_put(jkb, capsys, monkeypatch):
    jkb.add("F-0001", "motor", E1)
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)
    staged = stage(jkb, "F-0002", "drift", N)
    assert run(jkb, "put", str(staged)) == 4
    item, = load_items(jkb.cfg)
    strip_states(jkb)
    capsys.readouterr()
    assert run(jkb, "resolve", item.id, "--distinct", REASON) == 1
    err = capsys.readouterr().err
    shown, = re.findall(r"kblam put (\S+) again", err)  # the command the message prints
    assert f"{item.id} was recorded by an older kblam" in err
    monkeypatch.chdir(jkb.root)
    assert run(jkb, "put", shown) == 4  # D49: the printed command, run as printed
    again, = load_items(jkb.cfg)
    assert (again.id, again.new_state, again.existing_state) == (item.id, state(N), state(E1))
    assert run(jkb, "resolve", item.id, "--distinct", REASON) == 0
    assert run(jkb, "put", shown) == 0


# --- resolve --reaffirm: re-record the pair's earlier resolution at the current versions (F4) ---------

N3 = "Motor output is steady after one and a half minutes of warm-up."


def re_raised(kb, relation=("restates_and_extends", 0.60, 0.70)) -> str:
    """The pair resolved distinct, then F-0002's claim rewritten so the decider raises it again: the new item's ID."""
    earlier_id = restated(kb)
    assert run(kb, "resolve", earlier_id, "--distinct", REASON) == 0
    kb.fake.relations[(E1, N2)] = relation
    assert rewrite(kb, "F-0002", N, N2).ok
    item_id, = open_ids(kb)
    return item_id


def age_the_first_line(kb, day: str) -> None:
    """Date the pair's first resolution in the past, as a resolution another clone recorded on that day."""
    rows = lines(kb)
    rows[0]["date"] = day
    kb.write(RESOLUTIONS_NAME, "".join(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n"
                                       for row in rows))


def test_reaffirm_records_the_earlier_reason_at_the_current_state_hashes(jkb, capsys):
    item_id = re_raised(jkb)
    first, = lines(jkb)
    capsys.readouterr()
    assert run(jkb, "validate") == 1
    assert item_id in capsys.readouterr().out  # validate names the item to reaffirm

    assert run(jkb, "resolve", item_id, "--reaffirm") == 0
    out = capsys.readouterr().out
    composed = f"reaffirmed: {REASON} (first recorded on {first['date']} UTC)"
    assert f"kblam resolve: closed {item_id} (restates_and_extends F-0002 vs F-0001): distinct: {composed}" in out
    assert ("kblam resolve: recorded the resolution in kblam.resolutions.jsonl; commit it, so every clone of "
            "the repository has it") in out
    assert "SPEC" not in out
    first, second = lines(jkb)
    assert set(second) == {"date", "kind", "reason", "sides"}  # no new key: an older kblam must read the line
    assert (second["kind"], second["reason"]) == ("distinct", composed)
    assert second["sides"] == [["F-0001", state(E1)], ["F-0002", state(N2)]]  # the current states
    assert second["date"] in utc_days()
    closed = {(i.id, i.status): i for i in load_items(jkb.cfg)}
    assert closed[(item_id, "closed")].close_reason == f"distinct: {composed}"
    assert open_ids(jkb) == []
    assert run(jkb, "validate") == 0
    capsys.readouterr()
    assert run(jkb, "check", "F-0002") == 0  # the pair is not raised again at those states
    assert "resolved as distinct, not raised: restates_and_extends F-0002 vs F-0001" in capsys.readouterr().out


def test_reaffirm_accepts_a_low_confidence_item(jkb):
    item_id = re_raised(jkb, ("restates_and_extends", 0.47, 0.33))  # below the relation threshold: low_confidence
    item = next(i for i in load_items(jkb.cfg) if i.id == item_id)
    assert (item.verdict, item.kind, item.open) == ("low_confidence", "review", True)
    assert run(jkb, "resolve", item_id, "--reaffirm") == 0
    first, second = lines(jkb)
    assert second["reason"] == f"reaffirmed: {REASON} (first recorded on {first['date']} UTC)"
    assert open_ids(jkb) == [] and run(jkb, "validate") == 0


def test_a_second_reaffirm_quotes_the_original_reason_and_date(jkb):
    item_id = re_raised(jkb)
    age_the_first_line(jkb, "2026-09-25")
    composed = f"reaffirmed: {REASON} (first recorded on 2026-09-25 UTC)"
    assert run(jkb, "resolve", item_id, "--reaffirm") == 0
    assert [r["reason"] for r in lines(jkb)] == [REASON, composed]

    jkb.fake.relations[(E1, N3)] = ("restates_and_extends", 0.60, 0.70)
    assert rewrite(jkb, "F-0002", N2, N3).ok
    again, = open_ids(jkb)
    assert run(jkb, "resolve", again, "--reaffirm") == 0
    assert [r["reason"] for r in lines(jkb)] == [REASON, composed, composed]  # no nesting, the date kept
    assert open_ids(jkb) == []


def test_a_reaffirm_quotes_the_later_distinct_reason_and_its_own_date(jkb):
    """Resolved with one reason, lapsed, resolved distinct with another, lapsed again: the reaffirm quotes
    the later reason and the day it was recorded, not the pair's first resolution."""
    item_id = re_raised(jkb)
    age_the_first_line(jkb, "2026-09-25")
    later = "the MX-100 figures measure different phases of the warm-up"
    assert run(jkb, "resolve", item_id, "--distinct", later) == 0
    later_date = lines(jkb)[1]["date"]
    assert later_date in utc_days()  # not the pair's first date

    jkb.fake.relations[(E1, N3)] = ("restates_and_extends", 0.60, 0.70)
    assert rewrite(jkb, "F-0002", N2, N3).ok
    again, = open_ids(jkb)
    assert run(jkb, "resolve", again, "--reaffirm") == 0
    assert lines(jkb)[-1]["reason"] == f"reaffirmed: {later} (first recorded on {later_date} UTC)"
    assert open_ids(jkb) == []


def test_reaffirm_refuses_a_revision_item(jkb, capsys):
    jkb.fake.nouls[N] = 0.9
    assert run(jkb, "put", str(stage(jkb, "F-0001", "drift", N))) == 4
    item, = load_items(jkb.cfg)
    before = seed_ledger(jkb)
    capsys.readouterr()
    assert run(jkb, "resolve", item.id, "--reaffirm") == 1
    assert capsys.readouterr().err == (
        f"kblam resolve: {item.id} is a revision item, which has one side, so there is no pair resolution to "
        f"reaffirm. If F-0001 states a fact directly rather than correcting an earlier claim, run kblam resolve "
        f"{item.id} --distinct REASON\n")
    assert snapshot(jkb) == before and open_ids(jkb) == [item.id]  # the refusal wrote nothing
    # D49: the step the message names works
    assert run(jkb, "resolve", item.id, "--distinct", "it gives the warm-up time as measured") == 0
    seeded, record = lines(jkb)  # the ledger's seeded line, then the resolution just recorded
    assert record["kind"] == "not_revision" and seeded["reason"] == "an earlier resolution of another pair"


def test_reaffirm_refuses_a_rejected_item_whose_finding_is_not_installed(jkb, capsys):
    jkb.add("F-0001", "motor", E1)
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)
    assert run(jkb, "put", str(stage(jkb, "F-0002", "drift", N))) == 4
    item, = load_items(jkb.cfg)
    assert (item.kind, item.new_state, item.existing_state) == ("rejected", state(N), state(E1))
    before = seed_ledger(jkb)
    capsys.readouterr()
    assert run(jkb, "resolve", item.id, "--reaffirm") == 1
    assert capsys.readouterr().err == (
        f"kblam resolve: {item.id} is a rejected item: the put was refused, so the refused version of F-0002 is "
        f"not installed and there is nothing to reaffirm. If the two findings state different facts, run kblam "
        f"resolve {item.id} --distinct REASON; an unchanged staged finding then puts through\n")
    assert snapshot(jkb) == before and open_ids(jkb) == [item.id]  # the refusal wrote nothing
    # D49: the step the message names works
    assert run(jkb, "resolve", item.id, "--distinct", REASON) == 0
    assert open_ids(jkb) == []


def test_reaffirm_refuses_a_rejected_item_recorded_without_state_hashes(jkb, capsys):
    jkb.add("F-0001", "motor", E1)
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)
    staged = stage(jkb, "F-0002", "drift", N)
    assert run(jkb, "put", str(staged)) == 4
    item, = load_items(jkb.cfg)
    strip_states(jkb)  # an item written before M6.10, whose staged copy is still in .kblam/staging
    before = seed_ledger(jkb)
    shown = staged.relative_to(jkb.root).as_posix()
    capsys.readouterr()
    assert run(jkb, "resolve", item.id, "--reaffirm") == 1
    assert capsys.readouterr().err == (
        f"kblam resolve: {item.id} is a rejected item recorded by an older kblam, without the state hashes a "
        f"resolution needs; the put was refused, so there is nothing to reaffirm. Run kblam put {shown} again: "
        f"a put that is still refused prints the item to resolve, and a put that goes in closes {item.id}\n")
    assert snapshot(jkb) == before and open_ids(jkb) == [item.id]  # the refusal wrote nothing


def test_an_older_rejected_items_refusal_survives_a_model_upgrade(jkb, capsys, monkeypatch):
    """B1: a model upgrade changes the pair cache's key, so the same state hashes can get a new answer and the
    re-put can record a new item at a new ID; the refusal must not name a resolve of the old item, and the
    steps it prints work (D49)."""
    jkb.add("F-0001", "motor", E1)
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)
    staged = stage(jkb, "F-0002", "drift", N)
    assert run(jkb, "put", str(staged)) == 4
    item, = load_items(jkb.cfg)
    strip_states(jkb)  # an item written before M6.10, whose staged copy still matches it

    # the upgrade: the served model moves, so the pair cache's key does and the same states get a new answer
    text = (jkb.root / "kblam.toml").read_text(encoding="utf-8")
    (jkb.root / "kblam.toml").write_text(
        text.replace("liquid/d1.3-ultra-20261130", "liquid/d1.3-ultra-20261201"), encoding="utf-8")
    jkb.fake.served = "liquid/d1.3-ultra-20261201"
    jkb.fake.relations[(E1, N)] = ("cannot_both_be_true", 0.93, 0.91)

    shown = staged.relative_to(jkb.root).as_posix()
    capsys.readouterr()
    assert run(jkb, "resolve", item.id, "--reaffirm") == 1
    err = capsys.readouterr().err
    assert err == (
        f"kblam resolve: {item.id} is a rejected item recorded by an older kblam, without the state hashes a "
        f"resolution needs; the put was refused, so there is nothing to reaffirm. Run kblam put {shown} again: "
        f"a put that is still refused prints the item to resolve, and a put that goes in closes {item.id}\n")
    assert f"resolve {item.id} --distinct" not in err

    # D49: the printed put records a new item at a new ID and leaves the old one open
    monkeypatch.chdir(jkb.root)
    capsys.readouterr()
    assert run(jkb, "put", shown) == 4
    out = capsys.readouterr().out
    open_now = open_ids(jkb)
    assert len(open_now) == 2 and item.id in open_now
    new_id, = set(open_now) - {item.id}
    assert new_id in out

    # a resolution on the pair's sides closes the new item and the old one, and the printed put then goes in
    assert run(jkb, "resolve", new_id, "--distinct", REASON) == 0
    assert open_ids(jkb) == []
    assert run(jkb, "put", shown) == 0


def test_an_older_rejected_items_reaffirm_refusal_names_steps_that_work(jkb, capsys, monkeypatch):
    """D49: the steps the refusal prints, run in order from the state it describes."""
    jkb.add("F-0001", "motor", E1)
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)
    staged = stage(jkb, "F-0002", "drift", N)
    assert run(jkb, "put", str(staged)) == 4
    item, = load_items(jkb.cfg)
    strip_states(jkb)
    capsys.readouterr()
    assert run(jkb, "resolve", item.id, "--reaffirm") == 1
    shown, = re.findall(r"Run kblam put (\S+) again", capsys.readouterr().err)  # as printed
    monkeypatch.chdir(jkb.root)

    assert run(jkb, "put", shown) == 4  # the printed put: still refused, it records the state hashes
    stamped, = load_items(jkb.cfg)
    assert (stamped.id, stamped.new_state, stamped.existing_state) == (item.id, state(N), state(E1))
    assert run(jkb, "resolve", item.id, "--distinct", REASON) == 0
    assert run(jkb, "put", shown) == 0
    assert open_ids(jkb) == []


def test_an_older_rejected_items_refusal_reports_a_staged_copy_edited_since(jkb, capsys, monkeypatch):
    """F4 R1: a staged copy edited since the item was raised is closed by the printed put, so the refusal
    must not name a resolve of the old item; it names the put, and the steps it prints work (D49)."""
    jkb.add("F-0001", "motor", E1)
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)
    staged = stage(jkb, "F-0002", "drift", N)
    assert run(jkb, "put", str(staged)) == 4
    item, = load_items(jkb.cfg)
    jkb.fake.relations[(E1, N_EDITED)] = ("same_fact", 0.93, 0.91)
    stage(jkb, "F-0002", "drift", N_EDITED)  # the same staged path, a different claim
    strip_states(jkb)  # an item written before M6.10, whose staged copy no longer matches it
    before = seed_ledger(jkb)
    shown = staged.relative_to(jkb.root).as_posix()
    capsys.readouterr()
    assert run(jkb, "resolve", item.id, "--reaffirm") == 1
    assert capsys.readouterr().err == (
        f"kblam resolve: {item.id} is a rejected item recorded by an older kblam, without the state hashes "
        f"a resolution needs; the put was refused, so there is nothing to reaffirm, and the staged F-0002 has "
        f"changed since. Run kblam put {shown}: the put closes {item.id}, and a put that is still refused "
        f"prints the new item to resolve\n")
    assert snapshot(jkb) == before and open_ids(jkb) == [item.id]  # the refusal wrote nothing

    # D49: the printed put closes the old item and names the new one it records
    monkeypatch.chdir(jkb.root)
    capsys.readouterr()
    assert run(jkb, "put", shown) == 4
    raised, = open_ids(jkb)
    assert raised != item.id and raised in capsys.readouterr().out  # the new item to resolve, as printed
    closed = next(i for i in load_items(jkb.cfg) if i.id == item.id)
    assert (closed.status, closed.close_reason) == ("closed", "the staged finding changed")

    assert run(jkb, "resolve", raised, "--distinct", REASON) == 0
    assert run(jkb, "put", shown) == 0
    assert open_ids(jkb) == []


def test_an_older_rejected_items_refusal_when_the_existing_finding_changed(jkb, capsys, monkeypatch):
    """B2: the staged copy still matches the item, but the finding it was checked against changed since, so
    a re-put records a new item; the refusal must not name a resolve of the old one, and the steps it prints
    work (D49)."""
    jkb.add("F-0001", "motor", E1)
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)
    staged = stage(jkb, "F-0002", "drift", N)
    assert run(jkb, "put", str(staged)) == 4
    item, = load_items(jkb.cfg)
    strip_states(jkb)  # an item written before M6.10, whose staged copy still matches it
    assert rewrite(jkb, "F-0001", E1, E1_EDITED).ok  # the existing side moves: the default relation is unrelated
    jkb.fake.relations[(E1_EDITED, N)] = ("same_fact", 0.93, 0.91)  # so the re-put is refused too
    shown = staged.relative_to(jkb.root).as_posix()
    capsys.readouterr()
    assert run(jkb, "resolve", item.id, "--reaffirm") == 1
    err = capsys.readouterr().err
    assert err == (
        f"kblam resolve: {item.id} is a rejected item recorded by an older kblam, without the state hashes a "
        f"resolution needs; the put was refused, so there is nothing to reaffirm. Run kblam put {shown} again: a "
        f"put that is still refused prints the item to resolve, and a put that goes in closes {item.id}\n")
    assert f"resolve {item.id} --distinct" not in err

    # D49: the printed put prints the new item to resolve and leaves the old one open
    monkeypatch.chdir(jkb.root)
    capsys.readouterr()
    assert run(jkb, "put", shown) == 4
    out = capsys.readouterr().out
    new_id, = set(open_ids(jkb)) - {item.id}
    assert new_id in out

    assert run(jkb, "resolve", new_id, "--distinct", REASON) == 0
    assert run(jkb, "put", shown) == 0  # the put goes in, and closes the old item with it
    assert open_ids(jkb) == []


def test_an_older_rejected_items_refusal_with_a_v1_staged_copy(jkb, capsys, monkeypatch):
    """NIT 3: an item whose fingerprints are in the v1 format, with a byte-identical staged copy, was wrongly
    told the copy had changed. It is the older-item case, so the refusal names no resolve of it (D49)."""
    jkb.add("F-0001", "motor", E1)
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)
    staged = stage(jkb, "F-0002", "drift", N)
    assert run(jkb, "put", str(staged)) == 4
    strip_states(jkb)  # an item written before M6.10, whose staged copy is still in .kblam/staging
    item, = load_items(jkb.cfg)
    staged_finding = parse_finding(staged.relative_to(jkb.root).as_posix(), staged.read_bytes())
    installed = next(f for f in load_view(jkb.cfg).findings if f.file_id == "F-0001")
    item.new_fp, item.existing_fp = fingerprint_v1(staged_finding), fingerprint_v1(installed)
    # a pre-v2 item's ID is the hash of its v1 fingerprints; keeping the v2-based one would collide with the
    # ID the next refused put gives this pair, so its new line could not be recorded
    item.id = item_id_of(item)
    save_items(jkb.cfg, [item])
    shown = staged.relative_to(jkb.root).as_posix()
    capsys.readouterr()
    assert run(jkb, "resolve", item.id, "--reaffirm") == 1
    err = capsys.readouterr().err
    assert err == (
        f"kblam resolve: {item.id} is a rejected item recorded by an older kblam, without the state hashes a "
        f"resolution needs; the put was refused, so there is nothing to reaffirm. Run kblam put {shown} again: a "
        f"put that is still refused prints the item to resolve, and a put that goes in closes {item.id}\n")
    assert "the staged F-0002 has changed since" not in err
    assert f"resolve {item.id} --distinct" not in err

    # D49: the printed put closes the old item and prints the new one to resolve
    monkeypatch.chdir(jkb.root)
    capsys.readouterr()
    assert run(jkb, "put", shown) == 4
    raised, = open_ids(jkb)
    assert raised != item.id and raised in capsys.readouterr().out
    closed = next(i for i in load_items(jkb.cfg) if i.id == item.id)
    prefix = fingerprint(staged_finding, jkb.cfg.scope_separator)[:12]
    assert (closed.status, closed.close_reason) == (
        "closed", f"superseded by a later item at {prefix}, never adjudicated")

    assert run(jkb, "resolve", raised, "--distinct", REASON) == 0
    assert run(jkb, "put", shown) == 0
    assert open_ids(jkb) == []


def test_reaffirm_refuses_an_older_rejected_item_with_no_staged_copy(jkb, capsys):
    jkb.add("F-0001", "motor", E1)
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)
    staged = stage(jkb, "F-0002", "drift", N)
    assert run(jkb, "put", str(staged)) == 4
    item, = load_items(jkb.cfg)
    staged.unlink()  # no staged copy is left for a put to record the state hashes from
    strip_states(jkb)
    before = seed_ledger(jkb)
    ledger = (jkb.root / RESOLUTIONS_NAME).read_text(encoding="utf-8")
    capsys.readouterr()
    assert run(jkb, "resolve", item.id, "--reaffirm") == 1
    assert capsys.readouterr().err == (
        f"kblam resolve: {item.id} is a rejected item recorded by an older kblam, without the state hashes a "
        f"resolution needs, and its finding is no longer staged at that version, so neither --reaffirm nor "
        f"--distinct can close it. If F-0002 was withdrawn and will not be installed, run kblam resolve {item.id} "
        f"--withdrawn REASON\n")
    # D49: --distinct now names the command that works too, and the refusal wrote nothing
    assert run(jkb, "resolve", item.id, "--distinct", REASON) == 1
    assert capsys.readouterr().err == (
        f"kblam resolve: {item.id} was recorded by an older kblam, without the state hash a resolution records for "
        f"F-0002, and F-0002 is not in the knowledge base at the fingerprint the item was raised at "
        f"({item.new_fp}), and no staged copy is left, so neither --reaffirm nor --distinct can close it. If "
        f"F-0002 was withdrawn and will not be installed, run kblam resolve {item.id} --withdrawn REASON\n")
    assert snapshot(jkb) == before and open_ids(jkb) == [item.id]

    # the field case in miniature: --withdrawn closes it, and the ledger is untouched
    assert run(jkb, "resolve", item.id, "--withdrawn", REASON) == 0
    closed, = load_items(jkb.cfg)
    assert (closed.status, closed.close_reason) == ("closed", f"withdrawn: {REASON}")
    assert closed.closed is not None
    assert (jkb.root / RESOLUTIONS_NAME).read_text(encoding="utf-8") == ledger
    capsys.readouterr()
    assert run(jkb, "items") == 0
    assert capsys.readouterr().out == "kblam items: no open review, rejected or unchecked items\n"


def test_withdrawn_closes_a_rejected_item_whose_staged_finding_is_gone(jkb, capsys):
    """A rejected item whose finding was never installed and whose staged copy is gone has no other way
    closed: --withdrawn closes that one item in .kblam/review.jsonl and writes nothing to the ledger."""
    jkb.add("F-0001", "motor", E1)
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)
    staged = stage(jkb, "F-0002", "drift", N)
    assert run(jkb, "put", str(staged)) == 4
    item, = load_items(jkb.cfg)
    staged.unlink()
    seed_ledger(jkb)
    ledger = (jkb.root / RESOLUTIONS_NAME).read_text(encoding="utf-8")
    capsys.readouterr()

    assert run(jkb, "resolve", item.id, "--withdrawn", REASON) == 0
    out = capsys.readouterr().out
    assert (f"kblam resolve: closed {item.id} (same_fact F-0002 vs F-0001): withdrawn: {REASON}\n") in out
    assert ("kblam resolve: the withdrawal is recorded in .kblam/review.jsonl; nothing is added to "
            "kblam.resolutions.jsonl\n") in out
    closed, = load_items(jkb.cfg)
    assert (closed.status, closed.close_reason) == ("closed", f"withdrawn: {REASON}")
    assert closed.closed is not None
    assert (jkb.root / RESOLUTIONS_NAME).read_text(encoding="utf-8") == ledger  # the ledger is untouched
    raw, = (jkb.cfg.state_dir / REVIEW_NAME).read_text(encoding="utf-8").splitlines()
    assert set(json.loads(raw)) == set(ReviewItem.__dataclass_fields__)  # no new key in review.jsonl
    assert run(jkb, "validate") == 0
    capsys.readouterr()
    assert run(jkb, "items") == 0
    assert capsys.readouterr().out == "kblam items: no open review, rejected or unchecked items\n"
    assert run(jkb, "resolve", item.id, "--withdrawn", REASON) == 1
    assert capsys.readouterr().err == f"kblam resolve: {item.id} is already closed (withdrawn: {REASON})\n"


def test_withdrawn_refuses_while_the_staged_finding_is_there_and_names_the_put(jkb, capsys, monkeypatch):
    jkb.add("F-0001", "motor", E1)
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)
    staged = stage(jkb, "F-0002", "drift", N)
    assert run(jkb, "put", str(staged)) == 4
    item, = load_items(jkb.cfg)
    shown = staged.relative_to(jkb.root).as_posix()
    capsys.readouterr()

    assert run(jkb, "resolve", item.id, "--withdrawn", REASON) == 1
    assert capsys.readouterr().err == (
        f"kblam resolve: {item.id} is a rejected item whose staged F-0002 is still there; run kblam put {shown}: "
        f"a put that goes in closes it, and one that is refused prints the item to resolve\n")
    # D49: the printed put is refused again and prints the item to resolve
    monkeypatch.chdir(jkb.root)
    capsys.readouterr()
    assert run(jkb, "put", shown) == 4
    assert item.id in capsys.readouterr().out


def test_withdrawn_refuses_an_installed_finding(jkb, capsys):
    jkb.add("F-0001", "motor", E1)
    jkb.add("F-0002", "drift", N)
    fps = current_fingerprints(load_view(jkb.cfg))
    item = ReviewItem("R-00000001", "rejected", "open", "F-0002", fps["F-0002"], "F-0001", fps["F-0001"],
                      "same_fact", message="m", created="t")
    save_items(jkb.cfg, [item])
    capsys.readouterr()

    assert run(jkb, "resolve", item.id, "--withdrawn", REASON) == 1
    assert capsys.readouterr().err == (
        f"kblam resolve: {item.id} is a rejected item, and F-0002 is in the knowledge base, so its side was not "
        f"withdrawn. If the two findings state distinct facts, run kblam resolve {item.id} --distinct REASON\n")
    # D49: the --distinct the message names goes through
    assert run(jkb, "resolve", item.id, "--distinct", REASON) == 0
    assert open_ids(jkb) == []

    # the old-item sub-case: the installed copy is at another fingerprint, so --distinct could fail at
    # _state_in_tree; the text names no command (D49)
    old = ReviewItem("R-00000002", "rejected", "open", "F-0002", "00000000000d", "F-0001", fps["F-0001"],
                     "same_fact", message="m", created="t")
    save_items(jkb.cfg, [old])
    capsys.readouterr()
    assert run(jkb, "resolve", old.id, "--withdrawn", REASON) == 1
    err = capsys.readouterr().err
    assert err == (
        f"kblam resolve: {old.id} is a rejected item, and F-0002 is in the knowledge base, so its side was not "
        f"withdrawn. Leave it as it is and tell the user\n")
    assert f"resolve {old.id}" not in err


def test_withdrawn_refuses_a_review_item_and_names_a_distinct_that_works(jkb, capsys):
    """D49: --withdrawn is for a rejected item. A review item's finding is in the knowledge base, so the
    refusal names the --distinct that works, and the refusal writes neither file."""
    item_id = restated(jkb)  # a put accepted with an open review item, not a refused rejected put
    item, = load_items(jkb.cfg)
    assert (item.kind, item.open) == ("review", True)
    before = seed_ledger(jkb)
    capsys.readouterr()

    assert run(jkb, "resolve", item_id, "--withdrawn", REASON) == 1
    assert capsys.readouterr().err == (
        f"kblam resolve: {item_id} is a review item, whose finding is in the knowledge base, so --withdrawn does "
        f"not apply. If the two findings state distinct facts, run kblam resolve {item_id} --distinct REASON\n")
    assert snapshot(jkb) == before and open_ids(jkb) == [item_id]  # the refusal wrote nothing

    # D49: the --distinct the message names closes it
    assert run(jkb, "resolve", item_id, "--distinct", REASON) == 0
    closed, = load_items(jkb.cfg)
    assert (closed.status, closed.close_reason) == ("closed", f"distinct: {REASON}")
    assert open_ids(jkb) == []


def test_an_older_installed_rejected_item_keeps_the_leave_it_text(jkb, capsys):
    """D49: an older rejected item whose installed finding is at another fingerprint has no close at all,
    so --distinct and --reaffirm say to leave it as it is, and neither names --withdrawn."""
    jkb.add("F-0001", "motor", E1)
    jkb.add("F-0002", "drift", N)
    fps = current_fingerprints(load_view(jkb.cfg))
    item = ReviewItem("R-00000003", "rejected", "open", "F-0002", "00000000000d", "F-0001", fps["F-0001"],
                      "same_fact", message="m", created="t")  # recorded before M6.10: no state hashes
    save_items(jkb.cfg, [item])
    before = seed_ledger(jkb)
    capsys.readouterr()

    assert run(jkb, "resolve", item.id, "--distinct", REASON) == 1
    err = capsys.readouterr().err
    assert err == (
        f"kblam resolve: {item.id} was recorded by an older kblam, without the state hash a resolution records for "
        f"F-0002, and F-0002 is not in the knowledge base at the fingerprint the item was raised at "
        f"({item.new_fp}), and no staged copy is left, so neither --reaffirm nor --distinct can close it yet. "
        f"Leave it as it is and tell the user\n")
    assert "--withdrawn" not in err

    assert run(jkb, "resolve", item.id, "--reaffirm") == 1
    err = capsys.readouterr().err
    assert err == (
        f"kblam resolve: {item.id} is a rejected item recorded by an older kblam, without the state hashes a "
        f"resolution needs, and its finding is no longer staged at that version, so neither --reaffirm nor "
        f"--distinct can close it yet. Leave it as it is and tell the user\n")
    assert "--withdrawn" not in err
    assert snapshot(jkb) == before and open_ids(jkb) == [item.id]  # both refusals wrote nothing


def test_withdrawn_says_leave_it_when_the_other_side_moved(jkb, capsys):
    """D49: the installed copy is at the item's fingerprint, but the older item records no state hash for the
    other side and that side moved, so --distinct would fail at _state_in_tree: --withdrawn must say to leave
    it as it is, not name a --distinct that fails."""
    jkb.add("F-0001", "motor", E1)
    jkb.add("F-0002", "drift", N)
    fps = current_fingerprints(load_view(jkb.cfg))
    item = ReviewItem("R-00000004", "rejected", "open", "F-0002", fps["F-0002"], "F-0001", fps["F-0001"],
                      "same_fact", message="m", created="t")  # recorded before M6.10: no state hashes
    save_items(jkb.cfg, [item])
    assert rewrite(jkb, "F-0001", E1, E1_EDITED).ok  # the existing side moves after the item was recorded
    item, = load_items(jkb.cfg)
    assert (item.existing_state, item.new_state) == (None, None)
    assert item.existing_fp != current_fingerprints(load_view(jkb.cfg))["F-0001"]
    before = seed_ledger(jkb)
    capsys.readouterr()

    assert run(jkb, "resolve", item.id, "--withdrawn", REASON) == 1
    err = capsys.readouterr().err
    assert err == (
        f"kblam resolve: {item.id} is a rejected item, and F-0002 is in the knowledge base, so its side was not "
        f"withdrawn. Leave it as it is and tell the user\n")
    assert "--distinct" not in err
    assert snapshot(jkb) == before and open_ids(jkb) == [item.id]  # the refusal wrote nothing


def test_withdrawn_reason_merged_into_and_mode_checks(jkb, capsys):
    jkb.add("F-0001", "motor", E1)
    jkb.fake.relations[(E1, N)] = ("same_fact", 0.93, 0.91)
    staged = stage(jkb, "F-0002", "drift", N)
    assert run(jkb, "put", str(staged)) == 4
    item, = load_items(jkb.cfg)
    staged.unlink()
    before = seed_ledger(jkb)
    capsys.readouterr()

    assert run(jkb, "resolve", item.id, "--withdrawn", "") == 1
    assert capsys.readouterr().err == (
        "kblam resolve: --withdrawn needs a reason: say why F-0002 was withdrawn and will not be installed\n")
    for argv in (("--distinct", REASON, "--withdrawn", REASON), ("--reaffirm", "--withdrawn", REASON)):
        assert run(jkb, "resolve", item.id, *argv) == 2
        assert capsys.readouterr().err == (
            "kblam resolve: give only one of --distinct REASON, --reaffirm or --withdrawn REASON\n")
    assert run(jkb, "resolve", item.id, "--distinct", REASON, "--merged-into", "F-0100") == 2
    assert capsys.readouterr().err == "kblam resolve: --merged-into goes with --withdrawn\n"
    assert run(jkb, "resolve", item.id, "--withdrawn", REASON, "--merged-into", "F-13") == 1
    assert capsys.readouterr().err == "kblam resolve: --merged-into 'F-13' is not a finding ID like F-0137\n"
    assert run(jkb, "resolve", item.id, "--withdrawn", REASON, "--merged-into", "F-0002") == 1
    assert capsys.readouterr().err == (
        "kblam resolve: --merged-into names the finding that now states what F-0002 stated, so it cannot be "
        "F-0002 itself\n")
    assert snapshot(jkb) == before and open_ids(jkb) == [item.id]  # every refusal wrote nothing

    assert run(jkb, "resolve", item.id, "--withdrawn", REASON, "--merged-into", "F-0100") == 0
    closed, = load_items(jkb.cfg)
    assert closed.close_reason == f"withdrawn: {REASON} (merged into F-0100)"
    assert (jkb.root / RESOLUTIONS_NAME).read_bytes() == before[str(jkb.root / RESOLUTIONS_NAME)]


def test_reaffirm_refuses_an_older_rejected_revision_item(jkb, capsys, monkeypatch):
    """BLOCKING 1: a rejected revision item recorded before M6.10 is checked for its state hashes first, so
    the text it prints names the put that records them, not the revision item's --distinct, which fails (D49)."""
    jkb.fake.nouls[N] = 0.9
    staged = stage(jkb, "F-0001", "drift", N)
    assert run(jkb, "put", str(staged)) == 4
    item, = load_items(jkb.cfg)
    assert item.verdict == "revision"
    strip_states(jkb)  # an item written before M6.10, whose staged copy is still in .kblam/staging
    shown = staged.relative_to(jkb.root).as_posix()
    capsys.readouterr()
    assert run(jkb, "resolve", item.id, "--reaffirm") == 1
    err = capsys.readouterr().err
    assert err == (
        f"kblam resolve: {item.id} is a rejected item recorded by an older kblam, without the state hashes a "
        f"resolution needs; the put was refused, so there is nothing to reaffirm. Run kblam put {shown} again: "
        f"a put that is still refused prints the item to resolve, and a put that goes in closes {item.id}\n")
    assert "is a revision item" not in err
    assert f"resolve {item.id} --distinct" not in err

    # D49: the printed put stamps the same item with the state hashes, and prints the item to resolve
    monkeypatch.chdir(jkb.root)
    capsys.readouterr()
    assert run(jkb, "put", shown) == 4
    out = capsys.readouterr().out
    stamped, = load_items(jkb.cfg)
    assert (stamped.id, stamped.new_state) == (item.id, state(N))
    assert item.id in out

    assert run(jkb, "resolve", item.id, "--distinct", "it gives the warm-up time as measured") == 0
    assert run(jkb, "put", shown) == 0
    assert open_ids(jkb) == []


def test_reaffirm_refuses_a_pair_never_resolved_as_distinct(jkb, capsys):
    item_id = restated(jkb)
    before = seed_ledger(jkb)
    capsys.readouterr()
    assert run(jkb, "resolve", item_id, "--reaffirm") == 1
    assert capsys.readouterr().err == (
        f"kblam resolve: {item_id}: F-0002 and F-0001 were never resolved as distinct, so there is no earlier "
        f"resolution to reaffirm. If they state different facts, run kblam resolve {item_id} --distinct REASON\n")
    assert snapshot(jkb) == before and open_ids(jkb) == [item_id]  # the refusal wrote nothing
    # D49: the step the message names works
    assert run(jkb, "resolve", item_id, "--distinct", REASON) == 0


def test_resolve_refuses_both_or_neither_of_distinct_and_reaffirm(jkb, capsys):
    item_id = restated(jkb)
    before = seed_ledger(jkb)
    capsys.readouterr()
    assert run(jkb, "resolve", item_id, "--distinct", REASON, "--reaffirm") == 2
    assert capsys.readouterr().err == (
        "kblam resolve: give only one of --distinct REASON, --reaffirm or --withdrawn REASON\n")
    assert snapshot(jkb) == before and open_ids(jkb) == [item_id]  # the refusal wrote nothing
    assert run(jkb, "resolve", item_id) == 2
    assert capsys.readouterr().err == (
        "kblam resolve: give --distinct REASON to say why the decider misread the item, --reaffirm to re-record the "
        "pair's earlier distinct resolution, or --withdrawn REASON to close a rejected item whose finding was "
        "withdrawn\n")
    assert snapshot(jkb) == before and open_ids(jkb) == [item_id]  # neither refusal wrote anything


def test_reaffirm_accepts_an_earlier_line_at_the_current_state_hashes(jkb):
    item_id = restated(jkb)
    item, = load_items(jkb.cfg)
    # a crash between the ledger append and the item save leaves the item open at the resolved states
    resolutions.append(jkb.cfg, resolutions.resolution(
        resolutions.DISTINCT, [(item.new_id, item.new_state), (item.existing_id, item.existing_state)], REASON))
    assert run(jkb, "resolve", item_id, "--reaffirm") == 0
    first, second = lines(jkb)
    assert (first["reason"], second["reason"]) == (
        REASON, f"reaffirmed: {REASON} (first recorded on {first['date']} UTC)")
    assert open_ids(jkb) == []
