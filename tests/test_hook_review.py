"""M6.11: the hooks guard the review root too (SPEC §8 items 1-3, §12 M6.11 test group 11).

The review root (`research-review/` by default) is guarded like `findings/`: every write under it is
denied, and a removal only for the root itself, a kind folder (`challenges`, `tasks`, `uses`), a
record file (`source-challenge-*.yaml`, `claim-task-*.yaml`, `checked-use-*.yaml`) or a glob that
could name one of those, so a stray file there can still be deleted (that is how a K13 stray-file
error is fixed); a name in the old `SC-`/`CT-`/`CU-` style is no record, so removing one is allowed.
Under `.kblam/`, `.kblam/review-staging/` is exempt as `.kblam/staging/` is, and
`.kblam/review-receipts/` is not. The Stop hook's format-2 digest covers findings/ and the review
root. Offline and deterministic: the hook is driven exactly as tests/test_hook.py drives it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import m611_helpers as m
from conftest import DROP, KBLAM_TOML, NO_EMBEDDINGS, PROMPT_TOML, finding_text, record_text
from kblam import hook
from kblam import records
from kblam.finding import yaml_rt
from test_check import E1, jkb  # noqa: F401 (jkb is a fixture, and hkb is built on it)
from test_fresh_clone import git
from test_hook import POINTER, STATE_TAIL, blocked, call, denied, hkb, stop, tool  # noqa: F401 (hkb too)

REVIEW = "research-review"
CUSTOM = "review/records"
REVIEW_TAIL = ("Review records are written only by kblam: stage one with kblam challenge new, kblam task "
               "new or kblam use review (or kblam challenge/task edit), edit it under .kblam/review-staging/, "
               f"then kblam put it. {POINTER}")


@pytest.fixture(autouse=True)
def no_project_dir(monkeypatch):
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)


@pytest.fixture
def custom(kb):
    """The same KB with a non-default `[review] root` (SPEC §9)."""
    kb.write("kblam.toml", KBLAM_TOML + f'[review]\nroot = "{CUSTOM}"\n' + NO_EMBEDDINGS + PROMPT_TOML)
    return kb


@pytest.fixture
def review_kb(request):
    """test_hook's `hkb`: the KB with the fake decider also behind the Stop hook's check. It is reached by
    name, because ruff reads an imported fixture used as a test parameter as a redefinition (F811)."""
    return request.getfixturevalue("hkb")


# --- file tools: a write under the review root is denied ------------------------------------------


@pytest.mark.parametrize("name, key, rel", [
    ("Write", "file_path", "research-review/challenges/source-challenge-0001.yaml"),
    ("Edit", "file_path", "research-review/INDEX.md"),
    ("Write", "file_path", "research-review/tasks/claim-task-0001.yaml"),
    ("NotebookEdit", "notebook_path", "research-review/uses/checked-use-0001.yaml"),
    ("Write", "file_path", "research-review/"),
    ("Write", "file_path", "evidence/../research-review/new.md"),
])
def test_a_write_under_the_review_root_is_denied(kb, monkeypatch, capsys, name, key, rel):
    for path in (str(kb.root / rel), rel):  # absolute, and relative to the hook's cwd
        code, answer, _ = call("PreToolUse", tool(kb, name, **{key: path}), monkeypatch, capsys)
        assert code == 0
        assert denied(answer) == f"kblam: {name} of {path} under {REVIEW}/ denied. {REVIEW_TAIL}"


@pytest.mark.parametrize("rel", [
    "research-review-notes.md",                # the root's name as a prefix, not as a folder
    "research-review-backup/source-challenge-0001.yaml",
    "evidence/research-review.md",
    "src/tool.py",
    ".kblam/review-staging/source-challenge-0001.yaml",      # the author's staged copy: not kblam's state
    ".kblam/staging/F-0001-motor.md",
])
def test_writes_outside_the_review_root_are_unaffected(kb, monkeypatch, capsys, rel):
    for path in (str(kb.root / rel), rel):
        assert call("PreToolUse", tool(kb, "Write", file_path=path), monkeypatch, capsys) == (0, None, "")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows paths are case-insensitive")
def test_a_review_write_is_denied_whatever_the_case(kb, monkeypatch, capsys):
    target = str(kb.root / "RESEARCH-REVIEW" / "INDEX.md").upper()
    assert denied(call("PreToolUse", tool(kb, "Write", file_path=target), monkeypatch, capsys)[1])


# --- Bash: writes ---------------------------------------------------------------------------------


@pytest.mark.parametrize("command", [
    "echo x > research-review/challenges/source-challenge-0001.yaml",
    "printf '%s' x 2>/dev/null >>research-review/INDEX.md",
    "cat <<'EOF' > research-review/notes.md\nit's here\nEOF",
    "sed -i 's/1.0017/1.0018/' research-review/challenges/source-challenge-0001.yaml",
    "cp /tmp/source-challenge-0003.yaml research-review/challenges/",
    "mv .kblam/review-staging/source-challenge-0001.yaml research-review/challenges/source-challenge-0001.yaml",
    "git status && ls | tee -a notes.txt research-review/notes.md",
    "FOO=1 cp -t research-review/challenges a.yaml b.yaml",
])
def test_a_bash_write_under_the_review_root_is_denied(kb, monkeypatch, capsys, command):
    reason = denied(call("PreToolUse", tool(kb, "Bash", command=command), monkeypatch, capsys)[1])
    assert f" under {REVIEW}/ denied. " in reason and reason.endswith(REVIEW_TAIL)


def test_the_bash_review_deny_names_the_written_targets(kb, monkeypatch, capsys):
    command = "echo x > research-review/challenges/notes.md && tee research-review/INDEX.md"
    reason = denied(call("PreToolUse", tool(kb, "Bash", command=command), monkeypatch, capsys)[1])
    assert reason == (f"kblam: writing research-review/challenges/notes.md, research-review/INDEX.md "
                      f"under {REVIEW}/ denied. {REVIEW_TAIL}")


def test_the_bash_review_deny_names_writes_and_removals(kb, monkeypatch, capsys):
    command = "echo x > research-review/INDEX.md && rm research-review/challenges/source-challenge-0001.yaml"
    reason = denied(call("PreToolUse", tool(kb, "Bash", command=command), monkeypatch, capsys)[1])
    assert reason == (f"kblam: writing research-review/INDEX.md and removing "
                      f"research-review/challenges/source-challenge-0001.yaml under {REVIEW}/ denied. {REVIEW_TAIL}")


# --- Bash: removals -------------------------------------------------------------------------------


@pytest.mark.parametrize("command", [
    "rm research-review/challenges/source-challenge-0001.yaml",           # a record file
    "rm -f research-review/tasks/claim-task-0002.yaml",
    "rmdir research-review/uses",                           # a kind folder
    "rm -rf research-review",                               # the root itself
    "rm research-review/",
    "sudo rm -- research-review/challenges/source-challenge-0001.yaml",
    "rm research-review/challenges/source-*.yaml",          # a glob that could name a record
    "rm research-review/challenges/claim-task-00*.yaml",
    "rm research-review/challenges/*.yaml",
    "rm -rf research-review/*",
    "rm research-review/*.yaml",
    "rm -r research-review/t?sks",                          # a glob over a kind folder
    "rm -r research-review/ch*",
    "mv research-review/challenges/source-challenge-0001.yaml /tmp/",     # the source of an mv
    "mv -t /tmp research-review/uses/checked-use-0001.yaml",
])
def test_a_removal_of_a_record_kind_folder_or_the_root_is_denied(kb, monkeypatch, capsys, command):
    reason = denied(call("PreToolUse", tool(kb, "Bash", command=command), monkeypatch, capsys)[1])
    assert f" under {REVIEW}/ denied. " in reason and reason.endswith(REVIEW_TAIL)


@pytest.mark.parametrize("command", [
    "rm research-review/challenges/c?-0010.yaml",           # globs that name no literal record kind
    "rm research-review/challenges/*0010*",
    "rm research-review/challenges/*-0010.yaml",
    "rm research-review/challenges/s*",                     # a record name does begin with `s` or `c`
    "rm research-review/challenges/c*",
    "rm research-review/challenges/check*",
    "rm research-review/challenges/*-0001.yaml",
    "rm research-review/challenges/*",
    "rm research-review/uses/checked-use-0002*",            # the literal head ends in digits, and the
    "rm research-review/challenges/source-challenge-0002?yaml",   # tail may hold the extension
    "rm research-review/tasks/claim-task-12[3]4.y*",
    "rm research-review/challenges/source-challenge-1*",
])
def test_a_removal_glob_that_could_name_a_record_is_denied(kb, monkeypatch, capsys, command):
    reason = denied(call("PreToolUse", tool(kb, "Bash", command=command), monkeypatch, capsys)[1])
    assert f" under {REVIEW}/ denied. " in reason and reason.endswith(REVIEW_TAIL)


@pytest.mark.parametrize("command", [
    "rm research-review/challenges/*.txt",
    "rm research-review/challenges/*.md",
    "rm research-review/challenges/notes-*",
    "rm research-review/challenges/*.bak",
    "rm research-review/challenges/INDEX.*",
    "rm research-review/challenges/t*",                     # no record name begins with `t` or `u`
    "rm research-review/challenges/u*",                     # (a record name begins with `s` or `c`)
    "rm research-review/challenges/SC-*.yaml",              # an old-style name is no record (D: the ID
    "rm research-review/challenges/SC-0001.yaml",           # rename), so a stray one can be deleted
    "rm research-review/challenges/T*-0010.yaml",
    "rm research-review/challenges/source-challenge-draft.yaml",  # a stray in a kind folder: no digits
    "rm research-review/uses/checked-use-1.yaml",           # fewer than four digits: no record
    "rm research-review/tasks/claim-task-0002.txt",
])
def test_a_removal_glob_that_cannot_name_a_record_passes(kb, monkeypatch, capsys, command):
    assert call("PreToolUse", tool(kb, "Bash", command=command), monkeypatch, capsys) == (0, None, "")


@pytest.mark.parametrize("tool_name, command", [
    ("Bash", "rm research-review/challenges/[c]hecked-use-0010.yaml"),   # a bracket is one glob token:
    ("Bash", "rm research-review/challenges/[ch]ecked-use-0010.yaml"),   # its text is not a literal tail
    ("Bash", "rm research-review/challenges/*00[1-9]0.yaml"),
    ("PowerShell", "Remove-Item research-review/challenges/[c]hecked-use-0010.yaml"),
    ("PowerShell", "Remove-Item research-review/challenges/[ch]ecked-use-0010.yaml"),
    ("PowerShell", "Remove-Item research-review/challenges/*00[1-9]0.yaml"),
])
def test_a_bracket_expression_that_could_name_a_record_is_denied(kb, monkeypatch, capsys, tool_name, command):
    reason = denied(call("PreToolUse", tool(kb, tool_name, command=command), monkeypatch, capsys)[1])
    assert f" under {REVIEW}/ denied. " in reason and reason.endswith(REVIEW_TAIL)


def test_an_unclosed_bracket_is_a_literal_character(kb, monkeypatch, capsys):
    """fnmatch reads a `[` with no `]` as a literal, so this names no record (and `[` is not a token)."""
    command = "rm research-review/challenges/notes[.txt"
    assert call("PreToolUse", tool(kb, "Bash", command=command), monkeypatch, capsys) == (0, None, "")


def test_the_bash_removal_deny_reads_as_under_kblam_it_does(kb, monkeypatch, capsys):
    command = "rm -rf research-review/tasks"
    reason = denied(call("PreToolUse", tool(kb, "Bash", command=command), monkeypatch, capsys)[1])
    assert reason == f"kblam: removing research-review/tasks under {REVIEW}/ denied. {REVIEW_TAIL}"


@pytest.mark.parametrize("command", [
    "rm research-review/INDEX.md",                          # the generated index is regenerable
    "rm research-review/notes.md",
    "rm research-review/challenges/notes.md",               # a K13 stray: how it is fixed
    "rm research-review/challenges/*.txt",
    "rm -rf research-review/scratch/",
    "rm research-review/challenges/source-challenge-0001.txt",
    "rm -rf .",                                             # an ancestor, as the .kblam/ rule allows
    "mv research-review/INDEX.md /tmp/",                    # the source of an mv, when it is no record
    "rm findings/calibration/notes.md",
    "cat research-review/INDEX.md",
    "grep -rn source-challenge-0001 research-review/",
])
def test_removing_a_stray_file_under_the_review_root_passes(kb, monkeypatch, capsys, command):
    assert call("PreToolUse", tool(kb, "Bash", command=command), monkeypatch, capsys) == (0, None, "")


def test_the_hooks_record_name_regex_mirrors_records_filename_re():
    """N6: hook.py mirrors records.FILENAME_RE, because that module imports ruamel and the hook may not.
    The two agree, so a name with no glob character is a record only when it is one."""
    assert hook.RECORD_NAME_RE.pattern == records.FILENAME_RE.pattern
    names = ["source-challenge-0001.yaml", "claim-task-0002.yaml", "checked-use-0003.yaml",
             "source-challenge-draft.yaml", "checked-use-1.yaml", "source-challenge-0001.txt",
             "claim-task-0002.yaml.bak", "notes.yaml", "INDEX.md"]
    for name in names:
        assert bool(hook.RECORD_NAME_RE.match(name)) == bool(records.FILENAME_RE.match(name)), name


def test_an_absolute_target_is_compared_as_a_path(kb, monkeypatch, capsys):
    target = str(kb.root).replace("\\", "/") + f"/{REVIEW}/challenges/source-challenge-0001.yaml"
    reason = denied(call("PreToolUse", tool(kb, "Bash", command=f"rm {target}"), monkeypatch, capsys)[1])
    assert reason == f"kblam: removing {target} under {REVIEW}/ denied. {REVIEW_TAIL}"


# --- PowerShell: writes and removals ---------------------------------------------------------------


@pytest.mark.parametrize("command", [
    "'x' | Set-Content research-review/challenges/source-challenge-0001.yaml",
    "Set-Content -Value x -Path research-review\\INDEX.md",
    "Add-Content -LiteralPath:research-review/INDEX.md -Value y",
    "Get-Date | Out-File -Append research-review/notes.txt",
    "New-Item -ItemType File -Path research-review -Name notes.md",
    "Copy-Item .kblam/review-staging/source-challenge-0001.yaml research-review/challenges/",
    "Move-Item -Dest research-review/challenges/source-challenge-0001.yaml -Path .kblam/review-staging/source-challenge-0001.yaml",
    "Write-Output x *> research-review/log.txt",
])
def test_a_powershell_write_under_the_review_root_is_denied(kb, monkeypatch, capsys, command):
    reason = denied(call("PreToolUse", tool(kb, "PowerShell", command=command), monkeypatch, capsys)[1])
    assert f" under {REVIEW}/ denied. " in reason and reason.endswith(REVIEW_TAIL)


@pytest.mark.parametrize("command", [
    "Remove-Item research-review/challenges/source-challenge-0001.yaml",
    "del research-review\\tasks\\claim-task-0001.yaml",
    "ri -LiteralPath research-review/uses",
    "rm -Recurse -Force research-review",
    "Remove-Item notes.txt, research-review/challenges/source-challenge-0001.yaml",
    "Move-Item research-review/challenges/claim-task-0001.yaml backup/",
    "mi -Path research-review/challenges/source-challenge-0001.yaml -Destination backup/",
])
def test_a_powershell_removal_of_a_record_kind_folder_or_the_root_is_denied(kb, monkeypatch, capsys, command):
    reason = denied(call("PreToolUse", tool(kb, "PowerShell", command=command), monkeypatch, capsys)[1])
    assert f" under {REVIEW}/ denied. " in reason and reason.endswith(REVIEW_TAIL)


def test_the_powershell_mv_deny_names_the_removed_source(kb, monkeypatch, capsys):
    command = "mv research-review/challenges/source-challenge-0001.yaml backup/"
    reason = denied(call("PreToolUse", tool(kb, "PowerShell", command=command), monkeypatch, capsys)[1])

    assert reason == (f"kblam: removing research-review/challenges/source-challenge-0001.yaml under {REVIEW}/ denied. "
                      f"{REVIEW_TAIL}")


@pytest.mark.parametrize("command", [
    "Remove-Item research-review/INDEX.md",
    "Remove-Item research-review/challenges/notes.md",
    "Remove-Item research-review/challenges/*.txt",
    "Get-Content research-review/INDEX.md",
    "Copy-Item research-review/INDEX.md backup/",
    "Remove-Item findings/calibration/notes.md",
])
def test_powershell_removals_of_stray_files_pass(kb, monkeypatch, capsys, command):
    assert call("PreToolUse", tool(kb, "PowerShell", command=command), monkeypatch, capsys) == (0, None, "")


# --- .kblam/review-staging/ and .kblam/review-receipts/ --------------------------------------------


@pytest.mark.parametrize("tool_name, command", [
    ("Bash", "echo x > .kblam/review-staging/source-challenge-0001.yaml"),
    ("Bash", "rm .kblam/review-staging/source-challenge-0001.yaml"),
    ("Bash", "mv .kblam/review-staging/source-challenge-0001.yaml .kblam/review-staging/source-challenge-0002.yaml"),
    ("Bash", "cat .kblam/review-receipts/source-challenge-0001.json"),
    ("PowerShell", "Set-Content -Path .kblam/review-staging/source-challenge-0001.yaml -Value x"),
    ("PowerShell", "Remove-Item .kblam/review-staging/source-challenge-0001.yaml"),
    ("PowerShell", "Get-Content .kblam/review-receipts/source-challenge-0001.json"),
])
def test_the_review_staging_folder_is_exempt_from_the_state_rule(kb, monkeypatch, capsys, tool_name, command):
    assert call("PreToolUse", tool(kb, tool_name, command=command), monkeypatch, capsys) == (0, None, "")


@pytest.mark.parametrize("name, key, rel", [
    ("Write", "file_path", ".kblam/review-staging/source-challenge-0001.yaml"),
    ("Edit", "file_path", ".kblam/review-staging/source-challenge-0001.yaml"),
    ("NotebookEdit", "notebook_path", ".kblam/review-staging/x.ipynb"),
])
def test_a_file_tool_may_edit_the_review_staging_folder(kb, monkeypatch, capsys, name, key, rel):
    assert call("PreToolUse", tool(kb, name, **{key: str(kb.root / rel)}), monkeypatch, capsys) == (0, None, "")


@pytest.mark.parametrize("name, key, rel", [
    ("Write", "file_path", ".kblam/review-receipts/source-challenge-0001.json"),
    ("Edit", "file_path", ".kblam/review-receipts/source-challenge-0001.json"),
])
def test_a_write_into_the_review_receipts_is_denied(kb, monkeypatch, capsys, name, key, rel):
    for path in (str(kb.root / rel), rel):
        reason = denied(call("PreToolUse", tool(kb, name, **{key: path}), monkeypatch, capsys)[1])
        assert reason == f"kblam: {name} of {path} under .kblam/ denied. {STATE_TAIL}"


@pytest.mark.parametrize("tool_name, command", [
    ("Bash", "echo x > .kblam/review-receipts/source-challenge-0001.json"),
    ("Bash", "rm .kblam/review-receipts/source-challenge-0001.json"),
    ("Bash", "mv .kblam/review-receipts/source-challenge-0001.json /tmp/"),
    ("PowerShell", "Set-Content -Path .kblam/review-receipts/source-challenge-0001.json -Value x"),
    ("PowerShell", "Remove-Item .kblam/review-receipts/source-challenge-0001.json"),
])
def test_a_write_or_removal_in_the_review_receipts_is_denied(kb, monkeypatch, capsys, tool_name, command):
    reason = denied(call("PreToolUse", tool(kb, tool_name, command=command), monkeypatch, capsys)[1])
    assert " under .kblam/ denied. " in reason and reason.endswith(STATE_TAIL)


def test_a_command_hitting_several_roots_names_them_in_order(kb, monkeypatch, capsys):
    command = "echo x > findings/notes.md && rm -rf research-review && rm .kblam/tree.hash"
    reason = denied(call("PreToolUse", tool(kb, "Bash", command=command), monkeypatch, capsys)[1])

    assert reason.index("writes under findings/") < reason.index(f"under {REVIEW}/ denied")
    assert reason.index(f"under {REVIEW}/ denied") < reason.index("under .kblam/ denied")


# --- a configured root -----------------------------------------------------------------------------


def test_the_configured_root_is_guarded_under_its_own_name(custom, monkeypatch, capsys):
    path = f"{CUSTOM}/challenges/source-challenge-0001.yaml"
    reason = denied(call("PreToolUse", tool(custom, "Write", file_path=path), monkeypatch, capsys)[1])
    assert reason == f"kblam: Write of {path} under {CUSTOM}/ denied. {REVIEW_TAIL}"


def test_the_default_root_is_not_guarded_when_another_is_configured(custom, monkeypatch, capsys):
    assert call("PreToolUse", tool(custom, "Write", file_path="research-review/INDEX.md"),
                monkeypatch, capsys) == (0, None, "")


def test_removals_follow_the_configured_root(custom, monkeypatch, capsys):
    denied_reason = denied(call("PreToolUse", tool(custom, "Bash", command=f"rm -rf {CUSTOM}/tasks"),
                                monkeypatch, capsys)[1])
    assert denied_reason == (f"kblam: removing {CUSTOM}/tasks under {CUSTOM}/ denied. {REVIEW_TAIL}")
    assert call("PreToolUse", tool(custom, "Bash", command=f"rm {CUSTOM}/notes.md"),
                monkeypatch, capsys) == (0, None, "")
    assert call("PreToolUse", tool(custom, "Bash", command="rm research-review/challenges/source-challenge-0001.yaml"),
                monkeypatch, capsys) == (0, None, "")


# --- the fast path ---------------------------------------------------------------------------------


def test_pre_tool_use_on_a_review_path_imports_only_the_hook_code(kb):
    """SPEC §8: a PreToolUse call imports only the hook code, and validating a review path needs none
    of the validator, the decider client or the record modules."""
    banned = ("kblam.check", "kblam.cli", "kblam.decider", "kblam.k13", "kblam.k14", "kblam.k15", "kblam.records",
              "kblam.review", "kblam.review_stage", "kblam.review_write", "kblam.rules", "kblam.store",
              "kblam.treehash", "kblam.view")
    probe = ("import json, sys; from kblam.entry import main; code = main(['hook', 'PreToolUse']); "
             f"print(json.dumps([code, sorted(m for m in {banned!r} if m in sys.modules)]))")
    payload = json.dumps(tool(kb, "Write", file_path=str(kb.root / REVIEW / "challenges" / "source-challenge-0001.yaml")))
    done = subprocess.run([sys.executable, "-c", probe], input=payload, capture_output=True, text=True,
                          check=True, env={k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"})
    lines = done.stdout.strip().splitlines()

    assert json.loads(lines[-1]) == [0, []]
    assert json.loads(lines[0])["hookSpecificOutput"]["permissionDecision"] == "deny"


# --- Stop over the review root ---------------------------------------------------------------------


STOP_FIX = ("Fix each failure through kblam. A finding: kblam edit <id>, change the staged copy, kblam put it. "
            "A record: do what its failure line says (the kblam command it names, a restore from git, or leaving "
            "it and telling the user); or change a free field with kblam challenge edit or kblam task edit and "
            f"kblam put it. Never write under findings/ or {REVIEW}/ directly. Once the tree is clean, kblam "
            "validate --record accepts the change.")


def test_stop_blocks_on_a_record_changed_out_of_band(review_kb, monkeypatch, capsys):
    """The format-2 digest covers the review root (SPEC §5.2.6), so a hand-edited record reaches K13. The
    digest cannot tell which root changed, so with the review root folder present the reason names both,
    and its fix sentence covers records too (SPEC §8 item 3)."""
    review_kb.add("F-0001", "motor", E1)
    assert call("Stop", stop(review_kb), monkeypatch, capsys) == (0, None, "")  # the tree as kblam left it
    review_kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0009"))  # a hand edit

    code, answer, _ = call("Stop", stop(review_kb), monkeypatch, capsys)
    first, *failures, fix, pointer = blocked(answer).split("\n")

    assert code == 0
    assert first == (f"kblam: findings/ or {REVIEW}/ was changed outside kblam, and the knowledge base fails "
                     f"kblam validate:")
    assert failures == [f"K13 {REVIEW}/INDEX.md: INDEX.md is missing; run kblam review index",
                        f"K13 {REVIEW}/challenges/source-challenge-0001.yaml:2: id: 'source-challenge-0009' does not match the file name's "
                        f"ID (source-challenge-0001); git's last commit does not hold a file at {REVIEW}/challenges/"
                        f"source-challenge-0001.yaml, and records are never renamed, so leave it as it is and tell the user"]
    assert (fix, pointer) == (STOP_FIX, POINTER)


def test_the_free_field_route_the_fix_sentence_names_clears_the_block(review_kb, monkeypatch, capsys):
    """D49 for the fix sentence's free-field route: a free field of an installed source challenge changed
    by hand fails K13, Stop blocks, and kblam challenge edit, the fix in the staged copy, kblam put and
    kblam validate --record clear it: the next Stop is silent."""
    review_kb.add("F-0001", "motor", E1)
    review_kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", proposition=""))

    code, answer, _ = call("Stop", stop(review_kb), monkeypatch, capsys)
    assert code == 0
    assert any("proposition: required" in line for line in blocked(answer).split("\n"))
    assert blocked(answer).split("\n")[-2:] == [STOP_FIX, POINTER]

    edit = m.kblam(review_kb, "challenge", "edit", "source-challenge-0001")
    assert edit.code == 0 and edit.err == ""
    staged = Path(edit.out.strip())
    data = yaml_rt().load(staged.read_bytes().decode("utf-8"))
    data["proposition"] = "The printed byte equality follows from the printed byte values"
    staged.write_bytes(records.dump(data))

    assert m.put_ok(review_kb, staged).code == 0
    assert m.validate(review_kb, "--record").code == 0
    assert call("Stop", stop(review_kb), monkeypatch, capsys) == (0, None, "")


def test_stop_loop_guard_names_both_roots(review_kb, monkeypatch, capsys):
    """Continuing because of a block, with neither root changed since: the stop is let through with a note
    that names both roots and says what to do when the failures cannot be fixed through kblam."""
    review_kb.add("F-0001", "motor", E1)
    review_kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0009"))
    _first, *failures, _fix, _pointer = blocked(call("Stop", stop(review_kb), monkeypatch, capsys)[1]).split("\n")

    code, answer, _ = call("Stop", stop(review_kb, active=True), monkeypatch, capsys)

    assert code == 0 and "decision" not in answer
    assert answer["systemMessage"] == (
        f"kblam hook Stop: the knowledge base still fails kblam validate ({len(failures)} failure(s)), and "
        f"neither findings/ nor {REVIEW}/ changed since the last block, so the stop is not blocked again. If "
        f"you cannot fix the failures through kblam, leave findings/ and {REVIEW}/ as they are and tell the "
        f"user; allowed")


def test_stop_names_only_findings_while_there_is_no_review_root(review_kb, monkeypatch, capsys):
    """With no review root folder, only findings/ can have changed, and the block reason and the
    loop-guard note name only it."""
    review_kb.add("F-0001", "motor", E1)
    assert not (review_kb.root / REVIEW).exists()
    (review_kb.findings / "calibration" / "notes.md").write_text("scratch\n", encoding="utf-8")

    first, *failures, fix, pointer = blocked(call("Stop", stop(review_kb), monkeypatch, capsys)[1]).split("\n")
    assert first == "kblam: findings/ was changed outside kblam put, and the knowledge base fails kblam validate:"
    assert failures and all(line.startswith("K8 findings/calibration/notes.md") for line in failures)
    assert (fix, pointer) == ("Fix each failure through kblam (kblam edit <id>, change the staged copy, kblam put "
                              "it); never write under findings/ directly. Once the tree is clean, kblam validate "
                              "--record accepts the change.", POINTER)

    code, answer, _ = call("Stop", stop(review_kb, active=True), monkeypatch, capsys)
    assert code == 0 and answer["systemMessage"] == (
        f"kblam hook Stop: findings/ still fails kblam validate ({len(failures)} failure(s)) and findings/ is "
        f"unchanged since the last block, so the stop is not blocked again; allowed")


def test_stop_is_silent_while_a_format_2_tree_hash_matches_the_review_root(review_kb, monkeypatch, capsys):
    """A matching tree.hash stays on the fast path: the hash is kblam's record of the tree, and a
    later out-of-band change is what Stop validates (SPEC §5.2.4 decides this deliberately)."""
    review_kb.add("F-0001", "motor", E1)
    review_kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0009"))
    review_kb.reindex()                              # the tree as kblam would have left it

    assert call("Stop", stop(review_kb), monkeypatch, capsys) == (0, None, "")
    assert review_kb.fake.requests == []


# --- D49: the routes the fix sentence gives --------------------------------------------------------


@pytest.fixture
def git_review_kb(review_kb, monkeypatch):
    """review_kb as a git repository with the knowledge base committed and .kblam/ ignored, as `kblam init`
    leaves it: a record a hand edit broke can be restored from git, the route the fix sentence gives for a
    record failure whose line names no kblam command. System and global git config are ignored."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(review_kb.root.parent / "no-global-gitconfig"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(review_kb.root.parent))
    review_kb.write(".gitignore", ".kblam/\n")
    git(review_kb.root, "init", "-q")
    git(review_kb.root, "add", "-A")
    git(review_kb.root, "commit", "-q", "--no-verify", "-m", "the knowledge base")
    return review_kb


