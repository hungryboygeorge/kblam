"""SPEC §8 item 4, "What is validated": `kblam validate --commit` checks the commit being made. kblam
validates the index, not the working tree, so another agent's unstaged files are named in one note and do
not refuse the commit; open items block only commits to the KB, committed evidence is immutable, untracked
evidence gets a warning, and the staged kblam.resolutions.jsonl must parse. Real git repositories under
tmp_path, isolated from system and global git config (the gkb fixture of test_approval); nothing here
touches the network."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time

import pytest

from kblam import approval, registry
from kblam.finding import fingerprint
from kblam.review import ReviewItem, save_items
from kblam.review_index import generate_review_index
from kblam.treehash import read_recorded, tree_digest_v2
from kblam.view import KBView, load_commit_view, load_view

from conftest import finding_text, record_text
from test_approval import commit, git, gkb, run  # noqa: F401 (gkb is a fixture)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

CLAIM_A = "The motor reaches steady output after 90 seconds of warm-up."
CLAIM_B = "The media tray reports its type through two contact pins read at load time."
RESOLUTION = {"sides": [["F-0001", "0123456789ab"], ["F-0002", "ba9876543210"]], "kind": "distinct",
              "reason": "one is the MX-100 figure", "date": "2026-09-26"}


def validate_commit(kb, capsys) -> tuple[int, str]:
    code, out, err = run(kb, capsys, "validate", "--commit")
    return code, out + err


def put(kb, capsys, finding_id: str, slug: str, claim: str, **kw) -> None:
    """`kblam put` of a new finding, as an agent does it."""
    staged = kb.write(f".kblam/staging/{finding_id}-{slug}.md", finding_text(finding_id, claim, **kw))
    code, out, err = run(kb, capsys, "put", str(staged))
    assert code == 0, out + err


def open_unchecked_item(kb, finding_id: str) -> ReviewItem:
    """An open unchecked item on the finding at its current fingerprint, as a decider outage leaves one."""
    finding = next(f for f in load_view(kb.cfg).findings if f.file_id == finding_id)
    item = ReviewItem("U-0000abcd", "unchecked", "open", finding_id, fingerprint(finding, "/"),
                      message="The decision model could not answer 1 question(s) for this finding (test)",
                      created="2026-09-26")
    save_items(kb.cfg, [item])
    return item


def resolutions(*lines: str) -> str:
    return "".join(f"{line}\n" for line in lines)


# --- the committed tree -----------------------------------------------------------------------------


def test_a_commit_that_holds_the_kb_as_it_is_on_disk_passes(gkb, capsys):
    put(gkb, capsys, "F-0001", "motor", CLAIM_A)
    git(gkb, "add", "-A")
    code, out = validate_commit(gkb, capsys)
    assert code == 0 and "kblam validate: OK (1 findings)" in out and "warning" not in out


def test_a_finding_left_on_disk_is_a_note_and_its_stale_index_is_refused(gkb, capsys):
    """The commit validates the index, so a finding only on disk is named in one note and not validated.
    Its put also rewrote findings/INDEX.md, and the commit holds the old index: K7 refuses until both
    are staged."""
    put(gkb, capsys, "F-0001", "motor", CLAIM_A)
    git(gkb, "add", "findings/INDEX.md")  # the index without the finding it lists: part of a put
    code, out = validate_commit(gkb, capsys)
    assert code == 1
    assert ("K7 findings/INDEX.md: INDEX.md differs from the generated index; it is never edited by hand. "
            "Run kblam index, then git add findings/INDEX.md: this commit validates the index, so the commit "
            "holds only what is staged") in out
    assert ("kblam validate: note: this commit validates the index, not the working tree; these worktree "
            "changes are not in it: findings/calibration/F-0001-motor.md. Stage the ones the commit needs "
            "(git add <path>), or leave them for another commit.") in out
    assert "1 error(s) in findings/" in out

    git(gkb, "add", "-A")
    assert validate_commit(gkb, capsys) == (0, "kblam validate: OK (1 findings)\n")
    commit(gkb)
    path = gkb.findings / "calibration" / "F-0001-motor.md"
    path.write_text(path.read_text(encoding="utf-8").replace("2026-09-22", "2026-09-23"), encoding="utf-8")
    code, out = validate_commit(gkb, capsys)
    assert code == 0  # the commit holds the staged bytes; the worktree edit is named, not validated
    assert ("these worktree changes are not in it: findings/calibration/F-0001-motor.md.") in out


def test_a_staged_rename_is_read_as_one_entry(gkb, capsys):
    """`git status -z` gives a rename two paths; the note reads the new one, and the index holds it."""
    gkb.write("findings/calibration/notes.md", "scratch\n")
    commit(gkb, "a stray file (K8), committed with --no-verify")
    git(gkb, "mv", "findings/calibration/notes.md", "findings/calibration/notes-2.md")
    gkb.write("findings/calibration/notes-2.md", "scratch, edited after the rename\n")
    gkb.write("findings/calibration/other.md", "untracked\n")
    code, out = validate_commit(gkb, capsys)
    assert code == 1
    assert "K8 findings/calibration/notes-2.md:" in out
    assert ("these worktree changes are not in it: findings/calibration/notes-2.md, "
            "findings/calibration/other.md.") in out
    assert "findings/calibration/notes.md (" not in out  # the rename's old path is not a change of its own


def test_changes_outside_the_kb_root_may_stay_unstaged(gkb, capsys):
    gkb.write("notes/plan.md", "untracked scratch\n")
    gkb.write("evidence/2026-09-22-ratio/new.txt", "an evidence file not yet added\n")
    assert validate_commit(gkb, capsys)[0] == 0


# --- the index, not the working tree ------------------------------------------------------------------


def staged_review_index(gkb, *paths: str) -> str:
    """Write the review index as the commit holding only the records at `paths` would generate it, for
    fixture setup: `kblam review index` reads the disk, which may hold another agent's records too."""
    review_files = {path: (gkb.root / path).read_bytes() for path in paths}
    view = KBView(cfg=gkb.cfg, files={}, review_files=review_files)
    index = f"{gkb.cfg.review_dir}/INDEX.md"
    gkb.write(index, generate_review_index(view))
    return index


