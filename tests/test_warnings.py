"""Warnings and owners through every issue consumer (SPEC §5, §5.2.4; M6.11 U2).

A warning prints and nothing else: it never fails `kblam validate`, never refuses a put and never
blocks a Stop. Only errors do, and those are what every consumer counts. K1-K11 issues name the
finding they are about as their owner.

The warning is injected by patching `validate` in each module that calls it: cli and store import it
into their own namespace, so patching `kblam.rules` alone would not reach them; the Stop hook imports
it from `kblam.rules` inside the call, so patching the module covers that path.
"""

from __future__ import annotations

import json

import pytest

from kblam import approval, cli, hook, rules, store
from kblam.review_index import generate_review_index
from kblam.rules import Issue
from kblam.view import load_view

from conftest import finding_text
from test_approval import commit, git, gkb, run  # noqa: F401 (gkb is a fixture)
from test_k14 import CLAIM, LINE3, TRACE, add_finding, put, quoted, sc, use
from test_store import CLAIM_A, fill

FINDING = "findings/calibration/F-0001-motor.md"   # the finding the injected issue is about
MESSAGE = "synthetic: the excerpt no longer covers the assertion"


@pytest.fixture
def inject(monkeypatch, kb):
    """Patch every module that calls `validate`, so each run also sees one issue per given level."""
    real = rules.validate

    def install(*levels: str, code: str = "K14", candidate_only: bool = False):
        extras = [Issue(FINDING, 0, code, MESSAGE, level=level, owner="F-0001") for level in levels]

        def patched(view, focus=frozenset(), *, trust_state=True):
            added = extras if not candidate_only or any(f.file_id == "F-0001" for f in view.findings) else []
            return list(real(view, focus, trust_state=trust_state)) + list(added)

        for module in (cli, store, rules):
            monkeypatch.setattr(module, "validate", patched)
        return kb

    return install


def run_validate(kb) -> int:
    return cli.main(["--root", str(kb.root), "validate"])


def stop_hook(kb) -> int:
    return hook._stop(kb.cfg, "Stop", {"hook_event_name": "Stop", "stop_hook_active": False,
                                       "cwd": str(kb.root)})


def changed_tree(kb) -> None:
    """Rewrite a finding outside kblam, so the Stop hook validates (its digest differs from tree.hash)."""
    kb.write(FINDING, finding_text("F-0001", CLAIM_A, body="More detail, written by a shell command."))


# --- validate -----------------------------------------------------------------------------------


def test_a_warning_prints_and_validate_still_exits_zero(kb, inject, capsys):
    kb.add("F-0001", "motor", CLAIM_A)
    inject("warning")
    capsys.readouterr()

    assert run_validate(kb) == 0
    out = capsys.readouterr().out
    assert f"K14 warning {FINDING}: {MESSAGE}" in out
    assert "error(s)" not in out and "OK (1 findings)" in out


def test_an_error_of_the_same_shape_still_fails_validate(kb, inject, capsys):
    kb.add("F-0001", "motor", CLAIM_A)
    inject("error")
    capsys.readouterr()

    assert run_validate(kb) == 1
    out = capsys.readouterr().out
    assert f"K14 {FINDING}: {MESSAGE}" in out and " warning " not in out
    assert "kblam validate: 1 error(s)" in out


def test_validate_counts_the_errors_beside_a_warning(kb, inject, capsys):
    kb.add("F-0001", "motor", CLAIM_A)
    inject("error", "warning")
    capsys.readouterr()

    assert run_validate(kb) == 1
    out = capsys.readouterr().out
    assert f"K14 {FINDING}: {MESSAGE}" in out and f"K14 warning {FINDING}: {MESSAGE}" in out
    assert "kblam validate: 1 error(s)" in out


# --- put ----------------------------------------------------------------------------------------


def test_a_warning_does_not_refuse_a_put(kb, inject, capsys):
    inject("warning")
    assert cli.main(["--root", str(kb.root), "new", "calibration", "motor warm-up drift"]) == 0
    path = kb.root / capsys.readouterr().out.strip()
    fill(path, CLAIM_A)
    capsys.readouterr()

    assert cli.main(["--root", str(kb.root), "put", str(path)]) == 0
    out = capsys.readouterr().out
    assert f"K14 warning {FINDING}: {MESSAGE}" in out
    assert "rejected" not in out and "is unchanged" not in out
    assert path.name in out and not path.exists()   # installed, not refused
    installed = kb.findings / "calibration" / path.name
    assert installed.is_file() and kb.issues() == []  # the only issue was the injected warning