def blocked_parts(kb, monkeypatch, capsys) -> tuple[list[str], str, str]:
    """The failure lines, the fix sentence and the skill pointer of the block the Stop hook gives now."""
    _first, *failures, fix, pointer = blocked(call("Stop", stop(kb), monkeypatch, capsys)[1]).split("\n")
    return failures, fix, pointer


def record_edit(path: Path, **fields) -> None:
    """Change a record file's top-level fields by hand, as its author or an editor would, re-dumped as
    kblam dumps a record (a fixture edit: outside the CLI and outside any bracket)."""
    data = yaml_rt().load(path.read_bytes().decode("utf-8"))
    data.update(fields)
    path.write_bytes(records.dump(data))


def named_restore(text: str) -> str:
    """The `git restore …` command inside the K13 line for an id mismatch, as that line prints it."""
    match = re.search(r"\((git restore --source=HEAD --staged --worktree [^)]+)\)", text)
    assert match is not None, text
    return match.group(1)


# The step a K13 line names where git's last commit holds a copy of the record kblam reads as the record
# the file name gives (records.restore_step): the restore, then what restoring puts back and undoes.
UNDO = ("which puts back the file as git's last commit holds it and undoes any kblam put or decision made "
        "to it since; if one was, leave it as it is and tell the user instead")