def test_an_unrelated_untracked_record_does_not_refuse_the_commit(gkb, capsys):
    """Two agents: one stages its finding, the other leaves a review record untracked. The commit holds no
    review root, so it needs no review index, and the registry's ID for the untracked record is not a
    missing record of this commit. A plain validate still sees the disk."""
    put(gkb, capsys, "F-0001", "motor", CLAIM_A)
    commit(gkb, "F-0001")

    record = "research-review/challenges/source-challenge-0001.yaml"
    gkb.write(record, record_text("source-challenge"))
    registry.write_ids(gkb.cfg, {"source-challenge-0001"})
    gkb.add("F-0002", "tray", CLAIM_B, topic="tray")
    git(gkb, "add", "findings")

    code, out = validate_commit(gkb, capsys)
    assert code == 0, out
    assert ("kblam validate: note: this commit validates the index, not the working tree; these worktree "
            "changes are not in it: research-review/challenges/source-challenge-0001.yaml. Stage the ones "
            "the commit needs (git add <path>), or leave them for another commit.") in out
    assert "K13" not in out and "source-challenge-0001 is missing" not in out

    code, out = run(gkb, capsys, "validate")[:2]
    assert code == 1 and record in out  # the disk's record still fails a plain validate


def test_a_record_alone_is_committed_while_unrelated_findings_are_uncommitted(gkb, capsys):
    """A record of one unit goes alone. An unrelated finding with an open unchecked item is absent from
    the commit's tree, so the item closes against it; a claim task on another finding is not in the
    commit at all."""
    gkb.add("F-0001", "motor", CLAIM_A)
    gkb.add("F-0002", "tray", CLAIM_B, topic="tray")
    open_unchecked_item(gkb, "F-0001")
    gkb.write("research-review/tasks/claim-task-0001.yaml", record_text("claim-task"))
    record = "research-review/challenges/source-challenge-0001.yaml"
    gkb.write(record, record_text("source-challenge"))
    registry.write_ids(gkb.cfg, {"claim-task-0001", "source-challenge-0001"})
    index = staged_review_index(gkb, record)
    git(gkb, "add", record, index)

    code, out = validate_commit(gkb, capsys)
    assert code == 0, out
    assert ("these worktree changes are not in it: findings/INDEX.md, findings/calibration/F-0001-motor.md, "
            "findings/tray/F-0002-tray.md, research-review/tasks/claim-task-0001.yaml.") in out
    assert "missing from research-review/" not in out


def test_a_findings_index_left_unstaged_is_refused_naming_it(gkb, capsys):
    """The commit holds the old findings/INDEX.md, which does not list the staged finding: K7 refuses, and
    its step stages the index rather than rewriting the disk file and leaving the commit stale."""
    put(gkb, capsys, "F-0001", "motor", CLAIM_A)
    git(gkb, "add", "findings/calibration/F-0001-motor.md")
    code, out = validate_commit(gkb, capsys)
    assert code == 1
    assert ("K7 findings/INDEX.md: INDEX.md differs from the generated index; it is never edited by hand. "
            "Run kblam index, then git add findings/INDEX.md: this commit validates the index, so the commit "
            "holds only what is staged") in out
    assert ("these worktree changes are not in it: findings/INDEX.md.") in out

    git(gkb, "add", "findings/INDEX.md")
    assert validate_commit(gkb, capsys)[0] == 0


def test_a_review_index_left_unstaged_is_refused_naming_it(gkb, capsys):
    record = "research-review/challenges/source-challenge-0001.yaml"
    gkb.write(record, record_text("source-challenge"))
    gkb.write("research-review/INDEX.md", generate_review_index(load_view(gkb.cfg)))
    git(gkb, "add", record)
    code, out = validate_commit(gkb, capsys)
    assert code == 1
    assert ("K13 research-review/INDEX.md: INDEX.md is missing; run kblam review index, then git add "
            "research-review/INDEX.md (this commit validates the index, not the working tree)") in out
    assert ("these worktree changes are not in it: research-review/INDEX.md.") in out

    git(gkb, "add", "research-review/INDEX.md")
    assert validate_commit(gkb, capsys)[0] == 0


