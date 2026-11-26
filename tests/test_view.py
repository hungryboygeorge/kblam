"""load_view: the review root's bytes beside the findings' (SPEC §5.2.6); load_commit_view: the commit's
index instead of the working tree (SPEC §8 item 4)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

import pytest

from kblam import treehash
from kblam.rules import k8_stray_files, validate
from kblam.view import CommitViewError, load_commit_view, load_view

from conftest import record_text
from test_approval import commit, git, gkb  # noqa: F401  (gkb is a fixture)

CLAIM = ("The two sensor curve types agree to about 0.1% (median ratio 1.0017 on line 0), "
         "so they are not two analog gains.")


def _symlink(target: str, link, *, directory: bool = False) -> None:
    """A relative symlink, or a skip where the OS denies symlink creation (Windows without the
    privilege). The test is about what load_view does with a link, not about being able to make one."""
    try:
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create a symlink here")


def test_review_files_hold_every_file_under_the_review_root(kb):
    expected = {
        "research-review/INDEX.md": b"# Review index\n",
        "research-review/README": b"no extension, still a file\n",
        "research-review/challenges/source-challenge-0001.yaml": record_text("source-challenge").encode("utf-8"),
        "research-review/tasks/claim-task-0001.yaml": record_text("claim-task").encode("utf-8"),
        "research-review/uses/checked-use-0001.yaml": record_text("checked-use").encode("utf-8"),
        "research-review/notes/deep/scratch.bin": b"\x00\x01binary\xff",
    }
    for path, data in expected.items():
        kb.write(path, data)

    view = load_view(kb.cfg)
    assert view.review_files == expected
    assert view.review_symlinks == set()
    assert view.review_index_path == "research-review/INDEX.md"
    assert not [p for p in view.files if p.startswith("research-review/")]


def test_each_root_loads_without_the_other(kb):
    assert load_view(kb.cfg).review_files == {}
    kb.write("research-review/INDEX.md", b"# Review index\n")
    shutil.rmtree(kb.findings)
    view = load_view(kb.cfg)
    assert view.files == {}
    assert view.review_files == {"research-review/INDEX.md": b"# Review index\n"}


def test_records_are_the_kind_folder_yamls_in_path_order(kb):
    for kind, folder in (("source-challenge", "challenges"), ("claim-task", "tasks"), ("checked-use", "uses")):
        kb.write(f"research-review/{folder}/{kind}-0001.yaml", record_text(kind))
    kb.write("research-review/challenges/notes.txt", "not a record\n")
    kb.write("research-review/challenges/nested/source-challenge-0002.yaml", record_text("source-challenge", "source-challenge-0002"))
    kb.write("research-review/other/source-challenge-0003.yaml", record_text("source-challenge", "source-challenge-0003"))
    kb.write("research-review/source-challenge-0004.yaml", record_text("source-challenge", "source-challenge-0004"))

    view = load_view(kb.cfg)
    assert [(r.path, r.id, r.kind) for r in view.records] == [
        ("research-review/challenges/source-challenge-0001.yaml", "source-challenge-0001", "source-challenge"),
        ("research-review/tasks/claim-task-0001.yaml", "claim-task-0001", "claim-task"),
        ("research-review/uses/checked-use-0001.yaml", "checked-use-0001", "checked-use"),
    ]
    for rec in view.records:
        assert rec.error is None
        assert rec.data["id"] == rec.id
        assert rec.raw == view.review_files[rec.path]
    assert view.records is view.records  # parsed once per view


def test_symlinks_under_the_review_root_are_flagged(kb):
    real = kb.write("research-review/challenges/source-challenge-0001.yaml", record_text("source-challenge"))
    kb.write("research-review/uses/checked-use-0001.yaml", record_text("checked-use"))
    kb.write("outside/loose.txt", "outside the review root\n")
    review = kb.root / "research-review"
    _symlink("source-challenge-0001.yaml", review / "challenges" / "source-challenge-0002.yaml")
    _symlink("nowhere.yaml", review / "uses" / "checked-use-0002.yaml")
    _symlink("../outside", review / "extra", directory=True)

    view = load_view(kb.cfg)
    assert view.review_symlinks == {
        "research-review/challenges/source-challenge-0002.yaml",
        "research-review/uses/checked-use-0002.yaml",
        "research-review/extra",
    }
    # a link to a readable record still contributes its bytes; a dangling or directory link does not
    assert view.review_files["research-review/challenges/source-challenge-0002.yaml"] == real.read_bytes()
    assert "research-review/uses/checked-use-0002.yaml" not in view.review_files
    assert not [p for p in view.review_files if p.startswith("research-review/extra")]
    assert [r.id for r in view.records] == ["source-challenge-0001", "source-challenge-0002", "checked-use-0001"]


def test_a_stray_review_file_is_no_k8_issue_and_leaves_digest_v1_alone(kb):
    kb.add("F-0001", "sensor", CLAIM)
    before = treehash.tree_digest(load_view(kb.cfg))
    kb.write("research-review/INDEX.md", "# Review index\n")
    kb.write("research-review/notes.txt", "scratch\n")

    view = load_view(kb.cfg)
    assert k8_stray_files(view) == []
    assert [i.format(view) for i in kb.issues() if i.code == "K8"] == []
    assert [i.format(view) for i in validate(view) if i.code == "K8"] == []
    assert treehash.tree_digest(view) == before


def test_load_view_reads_no_state(kb):
    kb.write(".kblam/staging/F-0001-x.md", "# staged\n")
    kb.write(".kblam/review-staging/source-challenge-0001.yaml", record_text("source-challenge"))
    kb.write("research-review/INDEX.md", "# Review index\n")

    state = kb.root / ".kblam"
    before = {p.relative_to(kb.root).as_posix(): p.read_bytes()
              for p in sorted(state.rglob("*")) if p.is_file()}

    view = load_view(kb.cfg)
    after = {p.relative_to(kb.root).as_posix(): p.read_bytes()
             for p in sorted(state.rglob("*")) if p.is_file()}
    assert before == after
    assert view.records == []
    assert not [p for p in (*view.files, *view.review_files) if p.startswith(".kblam/")]


# --- the commit's view (SPEC §8 item 4) ------------------------------------------------------------


def test_a_commit_view_holds_the_index_bytes_not_the_worktrees(gkb):
    gkb.add("F-0001", "motor", CLAIM)
    git(gkb, "add", "findings")
    path = gkb.findings / "calibration" / "F-0001-motor.md"
    staged = path.read_bytes()
    path.write_bytes(staged + b"\nA later working-tree sentence.\n")

    view = load_commit_view(gkb.cfg)
    assert view.from_index
    assert view.files["findings/calibration/F-0001-motor.md"] == staged
    assert load_view(gkb.cfg).files["findings/calibration/F-0001-motor.md"] != staged
    assert "findings/calibration/F-0001-motor.md" in view.index_paths


def test_a_commit_views_has_path_reads_the_index_head_and_disk(gkb):
    """K2's existence test: the index's path first, then the last commit's (a staged deletion is gone from
    the commit), then the disk (untracked evidence is there, and the citation warning names it)."""
    gkb.add("F-0001", "motor", CLAIM)
    commit(gkb, "F-0001")
    rel = "findings/calibration/F-0001-motor.md"
    gkb.write("evidence/untracked/log.txt", "Line one.\n")

    view = load_commit_view(gkb.cfg)
    assert view.has_path(rel) and view.has_path("findings/calibration")
    assert view.has_path("evidence/untracked") and view.has_path("evidence/untracked/log.txt")
    assert not view.has_path("no/such/path")

    git(gkb, "rm", "-q", "--cached", rel)
    view = load_commit_view(gkb.cfg)
    assert not view.has_path(rel)                  # HEAD holds it; the commit drops it
    assert view.has_path("evidence/untracked")     # untracked, so the disk is what K2 reads


@pytest.mark.skipif(sys.platform == "win32", reason="needs a symlink")
def test_a_symlinked_finding_in_the_index_is_refused(gkb):
    gkb.add("F-0001", "motor", CLAIM)
    link = gkb.findings / "calibration" / "F-0002-link.md"
    os.symlink("F-0001-motor.md", link)
    git(gkb, "add", "findings/calibration/F-0002-link.md")

    with pytest.raises(CommitViewError) as exc:
        load_commit_view(gkb.cfg)
    assert "findings/calibration/F-0002-link.md is a symbolic link in the index" in str(exc.value)


@pytest.mark.skipif(sys.platform == "win32", reason="needs a symlink")
def test_a_symlinked_review_path_is_flagged_without_its_bytes(gkb):
    gkb.write("research-review/challenges/source-challenge-0001.yaml", record_text("source-challenge"))
    link = gkb.root / "research-review" / "uses" / "checked-use-0001.yaml"
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink("../challenges/source-challenge-0001.yaml", link)
    git(gkb, "add", "research-review/uses/checked-use-0001.yaml")

    view = load_commit_view(gkb.cfg)
    assert view.review_symlinks == {"research-review/uses/checked-use-0001.yaml"}
    assert "research-review/uses/checked-use-0001.yaml" not in view.review_files
    assert view.records == []  # the link target's text is not a record


def test_a_gitlink_in_the_index_is_refused(gkb):
    head = git(gkb, "rev-parse", "HEAD").stdout.decode().strip()
    git(gkb, "update-index", "--add", "--cacheinfo", f"160000,{head},findings/gl.md")

    with pytest.raises(CommitViewError) as exc:
        load_commit_view(gkb.cfg)
    assert "findings/gl.md is a gitlink (a submodule) in the index" in str(exc.value)


def test_an_unmerged_path_is_refused(gkb):
    gkb.add("F-0001", "motor", CLAIM)
    commit(gkb, "F-0001")
    path = gkb.findings / "calibration" / "F-0001-motor.md"
    git(gkb, "checkout", "-q", "-b", "other")
    path.write_bytes(path.read_bytes().replace(b"Title", b"Other title"))
    commit(gkb, "other")
    git(gkb, "checkout", "-q", "-")
    path.write_bytes(path.read_bytes().replace(b"Title", b"Main title"))
    commit(gkb, "main")
    merged = subprocess.run(["git", "-c", "user.name=kblam test", "-c", "user.email=test@example.invalid",
                             "-c", "commit.gpgsign=false", "merge", "other"], cwd=gkb.root, capture_output=True)
    assert merged.returncode != 0
    with pytest.raises(CommitViewError) as exc:
        load_commit_view(gkb.cfg)
    assert "F-0001-motor.md is staged unmerged" in str(exc.value)
    assert "git add findings/calibration/F-0001-motor.md" in str(exc.value)


def test_index_membership_folds_case_where_the_filesystem_does(gkb):
    """Windows folds case: a citation in another case still names the index's or HEAD's path, so a staged
    deletion is not excused by the disk remnant it leaves (IndexTree.holds and holds_head)."""
    if os.path.normcase("A") == "A":
        pytest.skip("this filesystem is case-sensitive; there is no fold to test")
    gkb.add("F-0001", "motor", CLAIM)
    commit(gkb, "F-0001")
    view = load_commit_view(gkb.cfg)
    assert view.index.holds("FINDINGS/Calibration/f-0001-MOTOR.md")
    assert view.index.holds("FINDINGS/Calibration")                     # the folder prefix folds too
    assert view.index.holds_head("findings/CALIBRATION/F-0001-MOTOR.md")
    assert view.has_path("FINDINGS/Calibration/f-0001-MOTOR.md")

    git(gkb, "rm", "-q", "--cached", "findings/calibration/F-0001-motor.md")
    view = load_commit_view(gkb.cfg)
    assert (gkb.root / "findings/calibration/F-0001-motor.md").is_file()
    assert not view.index.holds("FINDINGS/Calibration")
    assert view.index.holds_head("FINDINGS/Calibration")
    assert not view.has_path("FINDINGS/Calibration/f-0001-MOTOR.md")    # HEAD holds it: the commit drops it