def restore_step(path: str) -> str:
    """That step for `path`, as the line prints it."""
    return f"restore the record's file from git (git restore --source=HEAD --staged --worktree {path}), {UNDO}"


def test_the_fix_sentence_names_kblam_review_index_for_a_deleted_review_index(review_kb, monkeypatch, capsys):
    """D49 for the fix sentence's "do what its failure line says (the kblam command it names)": the review root's
    INDEX.md deleted out of band blocks the stop with a K13 line that names kblam review index; running
    that, then kblam validate --record, leaves the hook silent."""
    kb = review_kb
    kb.add("F-0001", "motor", E1)
    kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0001"))
    m.accept_tree(kb)                                    # fixture setup: the tree kblam left, plus INDEX.md
    assert call("Stop", stop(kb), monkeypatch, capsys) == (0, None, "")
    (kb.root / REVIEW / "INDEX.md").unlink()             # the hand edit the hook catches

    failures, fix, pointer = blocked_parts(kb, monkeypatch, capsys)

    assert failures == [f"K13 {REVIEW}/INDEX.md: INDEX.md is missing; run kblam review index"]
    assert (fix, pointer) == (STOP_FIX, POINTER)
    assert m.kblam(kb, "review", "index").code == 0      # the command the failure line names
    assert m.validate(kb, "--record").code == 0
    assert call("Stop", stop(kb), monkeypatch, capsys) == (0, None, "")