def test_a_staged_path_modified_again_in_the_worktree_is_allowed(gkb, capsys):
    """The commit holds the staged bytes, which validate; the later worktree edit is named in the note."""
    put(gkb, capsys, "F-0001", "motor", CLAIM_A)
    commit(gkb, "F-0001")
    path = gkb.findings / "calibration" / "F-0001-motor.md"
    staged = path.read_bytes() + b"\nA sentence staged in this commit.\n"
    path.write_bytes(staged)
    git(gkb, "add", "findings/calibration/F-0001-motor.md")
    path.write_bytes(staged + b"\nA later sentence that stays in the worktree.\n")

    code, out = validate_commit(gkb, capsys)
    assert code == 0, out
    assert ("kblam validate: note: this commit validates the index, not the working tree; these worktree "
            "changes are not in it: findings/calibration/F-0001-motor.md. Stage the ones the commit needs "
            "(git add <path>), or leave them for another commit.") in out


def test_a_staged_deletion_is_what_the_commit_holds_not_a_disk_remnant(gkb, capsys):
    """The commit drops the evidence path, whatever the working tree keeps: K2 fails here as it would on
    a clone, the immutable-evidence refusal stands, and no untracked-citation warning says to stage the
    deleted path again."""
    put(gkb, capsys, "F-0001", "motor", CLAIM_A, evidence="[evidence/2026-09-22-ratio/log.txt]")
    commit(gkb, "F-0001")
    git(gkb, "rm", "-q", "--cached", "evidence/2026-09-22-ratio/log.txt")
    assert (gkb.root / EVIDENCE / "log.txt").is_file()

    code, out = validate_commit(gkb, capsys)
    assert code == 1
    assert ("K2 findings/calibration/F-0001-motor.md:7: evidence path evidence/2026-09-22-ratio/log.txt does "
            "not exist") in out
    assert "this commit changes evidence the last commit holds" in out  # the commit deletes committed evidence
    assert "is not tracked by git" not in out


def test_a_staged_verbatim_source_deletion_is_read_from_the_index(gkb, capsys):
    """K10's source read uses the commit's view too: the store drops the file even though the disk keeps
    it, so the excerpt is no longer verbatim here, as on a clone. The untracked-citation warning is
    absent: its `git add` would undo the deliberate deletion."""
    gkb.write("vendor/spec.txt", "Line one.\n")
    put(gkb, capsys, "F-0001", "motor", CLAIM_A,
        body="<!-- verbatim: vendor/spec.txt:1 -->\n> Line one.")
    commit(gkb, "F-0001")
    git(gkb, "rm", "-q", "--cached", "vendor/spec.txt")
    assert (gkb.root / "vendor/spec.txt").is_file()

    code, out = validate_commit(gkb, capsys)
    assert code == 1
    assert "verbatim source vendor/spec.txt does not exist" in out
    assert "is not tracked by git" not in out


def test_git_commit_a_s_temporary_index_is_the_view(gkb, capsys, monkeypatch, tmp_path):
    """`git commit -a` hands the pre-commit hook a temporary index in GIT_INDEX_FILE. The view is that
    index: here it holds a second version of the finding while the worktree holds the first, which is
    named in the note and not validated."""
    put(gkb, capsys, "F-0001", "motor", CLAIM_A)
    commit(gkb, "F-0001")
    path = gkb.findings / "calibration" / "F-0001-motor.md"
    first = path.read_bytes()
    second = first + b"\nA sentence only the temporary index holds.\n"
    temp_index = tmp_path / "temporary-index"
    temp_index.write_bytes((gkb.root / ".git" / "index").read_bytes())

    path.write_bytes(second)
    staged = subprocess.run(["git", "add", "findings/calibration/F-0001-motor.md"], cwd=gkb.root,
                            capture_output=True, env={**os.environ, "GIT_INDEX_FILE": str(temp_index)})
    assert staged.returncode == 0, staged.stderr
    path.write_bytes(first)

    monkeypatch.setenv("GIT_INDEX_FILE", str(temp_index))
    code, out = validate_commit(gkb, capsys)
    assert code == 0, out
    assert ("these worktree changes are not in it: findings/calibration/F-0001-motor.md.") in out

    monkeypatch.delenv("GIT_INDEX_FILE")
    assert "note:" not in validate_commit(gkb, capsys)[1]  # the real index holds the worktree's bytes


@pytest.mark.skipif(sys.platform == "win32", reason="needs a symlink")
def test_a_symlinked_finding_in_the_index_is_refused(gkb, capsys):
    """A finding must be a regular file: the index's symlink bytes are the link target's text, and a K1
    parse error would not say what to do."""
    gkb.write("findings/calibration/F-0001-motor.md", finding_text("F-0001", CLAIM_A))
    link = gkb.findings / "calibration" / "F-0002-link.md"
    os.symlink("F-0001-motor.md", link)
    git(gkb, "add", "findings/calibration/F-0002-link.md")

    code, out = validate_commit(gkb, capsys)
    assert code == 1
    assert ("findings/calibration/F-0002-link.md is a symbolic link in the index: a finding must be a "
            "regular file committed in this repository") in out
    assert "git rm --cached findings/calibration/F-0002-link.md" in out


@pytest.mark.skipif(sys.platform == "win32", reason="needs a symlink")
def test_a_symlinked_review_record_is_flagged_not_parsed(gkb, capsys):
    gkb.write("research-review/challenges/source-challenge-0001.yaml", record_text("source-challenge"))
    link = gkb.root / "research-review" / "uses" / "checked-use-0001.yaml"
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink("../challenges/source-challenge-0001.yaml", link)
    git(gkb, "add", "research-review/uses/checked-use-0001.yaml")

    code, out = validate_commit(gkb, capsys)
    assert code == 1
    assert ("research-review/uses/checked-use-0001.yaml: a review record and the generated INDEX.md may not "
            "be symlinks") in out
    assert "K1" not in out