def test_an_error_of_another_rule_still_refuses_a_put(kb, inject, capsys):
    inject("error", code="K1", candidate_only=True)   # an introduced K1 error refuses a put
    assert cli.main(["--root", str(kb.root), "new", "calibration", "motor warm-up drift"]) == 0
    path = kb.root / capsys.readouterr().out.strip()
    fill(path, CLAIM_A)
    capsys.readouterr()

    assert cli.main(["--root", str(kb.root), "put", str(path)]) == 1
    out = capsys.readouterr().out
    assert f"K1 {FINDING}: {MESSAGE}" in out
    assert "kblam put: rejected F-0001 (1 error(s))" in out and "findings/ is unchanged" in out
    assert path.is_file() and not (kb.findings / "calibration" / path.name).exists()


def test_a_k14_error_the_put_does_not_newly_affect_is_kept_and_does_not_refuse(kb, inject, capsys):
    """K14 refuses a put only for an excerpt the installed finding did not already have affected
    (SPEC §5.2.4), so the finding's other K14 errors are listed, not obeyed."""
    inject("error")
    assert cli.main(["--root", str(kb.root), "new", "calibration", "motor warm-up drift"]) == 0
    path = kb.root / capsys.readouterr().out.strip()
    fill(path, CLAIM_A)

    result = store.put(kb.cfg, path)
    assert result.ok and result.issues == []
    assert [(i.code, i.level) for i in result.kept] == [("K14", "error")]
    assert (kb.findings / "calibration" / path.name).is_file()


def test_put_reports_a_warning_in_result_warnings_not_issues(kb, inject, monkeypatch):
    """The store's split: `issues` refuses, `warnings` is only reported (cli prints both)."""
    kb.add("F-0001", "motor", CLAIM_A)
    path = kb.write(".kblam/staging/F-0002-drift.md",
                    finding_text("F-0002", "The motor warm-up drift settles within 90 seconds of power-on."))
    inject("warning")

    result = store.put(kb.cfg, path)
    assert result.ok and result.issues == []
    assert [i.code for i in result.warnings] == ["K14"] and result.warnings[0].level == "warning"
    assert (kb.findings / "calibration" / "F-0002-drift.md").is_file()


# --- Stop hook ----------------------------------------------------------------------------------


def test_a_warning_leaves_the_stop_hook_silent(kb, inject, capsys):
    kb.add("F-0001", "motor", CLAIM_A)
    changed_tree(kb)
    inject("warning")
    capsys.readouterr()

    assert stop_hook(kb) == 0
    assert capsys.readouterr().out == ""  # no block, no note: exactly as when the tree is clean


def test_an_error_of_the_same_shape_still_blocks_the_stop_hook(kb, inject, capsys):
    kb.add("F-0001", "motor", CLAIM_A)
    changed_tree(kb)
    inject("error")
    capsys.readouterr()

    assert stop_hook(kb) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["decision"] == "block"
    assert f"K14 {FINDING}: {MESSAGE}" in answer["reason"]


# --- owner --------------------------------------------------------------------------------------


def test_k1_to_k11_issues_name_the_finding_they_are_about(kb):
    kb.add("F-0001", "sensor", CLAIM_A, extra="anchors: [0x1A2B3C]\n")                  # K1, a field
    kb.add("F-0002", "drift", "The earlier reading is no longer true.", topic="motor")  # K4
    kb.write("findings/motor/F-0003-broken.md",                                        # K1, unparseable
             finding_text("F-0003", "The motor reaches steady output after 90 seconds.", topic="motor",
                          extra="evidence: [evidence/2026-09-22-ratio/]\n"))
    kb.reindex()

    assert [(i.code, i.owner) for i in kb.issues()] == [("K1", "F-0001"), ("K4", "F-0002"),
                                                        ("K1", "F-0003")]


# --- K14 warnings: what validate shows (F9) ------------------------------------------------------
#
# Plain validate summarizes a K14 warning whose finding is not staged, changed or new relative to
# HEAD; --all-warnings lists it. A current checked use settles its (finding, challenge) warning in
# either mode. A KB that git cannot place prints every warning, as it always did.