def test_the_fix_sentence_names_kblam_edit_and_put_for_a_hand_edited_finding(review_kb, monkeypatch, capsys):
    """D49 for the fix sentence's finding half: a hand edit leaving an installed finding with a label
    outside the vocabulary fails K1, and kblam edit, a change to the staged copy and kblam put is what
    fixes it; kblam validate --record then leaves the hook silent."""
    kb = review_kb
    kb.add("F-0001", "motor", E1)
    kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0001"))
    m.accept_tree(kb)                                    # the tree kblam left, review root included
    kb.write("findings/calibration/F-0001-motor.md",
             finding_text("F-0001", E1).replace("label: observed", "label: bogus"))

    failures, fix, pointer = blocked_parts(kb, monkeypatch, capsys)

    assert any(line.startswith("K1 findings/calibration/F-0001-motor.md")
               and "label 'bogus' is not in the vocabulary" in line for line in failures), failures
    assert (fix, pointer) == (STOP_FIX, POINTER)

    staged = Path(m.kblam(kb, "edit", "F-0001").out.strip())
    staged.write_bytes(finding_text("F-0001", E1).encode())   # the change to the staged copy
    assert m.kblam(kb, "put", str(staged)).code == 0
    assert m.validate(kb, "--record").code == 0
    assert call("Stop", stop(kb), monkeypatch, capsys) == (0, None, "")