def test_a_gitlink_in_the_index_is_refused(gkb, capsys):
    head = git(gkb, "rev-parse", "HEAD").stdout.decode().strip()
    git(gkb, "update-index", "--add", "--cacheinfo", f"160000,{head},findings/gl.md")

    code, out = validate_commit(gkb, capsys)
    assert code == 1
    assert ("findings/gl.md is a gitlink (a submodule) in the index: a commit of the knowledge base holds "
            "plain files, not another repository's commit") in out


def test_record_commit_writes_the_disk_trees_hash(gkb, capsys):
    """--record records the working tree (tree.hash is the tree's), even while the rules and the commit
    checks validate the commit's index."""
    put(gkb, capsys, "F-0001", "motor", CLAIM_A)
    commit(gkb, "F-0001")
    path = gkb.findings / "calibration" / "F-0001-motor.md"
    first = path.read_bytes()
    path.write_bytes(first + b"\nStaged in this commit.\n")
    git(gkb, "add", "findings/calibration/F-0001-motor.md")
    path.write_bytes(first + b"\nOnly the working tree holds this sentence.\n")

    code, out, err = run(gkb, capsys, "validate", "--record", "--commit")
    assert code == 0, out + err
    disk = load_view(gkb.cfg)
    assert read_recorded(gkb.cfg) == (2, gkb.cfg.review_dir, tree_digest_v2(disk))
    assert tree_digest_v2(load_commit_view(gkb.cfg)) != tree_digest_v2(disk)


def test_a_kb_below_the_git_toplevel_strips_the_prefix_from_status_paths(kb, capsys, monkeypatch):
    """The KB may sit in a subdirectory of its git repository: `ls-files` paths are relative to the KB
    (where git runs), `status` paths to the work tree's top."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(kb.root.parent.parent / "gitconfig"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(kb.root.parent.parent))
    kb.write(".gitignore", ".kblam/\n")
    subprocess.run(["git", "init", "-q", str(kb.root.parent)], check=True, capture_output=True)
    commit(kb, "initial")

    put(kb, capsys, "F-0001", "motor", CLAIM_A)
    git(kb, "add", "findings")
    assert validate_commit(kb, capsys)[0] == 0
    commit(kb, "F-0001")
    path = kb.findings / "calibration" / "F-0001-motor.md"
    path.write_bytes(path.read_bytes().replace(b"2026-09-22", b"2026-09-23"))

    code, out = validate_commit(kb, capsys)
    assert code == 0, out
    assert ("these worktree changes are not in it: findings/calibration/F-0001-motor.md.") in out
    assert f"{kb.root.name}/findings" not in out


# --- open items ---------------------------------------------------------------------------------------


def test_open_items_block_only_a_commit_that_changes_the_kb(gkb, capsys):
    put(gkb, capsys, "F-0001", "motor", CLAIM_A)
    commit(gkb, "F-0001")
    item = open_unchecked_item(gkb, "F-0001")

    gkb.write("src/tool.py", "print('a code-only change')\n")
    git(gkb, "add", "src/tool.py")
    code, out = validate_commit(gkb, capsys)
    assert code == 0 and item.describe() in out
    assert ("kblam validate: note: this commit changes nothing under findings/ or kblam.resolutions.jsonl, so the "
            "1 open item(s) above do not block it") in out
    assert run(gkb, capsys, "validate")[0] == 1  # the item still fails a plain validate and the Stop hook
    commit(gkb, "code")

    put(gkb, capsys, "F-0002", "tray", CLAIM_B, topic="tray")
    git(gkb, "add", "-A")
    code, out = validate_commit(gkb, capsys)
    assert code == 1 and "1 open item(s) in .kblam/review.jsonl" in out and "note:" not in out
    commit(gkb, "F-0002")


def test_open_items_block_a_commit_that_changes_the_resolutions(gkb, capsys):
    put(gkb, capsys, "F-0001", "motor", CLAIM_A)
    commit(gkb, "F-0001")
    open_unchecked_item(gkb, "F-0001")
    gkb.write("kblam.resolutions.jsonl", resolutions(json.dumps(RESOLUTION)))
    git(gkb, "add", "kblam.resolutions.jsonl")
    code, out = validate_commit(gkb, capsys)
    assert code == 1 and "1 open item(s) in .kblam/review.jsonl" in out


# --- immutable evidence -------------------------------------------------------------------------------


EVIDENCE = "evidence/2026-09-22-ratio"


@pytest.mark.parametrize("change, shown", [
    (lambda kb: kb.write(f"{EVIDENCE}/log.txt", "rewritten\n"), f"{EVIDENCE}/log.txt (modified)"),
    (lambda kb: git(kb, "rm", "-q", f"{EVIDENCE}/dump.bin"), f"{EVIDENCE}/dump.bin (deleted)"),
    (lambda kb: git(kb, "mv", f"{EVIDENCE}/README.md", f"{EVIDENCE}/MANIFEST.md"),
     f"{EVIDENCE}/README.md (moved to {EVIDENCE}/MANIFEST.md)"),
    (lambda kb: git(kb, "mv", f"{EVIDENCE}/log.txt", "notes/log.txt"), f"{EVIDENCE}/log.txt (moved to notes/log.txt)"),
], ids=["modified", "deleted", "renamed", "moved-out"])
def test_a_commit_may_not_change_committed_evidence(gkb, capsys, change, shown):
    (gkb.root / "notes").mkdir()
    change(gkb)
    git(gkb, "add", "-A")
    code, out = validate_commit(gkb, capsys)
    assert code == 1
    assert f"kblam validate: this commit changes evidence the last commit holds: {shown}. Evidence is immutable (P3)" \
           in out
    assert "add a new evidence package instead" in out and "git commit --no-verify" in out


@pytest.mark.skipif(sys.platform == "win32", reason="needs a symlink")
def test_changing_the_type_of_committed_evidence_is_refused(gkb, capsys):
    target = gkb.root / EVIDENCE / "log.txt"
    target.unlink()
    target.symlink_to("README.md")
    git(gkb, "add", "-A")
    code, out = validate_commit(gkb, capsys)
    assert code == 1 and f"{EVIDENCE}/log.txt (type changed)" in out


def test_history_dirs_are_immutable_too(gkb, capsys):
    gkb.write("history/calibration-notes.md", "A20: the ratio is 1.0017.\n")
    commit(gkb, "retire a document")
    gkb.write("history/calibration-notes.md", "A20: the ratio is 1.002.\n")
    git(gkb, "add", "-A")
    code, out = validate_commit(gkb, capsys)
    assert code == 1 and "history/calibration-notes.md (modified)" in out


def test_adding_evidence_passes(gkb, capsys):
    gkb.write(f"{EVIDENCE}-2/README.md", "a new package\n")
    gkb.write(f"{EVIDENCE}/extra.txt", "a new file in a committed package\n")
    gkb.write("notes/capture.csv", "1,2\n")
    commit(gkb, "notes")
    git(gkb, "mv", "notes/capture.csv", f"{EVIDENCE}-2/capture.csv")  # moved in from outside the folder
    git(gkb, "add", "-A")
    code, out = validate_commit(gkb, capsys)
    assert code == 0, out


def test_evidence_folders_follow_the_configuration(gkb, capsys, monkeypatch):
    gkb.write("kblam.toml", (gkb.root / "kblam.toml").read_text(encoding="utf-8").replace(
        "[kb]\n", '[kb]\nevidence_roots = ["./bench-runs/"]\nhistory_dirs = []\n'))
    approval.record_approval(gkb.cfg, (gkb.root / "kblam.toml").read_bytes())
    gkb.write("bench-runs/run-1/trace.csv", "1,2\n")
    commit(gkb, "configure")
    gkb.write(f"{EVIDENCE}/log.txt", "no longer an evidence root\n")
    gkb.write("bench-runs/run-1/trace.csv", "3,4\n")
    git(gkb, "add", "-A")
    code, out = validate_commit(gkb, capsys)
    assert code == 1 and "bench-runs/run-1/trace.csv (modified)" in out and f"{EVIDENCE}/log.txt" not in out


def test_the_first_commit_has_no_evidence_to_change(tmp_path, kb, capsys, monkeypatch):
    """With no HEAD there is nothing the commit could change: everything is added."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(kb.root.parent / "gitconfig"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(kb.root.parent))
    kb.write(".gitignore", ".kblam/\n")
    git(kb, "init", "-q")
    approval.record_approval(kb.cfg, (kb.root / "kblam.toml").read_bytes())  # the first commit adds kblam.toml
    git(kb, "add", "-A")
    code, out = validate_commit(kb, capsys)
    assert code == 0, out