CLAIM_WARM = "The motor reaches steady output after 90 seconds of warm-up."
CLAIM_TRAY = "The media tray reports its type through two contact pins read at load time."
COUNT_LINE = ("kblam validate: 1 K14 warning(s) on findings that are not staged, changed or new are not "
              "shown; run kblam validate --all-warnings to list them")


def two_warnings(kb, source_repo) -> None:
    """A confirmed challenge and two findings that each name its source in evidence: one K14 warning each."""
    put(kb, "source-challenge", sc(source_repo))
    kb.add("F-0001", "alpha", CLAIM_WARM, evidence=f"[{TRACE}]")
    kb.add("F-0002", "beta", CLAIM_TRAY, evidence=f"[{TRACE}]")
    view = load_view(kb.cfg)
    kb.write(f"{view.cfg.review_dir}/INDEX.md", generate_review_index(view))


def k14_line(kb, finding: str) -> str:
    return f"K14 warning findings/calibration/{finding}"


def test_plain_validate_summarizes_a_warning_on_an_unchanged_finding(gkb, source_repo, capsys):
    two_warnings(gkb, source_repo)
    commit(gkb, "findings")
    path = gkb.findings / "calibration" / "F-0001-alpha.md"
    path.write_bytes(path.read_bytes() + b"\nA sentence added in the worktree.\n")
    capsys.readouterr()

    code, out, err = run(gkb, capsys, "validate")
    assert code == 0, out + err
    assert k14_line(gkb, "F-0001-alpha.md") in out
    assert "evidence lists" in out
    assert "F-0002-beta.md" not in out
    assert COUNT_LINE in out
    assert out.endswith("kblam validate: OK (2 findings)\n")


def test_all_warnings_lists_both_and_prints_no_count_line(gkb, source_repo, capsys):
    two_warnings(gkb, source_repo)
    commit(gkb, "findings")
    path = gkb.findings / "calibration" / "F-0001-alpha.md"
    path.write_bytes(path.read_bytes() + b"\nA sentence added in the worktree.\n")
    capsys.readouterr()

    code, out, err = run(gkb, capsys, "validate", "--all-warnings")
    assert code == 0, out + err
    assert k14_line(gkb, "F-0001-alpha.md") in out and k14_line(gkb, "F-0002-beta.md") in out
    assert "K14 warning(s) on findings" not in out


def test_a_kb_outside_git_prints_every_warning_in_full(kb, source_repo, capsys):
    two_warnings(kb, source_repo)
    capsys.readouterr()

    code, out, err = run(kb, capsys, "validate")
    assert code == 0, out + err
    assert k14_line(kb, "F-0001-alpha.md") in out and k14_line(kb, "F-0002-beta.md") in out
    assert "K14 warning(s) on findings" not in out