def test_the_fix_sentence_names_a_restore_from_git_for_a_record_line_that_names_no_command(
        git_review_kb, monkeypatch, capsys):
    """D49 for a K13 record line that names no kblam command, the id/file-name mismatch: git's last
    commit holds the record's file at its path, so the line names the git restore that puts the recorded
    `id` back, and the PreToolUse hook allows that command. The hand edit is `git add`ed first: the
    restore names HEAD for the index and the worktree, so the staged hand edit is put back too (a plain
    `git restore` would leave it). kblam challenge edit will not even stage a copy while the installed
    `id` is the bad one (the ID is not a free field, so put could never accept that copy): it names the
    check that fixes the file instead, so the restore is the way back to editing. After it, a fresh edit
    and put work, and kblam validate --record leaves the hook silent."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0001"))
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the record as it was")
    kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0009"))   # the hand edit
    git(kb.root, "add", "-A")                            # an agent stages the hand edit before restoring

    failures, fix, pointer = blocked_parts(kb, monkeypatch, capsys)

    restore = f"git restore --source=HEAD --staged --worktree {REVIEW}/challenges/source-challenge-0001.yaml"
    assert failures == [f"K13 {REVIEW}/challenges/source-challenge-0001.yaml:2: id: 'source-challenge-0009' does not match the file "
                        f"name's ID (source-challenge-0001); {restore_step(f'{REVIEW}/challenges/source-challenge-0001.yaml')}"]
    assert (fix, pointer) == (STOP_FIX, POINTER)

    # the command the line names, run by an agent: the hook allows it, and it is what puts the ID back
    assert call("PreToolUse", tool(kb, "Bash", command=restore), monkeypatch, capsys) == (0, None, "")

    # the free-field route the fix sentence names cannot fix this line: the edit command refuses the bad
    # installed `id` outright, staging nothing, rather than hand over a copy put could only refuse
    refused = m.kblam(kb, "challenge", "edit", "source-challenge-0001")
    assert (refused.code, refused.out) == (1, "")
    assert refused.err == (f"kblam challenge edit: the installed record {REVIEW}/challenges/source-challenge-0001.yaml "
                           f"has id 'source-challenge-0009', but its file name's ID is source-challenge-0001, so kblam will not stage a "
                           f"copy of it. Run kblam validate and do what its line for {REVIEW}/challenges/"
                           f"source-challenge-0001.yaml says; once it is fixed, run kblam challenge edit source-challenge-0001 again\n")
    assert not (kb.root / ".kblam/review-staging/source-challenge-0001.yaml").exists()

    git(kb.root, *restore.split()[1:])                   # the restore the line names, as it prints
    assert "id: source-challenge-0001" in (kb.root / f"{REVIEW}/challenges/source-challenge-0001.yaml").read_text(encoding="utf-8")
    assert subprocess.run(["git", "-C", str(kb.root), "diff", "--cached", "--quiet"],
                          capture_output=True).returncode == 0   # the staged hand edit is gone too

    staged = Path(m.kblam(kb, "challenge", "edit", "source-challenge-0001").out.strip())   # the edit command again
    record_edit(staged, proposition="The printed byte equality follows from the printed byte values, "
                                    "restated")                              # a free-field change
    assert m.put_ok(kb, staged).code == 0
    assert m.validate(kb, "--record").code == 0
    assert call("Stop", stop(kb), monkeypatch, capsys) == (0, None, "")


def test_the_id_mismatch_of_a_renamed_record_names_no_step_an_agent_may_run(
        git_review_kb, monkeypatch, capsys):
    """D49 for the same line where git's last commit holds no file at the record's path (a hand rename):
    no command an agent may run puts the record back under the name its ID gives. The PreToolUse hook
    denies `mv` of a record file (it removes one and writes under the review root), and `git mv` cannot
    move a file git never held, so the line says to leave it as it is and tell the user; the renamed file
    stays as it is."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0001"))
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the record as it was")
    renamed = f"{REVIEW}/challenges/source-challenge-0002.yaml"                  # fixture edit: a rename, in place
    (kb.root / f"{REVIEW}/challenges/source-challenge-0001.yaml").rename(kb.root / renamed)

    failures, fix, pointer = blocked_parts(kb, monkeypatch, capsys)

    assert (f"K13 {renamed}:2: id: 'source-challenge-0001' does not match the file name's ID (source-challenge-0002); git's last "
            f"commit does not hold a file at {renamed}, and records are never renamed, so leave it as it "
            f"is and tell the user") in failures
    assert (fix, pointer) == (STOP_FIX, POINTER)

    # the rename an agent would run: the hook denies it (a record file's removal, a review-root write)
    rename = f"mv {renamed} {REVIEW}/challenges/source-challenge-0001.yaml"
    assert denied(call("PreToolUse", tool(kb, "Bash", command=rename), monkeypatch, capsys)[1])

    # and git cannot move a file it never held: the path stays untracked and the file stays where it is
    assert subprocess.run(["git", "-C", str(kb.root), "mv", renamed, f"{REVIEW}/challenges/source-challenge-0001.yaml"],
                          capture_output=True).returncode != 0
    assert (kb.root / renamed).is_file()
    assert not (kb.root / f"{REVIEW}/challenges/source-challenge-0001.yaml").exists()


def test_the_id_mismatch_of_a_record_git_added_but_never_committed_names_no_restore(
        git_review_kb, monkeypatch, capsys):
    """D49: the restore the line names reads HEAD, so it is named only where HEAD holds the file. A record
    kblam put and someone `git add`ed, with no commit (a commit the pre-commit hook refused, say), then
    hand-edited: git's last commit does not hold it, so the line says to leave it as it is and tell the
    user. The restore would delete it from the index and the worktree, and no commit could bring it back.
    The record file is still there afterwards, and the line names no git restore."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0001"))
    m.accept_tree(kb)
    git(kb.root, "add", "-A")                       # the record is in the index; no commit holds it
    kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0009"))   # the hand edit

    failures, fix, pointer = blocked_parts(kb, monkeypatch, capsys)

    assert (f"K13 {REVIEW}/challenges/source-challenge-0001.yaml:2: id: 'source-challenge-0009' does not match the file name's ID "
            f"(source-challenge-0001); git's last commit does not hold a file at {REVIEW}/challenges/source-challenge-0001.yaml, and "
            f"records are never renamed, so leave it as it is and tell the user") in failures
    assert (fix, pointer) == (STOP_FIX, POINTER)
    assert not any("git restore" in line for line in failures)    # the command that would delete it
    assert (kb.root / f"{REVIEW}/challenges/source-challenge-0001.yaml").is_file()   # so the record is still there


def test_the_id_mismatch_under_an_unborn_head_names_no_restore(review_kb, monkeypatch, capsys):
    """D49 for the same line in a repository with no commit yet (a KB initialized but never committed):
    the record `git add`ed and hand-edited. There is no HEAD for `git restore --source=HEAD` to read, so
    the line says to leave it as it is and tell the user; the record file is still there afterwards."""
    kb = review_kb
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(kb.root.parent / "no-global-gitconfig"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(kb.root.parent))
    kb.write(".gitignore", ".kblam/\n")
    git(kb.root, "init", "-q")                      # no commit: HEAD is unborn
    kb.add("F-0001", "motor", E1)
    kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0001"))
    m.accept_tree(kb)
    git(kb.root, "add", "-A")                       # the record is in the index; HEAD holds nothing
    kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0009"))   # the hand edit

    failures, fix, pointer = blocked_parts(kb, monkeypatch, capsys)

    assert (f"K13 {REVIEW}/challenges/source-challenge-0001.yaml:2: id: 'source-challenge-0009' does not match the file name's ID "
            f"(source-challenge-0001); git's last commit does not hold a file at {REVIEW}/challenges/source-challenge-0001.yaml, and "
            f"records are never renamed, so leave it as it is and tell the user") in failures
    assert (fix, pointer) == (STOP_FIX, POINTER)
    assert not any("git restore" in line for line in failures)
    assert (kb.root / f"{REVIEW}/challenges/source-challenge-0001.yaml").is_file()


@pytest.mark.parametrize("commit", [False, True], ids=["in the index only", "committed"])
def test_a_staged_id_changed_by_hand_names_setting_it_back(git_review_kb, commit):
    """D49 for put's id refusal where the installed record is sound: only the staged file's `id` was
    changed by hand, so setting the file-name ID back in it is the whole fix, and the refusal names that
    step. The line is chosen by reading the installed record, never by git state: a record that is only
    `git add`ed (a restore from HEAD would delete it) and a committed one give the same line, with no
    restore in it. The installed record file is unchanged, and the step the refusal names is run: put
    then exits 0."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0001"))
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    if commit:
        git(kb.root, "commit", "-q", "--no-verify", "-m", "the record as it was")
    before = (kb.root / f"{REVIEW}/challenges/source-challenge-0001.yaml").read_bytes()

    staged = Path(m.kblam(kb, "challenge", "edit", "source-challenge-0001").out.strip())
    record_edit(staged, id="source-challenge-0009")                    # the hand edit: the staged ID alone

    refused = m.kblam(kb, "put", str(staged))

    assert (refused.code, refused.out) == (1, "")
    assert refused.err == (f"kblam put: .kblam/review-staging/source-challenge-0001.yaml: id is 'source-challenge-0009', but the file "
                           f"name's ID is source-challenge-0001; the ID never changes. Set id back to source-challenge-0001 in "
                           f".kblam/review-staging/source-challenge-0001.yaml and put it again. {POINTER}\n")
    assert "git restore" not in refused.err
    assert (kb.root / f"{REVIEW}/challenges/source-challenge-0001.yaml").read_bytes() == before

    record_edit(staged, id="source-challenge-0001")                    # the step the refusal names, run
    assert m.put_ok(kb, staged).code == 0