# --- untracked evidence ---------------------------------------------------------------------------------


def test_untracked_evidence_and_verbatim_sources_get_a_warning(gkb, capsys):
    gkb.write("evidence/new-run/log.txt", "Line one of the new run.\n")
    gkb.write(".gitignore", ".kblam/\n*.bin\n")
    gkb.write("evidence/2026-09-22-ratio/capture.bin", b"\x00ignored by git\n")
    put(gkb, capsys, "F-0001", "motor", CLAIM_A, evidence="[evidence/new-run/]",
        body="<!-- verbatim: evidence/new-run/log.txt:1 -->\n> Line one of the new run.")
    put(gkb, capsys, "F-0002", "tray", CLAIM_B, topic="tray",
        evidence="[evidence/2026-09-22-ratio/capture.bin, evidence/2026-09-22-ratio/log.txt]")
    git(gkb, "add", "findings", ".gitignore")
    code, out = validate_commit(gkb, capsys)
    assert code == 0, out  # a warning, not a refusal
    assert ("kblam validate: warning: evidence/new-run is not tracked by git, so F-0001, which cites it as evidence, "
            "passes K2 here and fails on every clone. Commit it (git add evidence/new-run), or cite a file that is "
            "committed") in out
    assert ("warning: evidence/new-run/log.txt is not tracked by git, so F-0001, which cites it as a verbatim "
            "source, passes K10 here") in out
    assert "warning: evidence/2026-09-22-ratio/capture.bin is not tracked by git, so F-0002" in out
    assert "evidence/2026-09-22-ratio/log.txt is not tracked" not in out  # committed

    git(gkb, "add", "evidence/new-run")
    code, out = validate_commit(gkb, capsys)
    assert code == 0 and out.count("warning:") == 1 and "capture.bin" in out