@pytest.fixture
def unborn_gkb(kb, monkeypatch):
    """The fixture KB as a git repository with nothing committed yet (git init only, HEAD unborn)."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(kb.root.parent / "gitconfig"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(kb.root.parent))
    kb.write(".gitignore", ".kblam/\n")
    git(kb, "init", "-q")
    return kb


def test_the_first_commit_prints_every_warning_in_full(unborn_gkb, source_repo, capsys):
    """With no HEAD every finding the index holds is new, so --commit summarizes none of them: the first
    commit prints both warnings in full, as plain validate does, and neither run prints the count line."""
    kb = unborn_gkb
    two_warnings(kb, source_repo)
    approval.record_approval(kb.cfg, (kb.root / "kblam.toml").read_bytes())  # the first commit adds kblam.toml
    capsys.readouterr()

    code, out, err = run(kb, capsys, "validate")
    assert code == 0, out + err
    assert k14_line(kb, "F-0001-alpha.md") in out and k14_line(kb, "F-0002-beta.md") in out
    assert "K14 warning(s) on findings" not in out

    git(kb, "add", "-A")
    code, out, err = run(kb, capsys, "validate", "--commit")
    assert code == 0, out + err
    assert k14_line(kb, "F-0001-alpha.md") in out and k14_line(kb, "F-0002-beta.md") in out
    assert "K14 warning(s) on findings" not in out


def test_a_staged_copy_keeps_the_finding_warning_in_full(gkb, source_repo, capsys):
    two_warnings(gkb, source_repo)
    commit(gkb, "findings")
    gkb.write(".kblam/staging/F-0002-beta.md",
              (gkb.findings / "calibration" / "F-0002-beta.md").read_bytes())
    capsys.readouterr()

    code, out, err = run(gkb, capsys, "validate")
    assert code == 0, out + err
    assert k14_line(gkb, "F-0002-beta.md") in out
    assert "F-0001-alpha.md" not in out
    assert COUNT_LINE in out


def test_commit_summarizes_a_finding_with_only_a_staging_copy(gkb, source_repo, capsys):
    """--commit reads the commit's index, and a .kblam/staging copy is not in it: the untouched finding it
    edits is not active, so its warning is summarized as well (plain validate prints it in full)."""
    two_warnings(gkb, source_repo)
    commit(gkb, "findings")
    gkb.write(".kblam/staging/F-0002-beta.md",
              (gkb.findings / "calibration" / "F-0002-beta.md").read_bytes())
    capsys.readouterr()

    code, out, err = run(gkb, capsys, "validate")
    assert code == 0, out + err
    assert k14_line(gkb, "F-0002-beta.md") in out and "F-0001-alpha.md" not in out
    assert COUNT_LINE in out

    code, out, err = run(gkb, capsys, "validate", "--commit")
    assert code == 0, out + err
    assert k14_line(gkb, "F-0001-alpha.md") not in out and k14_line(gkb, "F-0002-beta.md") not in out
    assert COUNT_LINE.replace(": 1 K14", ": 2 K14") in out


def test_a_current_use_settles_its_warning_in_both_modes(gkb, source_repo, capsys):
    put(gkb, "source-challenge", sc(source_repo))
    add_finding(gkb, "3", LINE3, evidence=f"[{TRACE}]")   # a covered excerpt and an evidence warning
    put(gkb, "checked-use", use(gkb))
    view = load_view(gkb.cfg)
    gkb.write(f"{view.cfg.review_dir}/INDEX.md", generate_review_index(view))
    commit(gkb, "records")
    capsys.readouterr()

    for argv in (("validate",), ("validate", "--all-warnings"), ("validate", "--commit")):
        code, out, err = run(gkb, capsys, *argv)
        assert code == 0, out + err
        assert "K14 warning" not in out and "evidence lists" not in out
        assert "K14 warning(s) on findings" not in out
        assert "kblam validate: OK (1 findings)" in out
    code, out, err = run(gkb, capsys, "challenge", "uses", "source-challenge-0001")
    assert code == 0, out + err
    assert "evidence: warning" in out


def test_a_use_settles_a_second_excerpts_range_warning_and_the_evidence_warning(gkb, source_repo, capsys):
    """Settlement is by (finding, challenge), not by the excerpt the use names: ordinal 1 quotes the
    challenged line, ordinal 2 cites that same line but quotes only bytes beside the assertion text (a
    range warning), and evidence lists the source (an evidence warning). The use names ordinal 1, yet
    both warnings stay hidden in plain validate, under --all-warnings and under --commit."""
    put(gkb, "source-challenge", sc(source_repo))
    gkb.add("F-0001", "ratio", CLAIM, evidence=f"[{TRACE}]",
            body=f"{quoted(f'{TRACE}:3', LINE3)}\n\n{quoted(f'{TRACE}:3', 'Row 102: bytes 0x3A 0x3B')}")
    put(gkb, "checked-use", use(gkb, ordinal=1))
    view = load_view(gkb.cfg)
    gkb.write(f"{view.cfg.review_dir}/INDEX.md", generate_review_index(view))
    commit(gkb, "records")
    capsys.readouterr()

    for argv in (("validate",), ("validate", "--all-warnings"), ("validate", "--commit")):
        code, out, err = run(gkb, capsys, *argv)
        assert code == 0, out + err
        assert "K14 warning" not in out and "evidence lists" not in out
        assert "K14 warning(s) on findings" not in out
        assert "kblam validate: OK (1 findings)" in out
    code, out, err = run(gkb, capsys, "challenge", "uses", "source-challenge-0001")
    assert code == 0, out + err
    assert "range: warning" in out and "evidence: warning" in out