@pytest.mark.parametrize("damage", ["the id line removed", "the id blanked"])
def test_a_staged_id_that_is_missing_or_blank_names_setting_it_back(git_review_kb, damage):
    """D49 for put's id refusal where the STAGED copy's own `id` is gone (a hand edit that deleted the
    line or emptied it): the refusal names the staged file as having no id — never Python's None — and
    keeps the step the installed record chooses, which for a sound installed record is setting the
    file-name ID back in the staged copy. Running that step (adding the line back) puts the copy."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    path = f"{REVIEW}/challenges/source-challenge-0001.yaml"
    kb.write(path, record_text("source-challenge", "source-challenge-0001"))
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the record as it was")
    before = (kb.root / path).read_bytes()

    staged = Path(m.kblam(kb, "challenge", "edit", "source-challenge-0001").out.strip())
    staged.write_bytes(_unreadable("source-challenge", "source-challenge-0001", damage).encode("utf-8"))   # the staged hand edit

    refused = m.kblam(kb, "put", str(staged))

    assert (refused.code, refused.out) == (1, "")
    assert refused.err == (f"kblam put: .kblam/review-staging/source-challenge-0001.yaml: the staged file has no id, "
                           f"but the file name's ID is source-challenge-0001; the ID never changes. Set id back to "
                           f"source-challenge-0001 in .kblam/review-staging/source-challenge-0001.yaml and put it again. {POINTER}\n")
    assert "None" not in refused.err
    assert (kb.root / path).read_bytes() == before

    record_edit(staged, id="source-challenge-0001")                    # the step the refusal names, run
    assert m.put_ok(kb, staged).code == 0


def test_a_staged_id_and_an_installed_id_both_changed_by_hand_name_deleting_the_staged_copy(
        git_review_kb):
    """D49 for put's id refusal where the installed record's `id` was hand-edited too (a copy staged
    before the hand edit, or staged by hand): setting the staged `id` back would only meet put's next
    refusal ("id is not a free field"), so the refusal names the real way out — delete the staged copy
    that would carry the bad ID, run kblam validate and do what its line for the installed file says.
    Following it, a fresh edit and put work and kblam validate --record is clean."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0001"))
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the record as it was")

    staged = Path(m.kblam(kb, "challenge", "edit", "source-challenge-0001").out.strip())  # staged while it was sound
    record_edit(staged, id="source-challenge-0009")                                      # the staged hand edit
    kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0008"))   # the installed one

    refused = m.kblam(kb, "put", str(staged))

    assert (refused.code, refused.out) == (1, "")
    assert refused.err == (f"kblam put: .kblam/review-staging/source-challenge-0001.yaml: id is 'source-challenge-0009', but the file "
                           f"name's ID is source-challenge-0001; the ID never changes, and the installed record "
                           f"{REVIEW}/challenges/source-challenge-0001.yaml does not read as source-challenge-0001 either: it has id "
                           f"'source-challenge-0008'. Delete .kblam/review-staging/source-challenge-0001.yaml, run kblam validate and "
                           f"do what its line for {REVIEW}/challenges/source-challenge-0001.yaml says. {POINTER}\n")

    staged.unlink()                                      # the step it names: delete the staged copy
    restore = named_restore(m.validate(kb).out)          # and run the restore its line prints
    git(kb.root, *restore.split()[1:])

    fresh = Path(m.kblam(kb, "challenge", "edit", "source-challenge-0001").out.strip())   # a fresh edit
    record_edit(fresh, proposition="The printed byte equality follows from the printed byte values, "
                                   "restated")                              # a free-field change
    assert m.put_ok(kb, fresh).code == 0
    assert m.validate(kb, "--record").code == 0


def test_a_broken_installed_file_still_names_deleting_the_staged_copy(git_review_kb):
    """D49 for put's id refusal where the installed file cannot be read as a record at all (hand-damaged
    YAML, say): its own `id` cannot be named, so the refusal takes the same delete-and-check step, without
    the "has id … too" clause. The step is run to the end: the staged copy goes, the restore kblam
    validate's line for the file prints puts the recorded bytes back, and then the edit command and a
    put with a free-field change succeed."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", record_text("source-challenge", "source-challenge-0001"))
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the record as it was")

    staged = Path(m.kblam(kb, "challenge", "edit", "source-challenge-0001").out.strip())
    record_edit(staged, id="source-challenge-0009")                    # the hand edit: the staged ID
    kb.write(f"{REVIEW}/challenges/source-challenge-0001.yaml", "id: [unterminated\n")   # the broken installed file

    refused = m.kblam(kb, "put", str(staged))

    assert (refused.code, refused.out) == (1, "")
    assert refused.err == (f"kblam put: .kblam/review-staging/source-challenge-0001.yaml: id is 'source-challenge-0009', but the file "
                           f"name's ID is source-challenge-0001; the ID never changes, and the installed record "
                           f"{REVIEW}/challenges/source-challenge-0001.yaml does not read as source-challenge-0001 either. Delete "
                           f".kblam/review-staging/source-challenge-0001.yaml, run kblam validate and do what its line "
                           f"for {REVIEW}/challenges/source-challenge-0001.yaml says. {POINTER}\n")

    staged.unlink()                                      # the step it names: delete the staged copy
    restore = named_restore(m.validate(kb).out)          # and run the restore its line prints
    git(kb.root, *restore.split()[1:])

    fresh = Path(m.kblam(kb, "challenge", "edit", "source-challenge-0001").out.strip())
    record_edit(fresh, proposition="The printed byte equality follows from the printed byte values, "
                                   "restated")          # a free-field change
    assert m.put_ok(kb, fresh).code == 0
    assert m.validate(kb, "--record").code == 0


@pytest.mark.parametrize("kind, rec_id, word, folder", [
    ("source-challenge", "source-challenge-0001", "challenge", "challenges"),
    ("claim-task", "claim-task-0001", "task", "tasks"),
])
def test_either_edit_command_refuses_an_index_only_record_and_leaves_it_alone(
        git_review_kb, kind, rec_id, word, folder):
    """D49 for the same refusal where git's last commit holds no file at the record's path: the record was
    `git add`ed and never committed, so kblam validate's line says to leave it as it is and tell the user
    (the restore would delete it). Both edit commands — kblam challenge edit and kblam task edit, so this
    is not source-challenge-only — refuse the same way, staging nothing, and the record file is
    byte-identical
    afterwards."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the knowledge base")
    path = f"{REVIEW}/{folder}/{rec_id}.yaml"
    kb.write(path, record_text(kind, rec_id))
    git(kb.root, "add", "-A")                       # the record is in the index; no commit holds it
    kb.write(path, record_text(kind, rec_id.replace("0001", "0009")))   # the hand edit
    before = (kb.root / path).read_bytes()

    refused = m.kblam(kb, word, "edit", rec_id)

    assert (refused.code, refused.out) == (1, "")
    assert refused.err == (f"kblam {word} edit: the installed record {path} has id "
                           f"{rec_id.replace('0001', '0009')!r}, but its file name's ID is {rec_id}, so "
                           f"kblam will not stage a copy of it. Run kblam validate and do what its line "
                           f"for {path} says; once it is fixed, run kblam {word} edit {rec_id} again\n")
    assert not (kb.root / f".kblam/review-staging/{rec_id}.yaml").exists()
    assert (kb.root / path).read_bytes() == before

    out = m.validate(kb).out
    assert (f"K13 {path}:2: id: '{rec_id.replace('0001', '0009')}' does not match the file name's ID "
            f"({rec_id}); git's last commit does not hold a file at {path}, and records are never "
            f"renamed, so leave it as it is and tell the user") in out


# --- D49: the three ways an installed record file is damaged by hand --------------------------------
#
# An installed record is kblam's file: the hooks deny editing it (test_hook_review's file-tool group), so
# damage to one comes from an editor or a checkout outside kblam. Three of those damage the file so that
# kblam cannot read it as the record its ID and file name give: the `id` key removed, its value blanked,
# or the file no longer valid YAML. `kblam validate`'s line for each ends with the step §5.2.2's `id` row
# gives (git's last commit holds the file -> the restore; otherwise leave it and tell the user), and the
# line's step is run here (D49).


def _unreadable(kind: str, rec_id: str, damage: str) -> str:
    """A record's bytes as a hand edit left them, in one of the three damages named below."""
    if damage == "the id line removed":
        return record_text(kind, rec_id, id=DROP)
    if damage == "the id blanked":
        return record_text(kind, rec_id, id=None)
    return "schema: 1\nid: [unterminated\n"           # not valid YAML


DAMAGED = [
    # the damage, and the diagnostic the K13 line for the file opens with (the rule's own words)
    ("the id line removed", f"{REVIEW}/challenges/source-challenge-0001.yaml: missing key 'id'"),
    ("the id blanked", f"{REVIEW}/challenges/source-challenge-0001.yaml:2: id: required"),
    ("broken YAML", f"{REVIEW}/challenges/source-challenge-0001.yaml: not valid YAML:"),
]