def untracked(path: str, finding_id: str, what: str, rule: str) -> str:
    """The pre-commit warning for one finding citing an untracked `path`."""
    return (f"kblam validate: warning: {path} is not tracked by git, so {finding_id}, which cites it {what}, "
            f"passes {rule} here and fails on every clone. Commit it (git add {path}), or cite a file that is "
            f"committed\n")


def quote(path: str) -> str:
    """A verbatim excerpt of line 1 of `path`, whose text is "Line one."."""
    return f"<!-- verbatim: {path}:1 -->\n> Line one."


def test_a_path_in_a_nested_repository_under_an_evidence_root_gets_no_warning(gkb, capsys):
    """That repository holds the cited file, not this one: a nested repository made by git init, and one
    whose .git is a file (git init --separate-git-dir, the form a linked worktree or a submodule has). An
    ordinary untracked path beside them still gets the warning."""
    gkb.write("evidence/vendor/spec.txt", "Line one.\n")
    git(gkb, "init", "-q", "evidence/vendor")
    gkb.write("evidence/linked/spec.txt", "Line one.\n")
    git(gkb, "init", "-q", "--separate-git-dir", str(gkb.root.parent / "linked.git"), "evidence/linked")
    assert (gkb.root / "evidence/linked/.git").is_file()
    gkb.write("evidence/new-run/log.txt", "Line one.\n")
    put(gkb, capsys, "F-0001", "motor", CLAIM_A, evidence="[evidence/vendor/spec.txt, evidence/linked/]",
        body=f"{quote('evidence/vendor/spec.txt')}\n\n{quote('evidence/linked/spec.txt')}")
    put(gkb, capsys, "F-0002", "tray", CLAIM_B, topic="tray", evidence="[evidence/new-run/log.txt]")
    git(gkb, "add", "findings")

    assert validate_commit(gkb, capsys) == (
        0, untracked("evidence/new-run/log.txt", "F-0002", "as evidence", "K2") + "kblam validate: OK (2 findings)\n")


def in_nested(path: str, finding_id: str, what: str, rule: str, repository: str) -> str:
    """The pre-commit warning for one finding citing `path`, untracked and inside the nested Git repository
    `repository`, which no evidence root exempts: git add would stage nothing there."""
    return (f"kblam validate: warning: {path} is not tracked by git, so {finding_id}, which cites it {what}, "
            f"passes {rule} here and fails on every clone. It is inside the git repository {repository}/, whose "
            f"files this repository does not track, so git add cannot commit it. If {repository}/ is a source "
            f"repository, it belongs in [kb] evidence_roots in kblam.toml, which only a person changes: ask the "
            f"user to add \"{repository}\" there and to approve the change with kblam approve-config before "
            f"committing. Otherwise cite a file that is committed\n")


def test_a_nested_repository_outside_an_evidence_root_does_not_hold_what_a_finding_cites(gkb, capsys):
    """Only a nested repository under an evidence root counts: one elsewhere (vendor/specs, cited as a
    verbatim source) gets the warning, and so does a path under the evidence root lab/evidence whose
    .git lies above that root (lab/.git), since nothing above an evidence root is looked at. git add
    stages nothing inside either, so the warning names the repository and [kb] evidence_roots instead.
    D49: git add of the cited path leaves the warning; adding each repository to [kb] evidence_roots, as
    the user does and approves, removes it."""
    gkb.write("kblam.toml", (gkb.root / "kblam.toml").read_text(encoding="utf-8").replace(
        "[kb]\n", '[kb]\nevidence_roots = ["evidence", "lab/evidence"]\n'))
    approval.record_approval(gkb.cfg, (gkb.root / "kblam.toml").read_bytes())
    commit(gkb, "configure")
    gkb.write("vendor/specs/spec.txt", "Line one.\n")
    git(gkb, "init", "-q", "vendor/specs")
    gkb.write("lab/evidence/run-1/log.txt", "Line one.\n")
    git(gkb, "init", "-q", "lab")
    put(gkb, capsys, "F-0001", "motor", CLAIM_A, evidence="[lab/evidence/run-1/log.txt]",
        body=quote("vendor/specs/spec.txt"))
    git(gkb, "add", "findings")

    warned = (0, in_nested("lab/evidence/run-1/log.txt", "F-0001", "as evidence", "K2", "lab") +
              in_nested("vendor/specs/spec.txt", "F-0001", "as a verbatim source", "K10", "vendor/specs") +
              "kblam validate: OK (1 findings)\n")
    assert validate_commit(gkb, capsys) == warned

    git(gkb, "add", "lab/evidence/run-1/log.txt", "vendor/specs/spec.txt")   # exits 0 and stages nothing
    assert validate_commit(gkb, capsys) == warned

    gkb.write("kblam.toml", (gkb.root / "kblam.toml").read_text(encoding="utf-8").replace(
        'evidence_roots = ["evidence", "lab/evidence"]', 'evidence_roots = ["evidence", "lab/evidence", "lab", '
                                                         '"vendor/specs"]'))
    approval.record_approval(gkb.cfg, (gkb.root / "kblam.toml").read_bytes())   # kblam approve-config
    git(gkb, "add", "kblam.toml")
    assert validate_commit(gkb, capsys) == (0, "kblam validate: OK (1 findings)\n")


def test_an_evidence_root_spelled_with_other_case_matches_where_the_filesystem_folds_case(gkb, capsys):
    """N12: the evidence root and the cited path are compared with os.path.normcase, so where the filesystem
    folds case an evidence root spelled "Lab" still exempts a verbatim source under lab/ whose own .git lies
    below it; on a case-sensitive filesystem "Lab" is another folder, so the warning stands. The citation is
    a verbatim source, so K2's own case-sensitive root check does not stand in the way."""
    gkb.write("kblam.toml", (gkb.root / "kblam.toml").read_text(encoding="utf-8").replace(
        "[kb]\n", '[kb]\nevidence_roots = ["evidence", "Lab"]\n'))
    approval.record_approval(gkb.cfg, (gkb.root / "kblam.toml").read_bytes())
    commit(gkb, "configure")
    gkb.write("lab/evidence/run-1/log.txt", "Line one.\n")
    git(gkb, "init", "-q", "lab")
    put(gkb, capsys, "F-0001", "motor", CLAIM_A, evidence="[evidence/2026-09-22-ratio/README.md]",
        body=quote("lab/evidence/run-1/log.txt"))
    git(gkb, "add", "findings")

    warning = in_nested("lab/evidence/run-1/log.txt", "F-0001", "as a verbatim source", "K10", "lab")
    assert validate_commit(gkb, capsys) == (0, ("kblam validate: OK (1 findings)\n" if sys.platform == "win32"
                                                else warning + "kblam validate: OK (1 findings)\n"))


# --- kblam.resolutions.jsonl ----------------------------------------------------------------------------


def test_the_staged_resolutions_must_parse(gkb, capsys):
    good = resolutions(json.dumps(RESOLUTION), "", json.dumps({**RESOLUTION, "kind": "not_revision"}))
    gkb.write("kblam.resolutions.jsonl", good)
    git(gkb, "add", "kblam.resolutions.jsonl")
    code, out = validate_commit(gkb, capsys)
    assert code == 0, out

    missing_date = {k: v for k, v in RESOLUTION.items() if k != "date"}
    gkb.write("kblam.resolutions.jsonl", good + resolutions("{not json", "[1, 2]", json.dumps(missing_date)))
    git(gkb, "add", "kblam.resolutions.jsonl")
    code, out = validate_commit(gkb, capsys)
    assert code == 1
    assert ("kblam validate: the kblam.resolutions.jsonl this commit holds does not parse: lines 4, 5 and 6 are "
            "not JSON objects with the keys sides, kind, reason and date. Only kblam resolve writes it") in out

    gkb.write("kblam.resolutions.jsonl", "{not json\n")  # the working copy; the commit holds what is staged
    git(gkb, "add", "kblam.resolutions.jsonl")
    code, out = validate_commit(gkb, capsys)
    assert code == 1 and "line 1 is not a JSON object with the keys" in out
    gkb.write("kblam.resolutions.jsonl", good)
    assert validate_commit(gkb, capsys)[0] == 1  # still staged as broken
    git(gkb, "add", "kblam.resolutions.jsonl")
    assert validate_commit(gkb, capsys)[0] == 0


def test_resolutions_outside_the_index_are_not_checked(gkb, capsys):
    gkb.write("kblam.resolutions.jsonl", "{not json\n")  # untracked: the commit does not hold it
    assert validate_commit(gkb, capsys)[0] == 0


def test_resolutions_that_are_not_utf8_do_not_parse(gkb, capsys):
    gkb.write("kblam.resolutions.jsonl", b"\xff\xfe{}\n")
    git(gkb, "add", "kblam.resolutions.jsonl")
    code, out = validate_commit(gkb, capsys)
    assert code == 1 and "does not parse: it is not UTF-8 text" in out


def test_an_unstaged_use_the_commit_needs_is_refused_naming_it(gkb, source_repo, capsys):
    """The commit holds the edited finding but not the approved checked use that covers its excerpt: K14
    fails as it would on a clone, and the note names the use file to stage."""
    from test_k14 import LINE3, add_finding as add_quoted_finding, put as put_record, sc, use

    approval.record_approval(gkb.cfg, (gkb.root / "kblam.toml").read_bytes())  # source_repo's change
    put_record(gkb, "source-challenge", sc(source_repo))
    add_quoted_finding(gkb, "3", LINE3)
    gkb.write("research-review/INDEX.md", generate_review_index(load_view(gkb.cfg)))
    commit(gkb, "the challenge and the finding")

    path = gkb.findings / "calibration" / "F-0001-ratio.md"
    path.write_text(path.read_text(encoding="utf-8") + "\nA detail added after the commit.\n", encoding="utf-8")
    git(gkb, "add", "findings/calibration/F-0001-ratio.md")
    put_record(gkb, "checked-use", use(gkb, status="approved"))

    code, out = validate_commit(gkb, capsys)
    assert code == 1
    assert "source-challenge-0001 challenges this quoted assertion" in out
    assert ("these worktree changes are not in it: research-review/uses/checked-use-0001.yaml.") in out

    git(gkb, "add", "research-review/uses/checked-use-0001.yaml")
    gkb.write("research-review/INDEX.md", generate_review_index(load_view(gkb.cfg)))
    git(gkb, "add", "research-review/INDEX.md")
    assert validate_commit(gkb, capsys)[0] == 0


# --- kblam.toml and a real git commit ---------------------------------------------------------------------