@pytest.mark.parametrize("damage, head", DAMAGED)
def test_damage_to_a_committed_record_names_a_restore_an_agent_can_run(
        git_review_kb, monkeypatch, capsys, damage, head):
    """D49: git's last commit holds the record's file, so each damage's K13 line ends with the git
    restore that puts the recorded bytes back. The command is copied from the line, the PreToolUse hook
    allows it, and running it makes the record editable again: a fresh edit, a free-field change and put
    exit 0, kblam validate --record is clean, and the next Stop is silent."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    path = f"{REVIEW}/challenges/source-challenge-0001.yaml"
    sound = record_text("source-challenge", "source-challenge-0001")
    kb.write(path, sound)
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the record as it was")

    kb.write(path, _unreadable("source-challenge", "source-challenge-0001", damage))          # the hand damage

    failures, fix, pointer = blocked_parts(kb, monkeypatch, capsys)
    line = next(line for line in failures if line.startswith(f"K13 {path}:"))
    restore = f"git restore --source=HEAD --staged --worktree {path}"

    assert (fix, pointer) == (STOP_FIX, POINTER)
    assert line.startswith(f"K13 {head}")
    assert line.endswith(f"; {restore_step(path)}")
    assert named_restore(line) == restore

    assert call("PreToolUse", tool(kb, "Bash", command=restore), monkeypatch, capsys) == (0, None, "")
    git(kb.root, *restore.split()[1:])                            # the command the line prints, run
    assert (kb.root / path).read_text(encoding="utf-8") == sound

    staged = Path(m.kblam(kb, "challenge", "edit", "source-challenge-0001").out.strip())
    record_edit(staged, proposition="The printed byte equality follows from the printed byte values, "
                                    "restated")                    # a free-field change
    assert m.put_ok(kb, staged).code == 0
    assert m.validate(kb, "--record").code == 0
    assert call("Stop", stop(kb), monkeypatch, capsys) == (0, None, "")


@pytest.mark.parametrize("damage, head", DAMAGED)
def test_damage_to_an_index_only_record_names_no_restore(
        git_review_kb, monkeypatch, capsys, damage, head):
    """D49 for the same three damages where git's last commit holds no file at the record's path: the
    record was written by hand and `git add`ed, never committed, so the restore would delete it. The line
    says to leave it as it is and tell the user, names no git command, and the damaged file stays
    byte-identical."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the knowledge base")
    path = f"{REVIEW}/challenges/source-challenge-0001.yaml"
    kb.write(path, record_text("source-challenge", "source-challenge-0001"))
    git(kb.root, "add", "-A")                                     # the record is in the index; no commit holds it
    kb.write(path, _unreadable("source-challenge", "source-challenge-0001", damage))
    before = (kb.root / path).read_bytes()

    failures, fix, pointer = blocked_parts(kb, monkeypatch, capsys)
    line = next(line for line in failures if line.startswith(f"K13 {path}:"))

    assert (fix, pointer) == (STOP_FIX, POINTER)
    assert line.startswith(f"K13 {head}")
    assert line.endswith(f"; git's last commit does not hold a file at {path}, so leave it as it is and "
                         f"tell the user")
    assert "git restore" not in line
    assert (kb.root / path).read_bytes() == before                # the file is left as it is


@pytest.mark.parametrize("damage", ["the id line removed", "the id blanked"])
def test_a_staged_id_and_an_installed_id_with_no_id_name_deleting_the_staged_copy(
        git_review_kb, damage):
    """D49 for put's id refusal where the installed record's own `id` was removed or blanked by hand: the
    refusal says the installed record has no id (never Python's None) and names the same way out as for an
    installed id that differs. Following it — delete the staged copy, run the restore kblam validate's
    line prints — a fresh edit and put with a free-field change succeed."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    path = f"{REVIEW}/challenges/source-challenge-0001.yaml"
    kb.write(path, record_text("source-challenge", "source-challenge-0001"))
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the record as it was")

    staged = Path(m.kblam(kb, "challenge", "edit", "source-challenge-0001").out.strip())  # staged while it was sound
    record_edit(staged, id="source-challenge-0009")                                      # the staged hand edit
    kb.write(path, _unreadable("source-challenge", "source-challenge-0001", damage))                   # the installed one, damaged

    refused = m.kblam(kb, "put", str(staged))

    assert (refused.code, refused.out) == (1, "")
    assert refused.err == (f"kblam put: .kblam/review-staging/source-challenge-0001.yaml: id is 'source-challenge-0009', but the file "
                           f"name's ID is source-challenge-0001; the ID never changes, and the installed record {path} "
                           f"does not read as source-challenge-0001 either: it has no id. Delete "
                           f".kblam/review-staging/source-challenge-0001.yaml, run kblam validate and do what its line "
                           f"for {path} says. {POINTER}\n")

    staged.unlink()                                      # the step it names: delete the staged copy
    restore = named_restore(m.validate(kb).out)          # and run the restore its line prints
    git(kb.root, *restore.split()[1:])

    fresh = Path(m.kblam(kb, "challenge", "edit", "source-challenge-0001").out.strip())   # a fresh edit
    record_edit(fresh, proposition="The printed byte equality follows from the printed byte values, "
                                   "restated")                              # a free-field change
    assert m.put_ok(kb, fresh).code == 0
    assert m.validate(kb, "--record").code == 0


@pytest.mark.parametrize("kind, rec_id, word, folder", [
    ("source-challenge", "source-challenge-0001", "challenge", "challenges"),
    ("claim-task", "claim-task-0001", "task", "tasks"),
])
def test_either_edit_command_refuses_an_installed_record_with_no_id(
        git_review_kb, kind, rec_id, word, folder):
    """D49 for the same refusal where the installed record's `id` key was removed by hand: the refusal
    names the record as having no id (never Python's None), the check that fixes the file and the command
    to run again once it is fixed. Following it, the restore kblam validate's line prints puts the
    recorded bytes back and the edit command stages the copy."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    path = f"{REVIEW}/{folder}/{rec_id}.yaml"
    kb.write(path, record_text(kind, rec_id))
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the record as it was")
    kb.write(path, record_text(kind, rec_id, id=DROP))            # the hand damage: no id
    before = (kb.root / path).read_bytes()

    refused = m.kblam(kb, word, "edit", rec_id)

    assert (refused.code, refused.out) == (1, "")
    assert refused.err == (f"kblam {word} edit: the installed record {path} has no id, but its file "
                           f"name's ID is {rec_id}, so kblam will not stage a copy of it. Run kblam "
                           f"validate and do what its line for {path} says; once it is fixed, run kblam "
                           f"{word} edit {rec_id} again\n")
    assert not (kb.root / f".kblam/review-staging/{rec_id}.yaml").exists()
    assert (kb.root / path).read_bytes() == before

    restore = named_restore(m.validate(kb).out)                   # the step the refusal leads to
    git(kb.root, *restore.split()[1:])
    assert m.kblam(kb, word, "edit", rec_id).code == 0            # the command it says to run again


# --- R3e 1b: when the restore is offered, and the steps a duplicate ID names -------------------------


def test_the_restore_step_says_that_it_undoes_a_write_made_since_git(git_review_kb, monkeypatch, capsys):
    """D49 for the clause the restore step now carries (NIT-1): a kblam decision written after git's last
    commit is not in that commit, and the restore puts the committed bytes back over it, so the step says
    what it undoes. The probe runs the step as printed: the record comes back as the commit holds it, and
    the decision is gone."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    path = f"{REVIEW}/challenges/source-challenge-0001.yaml"
    sound = record_text("source-challenge", "source-challenge-0001")
    kb.write(path, sound)
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the record as it was")

    decided = m.decide(kb, "source-challenge-0001", "rejected", by="reviewer-b",
                       reason="The printed byte values do not support the claim.")
    assert decided.code == 0, decided.out + decided.err
    assert b"rejected" in (kb.root / path).read_bytes()      # a kblam write the commit does not hold

    kb.write(path, record_text("source-challenge", "source-challenge-0001", id=DROP))    # the hand damage: no id

    failures, fix, pointer = blocked_parts(kb, monkeypatch, capsys)
    line = next(line for line in failures if line.startswith(f"K13 {path}:"))

    assert (fix, pointer) == (STOP_FIX, POINTER)
    assert line.endswith(f"; {restore_step(path)}")
    restore = named_restore(line)
    assert restore == f"git restore --source=HEAD --staged --worktree {path}"

    git(kb.root, *restore.split()[1:])                       # the step as printed, run
    assert (kb.root / path).read_text(encoding="utf-8") == sound   # the commit's bytes: the decision gone
    assert b"rejected" not in (kb.root / path).read_bytes()

    assert m.kblam(kb, "review", "index").code == 0          # the index the decision rewrote
    assert m.validate(kb, "--record").code == 0


def test_a_commit_that_holds_the_damage_names_no_restore(git_review_kb, monkeypatch, capsys):
    """D49 for NIT-2: where git's last commit holds the damaged bytes themselves, the restore would put
    the same bytes back and the same line would print again. The step says to leave the file alone
    instead, names no git command, and the file stays byte-identical."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    path = f"{REVIEW}/challenges/source-challenge-0001.yaml"
    kb.write(path, record_text("source-challenge", "source-challenge-0001"))
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the record as it was")

    kb.write(path, record_text("source-challenge", "source-challenge-0001", id=DROP))    # the hand damage: no id
    git(kb.root, "add", "-A")                                # and it is committed as the damage
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the damage, committed")
    before = (kb.root / path).read_bytes()

    failures, fix, pointer = blocked_parts(kb, monkeypatch, capsys)
    line = next(line for line in failures if line.startswith(f"K13 {path}:"))

    assert (fix, pointer) == (STOP_FIX, POINTER)
    assert line.endswith(f"; git's last commit does not hold a file at {path}, so leave it as it is and "
                         f"tell the user")
    assert "git restore" not in line
    assert (kb.root / path).read_bytes() == before


def test_a_committed_stray_file_names_no_restore(git_review_kb, monkeypatch, capsys):
    """D49 for NIT-2 where the committed stray is not a record at all: broken YAML in a file no kind's
    folder holds gets the bare parse error, and the layout check's own line names the step (delete it)."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the knowledge base")
    path = f"{REVIEW}/challenges/notes.yaml"
    kb.write(path, "a: [unterminated\n")                     # a stray file, broken YAML
    git(kb.root, "add", "-f", path)                          # committed, and never a record
    git(kb.root, "commit", "-q", "--no-verify", "-m", "a stray file")
    before = (kb.root / path).read_bytes()

    failures, _fix, _pointer = blocked_parts(kb, monkeypatch, capsys)
    lines = [line for line in failures if line.startswith(f"K13 {path}:")]
    parse = next(line for line in lines if "not valid YAML" in line)
    layout = next(line for line in lines if line not in (parse,))

    assert len(lines) == 2, lines                            # the parse error, and the layout line
    assert parse.endswith(": not valid YAML: expected ',' or ']', but got '<stream end>'")
    assert "git restore" not in parse and "leave it as it is" not in parse
    assert layout.endswith("then delete this file")
    assert (kb.root / path).read_bytes() == before


def test_a_stray_that_names_a_kind_names_the_delete_the_hook_allows(review_kb, monkeypatch, capsys):
    """D49 for N6: a file whose name begins with a kind but is no record (no 4+ digit ID) is a stray, so
    K13's layout line says to delete it, and the hook allows that very removal: only a name that is a
    record (or a glob that could name one) is denied."""
    path = f"{REVIEW}/challenges/source-challenge-draft.yaml"
    review_kb.write(path, "draft: not a record\n")

    failures, _fix, _pointer = blocked_parts(review_kb, monkeypatch, capsys)
    layout = next(line for line in failures if line.startswith(f"K13 {path}:"))
    assert layout.endswith("or kblam use review, then delete this file")
    assert call("PreToolUse", tool(review_kb, "Bash", command=f"rm {path}"), monkeypatch, capsys) == (0, None, "")
    record = f"{REVIEW}/challenges/source-challenge-0001.yaml"
    assert denied(call("PreToolUse", tool(review_kb, "Bash", command=f"rm {record}"), monkeypatch, capsys)[1])


def test_a_misfiled_record_keeps_its_parse_error_bare(git_review_kb, monkeypatch, capsys):
    """D49 for NIT-3 at the validator's level: a record under the wrong kind's folder gets no restore, and
    the layout line names the step that fits it (restage it, since no receipt exists for that ID)."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the knowledge base")
    path = f"{REVIEW}/challenges/claim-task-0001.yaml"               # a task record under challenges/
    kb.write(path, "schema: 1\nid: [unterminated\n")
    before = (kb.root / path).read_bytes()

    failures, _fix, _pointer = blocked_parts(kb, monkeypatch, capsys)
    lines = [line for line in failures if line.startswith(f"K13 {path}:")]
    parse = next(line for line in lines if "not valid YAML" in line)
    layout = next(line for line in lines if line not in (parse,))

    assert len(lines) == 2, lines
    assert parse.endswith(": not valid YAML: expected ',' or ']', but got '<stream end>'")
    assert "git restore" not in parse and "leave it as it is" not in parse
    assert "restage it with kblam challenge new, kblam task new or kblam use review" in layout
    assert (kb.root / path).read_bytes() == before