def test_the_kblam_toml_approval_still_applies(gkb, capsys):
    gkb.write("kblam.toml", (gkb.root / "kblam.toml").read_text(encoding="utf-8").replace(
        'scopes = ["MX-200", "MX-100", "any"]', 'scopes = ["MX-200", "any"]'))
    git(gkb, "add", "kblam.toml")
    code, out = validate_commit(gkb, capsys)
    assert code == 1 and "this commit changes kblam.toml" in out and "kblam.toml needs approval" in out


def git_commit(kb, *args: str) -> subprocess.CompletedProcess:
    """`git commit` with the hooks, as a person or an agent runs it."""
    return subprocess.run(["git", "-c", "user.name=kblam test", "-c", "user.email=test@example.invalid",
                           "-c", "commit.gpgsign=false", "commit", "-q", *args],
                          cwd=kb.root, capture_output=True, text=True, encoding="utf-8")


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("kblam") is None or shutil.which("sh") is None,
                    reason="runs the POSIX pre-commit hook, with kblam on PATH")
def test_the_pre_commit_hook_checks_the_commit_git_makes(gkb, capsys):
    """The installed pre-commit hook runs these checks inside `git commit`, which holds the index lock, and
    sees the temporary index that `git commit -a` builds."""
    from kblam.init import ASSETS

    hook = gkb.root / ".git" / "hooks" / "pre-commit"
    hook.write_bytes((ASSETS / "pre-commit").read_bytes())
    os.chmod(hook, 0o755)
    put(gkb, capsys, "F-0001", "motor", CLAIM_A)
    git(gkb, "add", "findings/INDEX.md")
    refused = git_commit(gkb, "-m", "part of a put")
    assert refused.returncode == 1
    combined = refused.stdout + refused.stderr
    assert "INDEX.md differs from the generated index" in combined
    assert "findings/calibration/F-0001-motor.md" in combined  # named in the worktree note
    assert "kblam pre-commit: commit refused (kblam validate exit 1)" in refused.stderr

    git(gkb, "add", "-A")
    assert git_commit(gkb, "-m", "F-0001").returncode == 0

    (gkb.root / EVIDENCE / "log.txt").write_text("rewritten\n", encoding="utf-8")
    refused = git_commit(gkb, "-a", "-m", "edit evidence")  # staged only in git's temporary index
    assert refused.returncode == 1 and f"{EVIDENCE}/log.txt (modified)" in refused.stdout + refused.stderr
    assert git_commit(gkb, "-a", "--no-verify", "-m", "a person's deliberate change").returncode == 0


# --- KE16: decider checks that fell back to BM25 ------------------------------------------------------


def log_record(finding_id: str, similarity: str, when: float) -> str:
    """One synthetic .kblam/checks.jsonl line, with `ts` as CallLog.write writes it."""
    return json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when)), "kind": "check",
                       "command": "check", "finding_id": finding_id, "fingerprint": "0" * 12,
                       "similarity": similarity})


def head_epoch(kb) -> float:
    return float(git(kb, "log", "-1", "--format=%ct", "HEAD").stdout.decode().strip())


def test_validate_commit_names_the_findings_whose_latest_check_fell_back_to_bm25(gkb, capsys):
    """Sorted by finding ID, not in log order; one name per finding even when its fallbacks lie on both
    sides of HEAD; and still named when a later check of that finding used embeddings (the lead ruling)."""
    put(gkb, capsys, "F-0001", "motor", CLAIM_A)
    commit(gkb, "F-0001")
    when = head_epoch(gkb)
    lines = [
        log_record("F-0006", "bm25 (the model is missing)", when - 20),  # before HEAD, beside the one after
        log_record("F-0006", "bm25 (ollama not reachable)", when + 10),  # the log's first fallback after HEAD
        log_record("F-0002", "bm25 (ollama not reachable at http://127.0.0.1:1)", when + 20),
        log_record("F-0002", "bm25 (the model is missing)", when + 30),   # the latest fallback for F-0002
        log_record("F-0002", "embed nomic-embed-text", when + 40),       # does not clear the fallback
        log_record("F-0003", "embed nomic-embed-text", when + 50),
        log_record("F-0004", "bm25", when + 60),                         # configured, not a fallback
        log_record("F-0005", "bm25 (ollama not reachable)", when - 10),   # before the last commit
        "not json",
        json.dumps({"ts": "not a time", "finding_id": "F-0008", "similarity": "bm25 (x)"}),
        json.dumps({"finding_id": "F-0007", "similarity": "bm25 (x)"}),
    ]
    gkb.write(".kblam/checks.jsonl", "\n".join(lines) + "\n")

    assert validate_commit(gkb, capsys) == (
        0, "kblam validate: 2 decider check(s) since the last commit ran on the BM25 fallback, not embeddings: "
           "F-0002, F-0006\nkblam validate: OK (1 findings)\n")
    code, out, err = run(gkb, capsys, "validate")
    assert code == 0 and "BM25 fallback" not in out + err


def test_a_configured_bm25_check_is_never_counted_as_a_fallback(gkb, capsys):
    put(gkb, capsys, "F-0001", "motor", CLAIM_A)
    commit(gkb, "F-0001")
    gkb.write(".kblam/checks.jsonl", log_record("F-0001", "bm25", head_epoch(gkb) + 10) + "\n")

    assert validate_commit(gkb, capsys) == (0, "kblam validate: OK (1 findings)\n")