def test_a_duplicate_id_names_the_restore_of_the_file_that_causes_it(git_review_kb, monkeypatch, capsys):
    """D49 for the duplicate-ID line (R3e 1b): the file whose own bytes no longer read as the record its
    file name gives is the one kblam will not accept, and git's last commit holds a copy kblam reads as
    that record, so the line names its restore. Run as printed, the false claim is gone and the tree is
    clean again."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    first, second = f"{REVIEW}/challenges/source-challenge-0001.yaml", f"{REVIEW}/challenges/source-challenge-0002.yaml"
    kb.write(first, record_text("source-challenge", "source-challenge-0001"))
    kb.write(second, record_text("source-challenge", "source-challenge-0002"))
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "two records")
    kb.write(second, record_text("source-challenge", "source-challenge-0002", id="source-challenge-0001"))   # the hand edit: source-challenge-0001 claims source-challenge-0001

    failures, fix, pointer = blocked_parts(kb, monkeypatch, capsys)
    line = next(line for line in failures if "claimed by more than one record file" in line
                and line.startswith(f"K13 {second}:"))

    assert line.endswith(f"the ID source-challenge-0001 is claimed by more than one record file ({first}, {second}); "
                         f"each ID names one record, and records are never renamed. Restore the record's "
                         f"file from git (git restore --source=HEAD --staged --worktree {second}), which "
                         f"puts back the file as git's last commit holds it and undoes any kblam put or "
                         f"decision made to it since; if one was, leave it as it is and tell the user "
                         f"instead")

    git(kb.root, *named_restore(line).split()[1:])           # the step as printed, run
    assert (kb.root / second).read_text(encoding="utf-8") == record_text("source-challenge", "source-challenge-0002")
    assert m.validate(kb, "--record").code == 0


def test_a_hand_copied_duplicate_id_names_no_restore(git_review_kb, monkeypatch, capsys):
    """D49 for the duplicate-ID line where the copy was never committed: no restore can put it back
    (git never held the copy, and kblam never renames a record), so the step says to leave the file as it
    is and tell the user, and the copy stays byte-identical."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    path = f"{REVIEW}/challenges/source-challenge-0001.yaml"
    kb.write(path, record_text("source-challenge", "source-challenge-0001"))
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the record as it was")
    copy = f"{REVIEW}/challenges/source-challenge-0002.yaml"
    kb.write(copy, record_text("source-challenge", "source-challenge-0001"))             # a hand copy, never committed
    before = (kb.root / copy).read_bytes()

    failures, fix, pointer = blocked_parts(kb, monkeypatch, capsys)
    line = next(line for line in failures if "claimed by more than one record file" in line
                and line.startswith(f"K13 {copy}:"))

    assert (fix, pointer) == (STOP_FIX, POINTER)
    assert line.endswith(f"the ID source-challenge-0001 is claimed by more than one record file ({path}, {copy}); each "
                         f"ID names one record, and records are never renamed. Git's last commit does not "
                         f"hold a file at {copy}, so leave it as it is and tell the user")
    assert "git restore" not in line
    assert (kb.root / copy).read_bytes() == before


def test_a_duplicate_id_that_no_restore_can_fix_names_no_command(git_review_kb, monkeypatch, capsys):
    """D49 for the duplicate-ID line where both files read as the records their names give (a hand copy
    beside the record it copies, in another kind's folder): putting back either one changes nothing, so
    the step names the files it concerns, names no command, and says to leave them and tell the user."""
    kb = git_review_kb
    kb.add("F-0001", "motor", E1)
    path = f"{REVIEW}/challenges/source-challenge-0001.yaml"
    sound = record_text("source-challenge", "source-challenge-0001")
    kb.write(path, sound)
    m.accept_tree(kb)
    git(kb.root, "add", "-A")
    git(kb.root, "commit", "-q", "--no-verify", "-m", "the record as it was")
    copy = f"{REVIEW}/tasks/source-challenge-0001.yaml"
    kb.write(copy, sound)                                    # a hand copy, committed where it sits
    git(kb.root, "add", "-f", copy)
    git(kb.root, "commit", "-q", "--no-verify", "-m", "a hand copy")

    failures, fix, pointer = blocked_parts(kb, monkeypatch, capsys)
    line = next(line for line in failures if "claimed by more than one record file" in line
                and line.startswith(f"K13 {copy}:"))

    assert (fix, pointer) == (STOP_FIX, POINTER)
    assert line.endswith(f"the ID source-challenge-0001 is claimed by more than one record file ({path}, {copy}); each "
                         f"ID names one record, and records are never renamed. No command an agent may run "
                         f"puts {path}, {copy} right; leave them as they are and tell the user")
    assert "git restore" not in line
    assert (kb.root / copy).read_bytes() == sound.encode("utf-8")
