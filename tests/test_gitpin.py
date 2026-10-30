"""Git pins (SPEC §5.2.2 Git pins): owning_worktree, oid_length, read_blob, verify_pin, auto_pin.

Every test runs against repositories the fixtures build under tmp_path, with system and global Git
config ignored: deterministic and offline. The gitpin calls under test must never change the source
repository, which source_repo.snapshot() shows.
"""

from __future__ import annotations

import hashlib
import subprocess

import pytest

from kblam import gitpin
from kblam.gitpin import GitPin

from conftest import SOURCE_REPO, TRACE_PATH, TRACE_TEXT, SourceRepo

TRACE_BYTES = TRACE_TEXT.encode("utf-8")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- the working parts --------------------------------------------------------------------------


def test_owning_worktree_oid_length_and_read_blob(kb, source_repo):
    raw = source_repo.kb_path()
    toplevel = gitpin.owning_worktree(kb.root / raw)
    assert toplevel == source_repo.root.resolve()
    assert gitpin.oid_length(toplevel) == 40
    assert gitpin.read_blob(toplevel, source_repo.blob(TRACE_PATH)) == TRACE_BYTES
    assert gitpin.read_blob(toplevel, "0" * 40) is None


def test_no_worktree_here(kb, source_repo):
    """The KB root itself is not a repository, and a path whose directories do not exist has none."""
    assert gitpin.owning_worktree(kb.root / "evidence") is None
    assert gitpin.owning_worktree(kb.root / "gone" / "deeper" / "notes.md") is None


def test_auto_pin_on_a_clean_checkout(kb, source_repo):
    cfg = kb.cfg
    raw = source_repo.kb_path()
    pin = gitpin.auto_pin(cfg, raw, digest(TRACE_BYTES))
    assert pin == GitPin(SOURCE_REPO, source_repo.head(), source_repo.blob(TRACE_PATH))
    check = gitpin.verify_pin(cfg, raw, digest(TRACE_BYTES), pin)
    assert check.status == "ok"
    assert check.message == ""
    assert check.data == TRACE_BYTES


def test_verify_pin_holds_when_the_working_file_is_gone(kb, source_repo):
    """A pin is about the commit, so a reference stays pinned after the working file is deleted."""
    cfg = kb.cfg
    raw = source_repo.kb_path()
    (kb.root / raw).unlink()
    pin = GitPin(SOURCE_REPO, source_repo.head(), source_repo.blob(TRACE_PATH))
    check = gitpin.verify_pin(cfg, raw, digest(TRACE_BYTES), pin)
    assert check.status == "ok"
    assert check.data == TRACE_BYTES


def test_no_auto_pin_with_a_dirty_file(kb, source_repo):
    cfg = kb.cfg
    raw = source_repo.kb_path()
    source_repo.write(TRACE_PATH, TRACE_TEXT + "Row 104: written after the commit.\n")
    dirty = (kb.root / raw).read_bytes()
    assert dirty != TRACE_BYTES
    assert gitpin.auto_pin(cfg, raw, digest(dirty)) is None


def test_auto_pin_accepts_a_crlf_working_copy_of_an_lf_blob(kb, source_repo):
    """A text file whose working bytes differ from HEAD's blob only in line endings is HEAD's version:
    the CRLF working bytes pin to the LF blob, and that pin verifies against the recorded CRLF digest.
    The bytes are written, not checked out, so the machine's core.autocrlf plays no part."""
    cfg = kb.cfg
    raw = source_repo.kb_path()
    crlf = TRACE_TEXT.replace("\n", "\r\n").encode("utf-8")
    source_repo.write(TRACE_PATH, crlf)
    working = (kb.root / raw).read_bytes()
    assert working == crlf and working != TRACE_BYTES

    pin = gitpin.auto_pin(cfg, raw, digest(working))
    assert pin == GitPin(SOURCE_REPO, source_repo.head(), source_repo.blob(TRACE_PATH))
    check = gitpin.verify_pin(cfg, raw, digest(working), pin)
    assert check.status == "ok"
    assert check.data == TRACE_BYTES

    # An extra line is another version, whatever its line endings.
    source_repo.write(TRACE_PATH, crlf + b"Row 104: written after the commit.\r\n")
    assert gitpin.auto_pin(cfg, raw, digest(crlf + b"Row 104: written after the commit.\r\n")) is None


def test_auto_pin_accepts_an_lf_working_copy_of_a_crlf_blob(kb, source_repo):
    """The reverse checkout: HEAD holds the CRLF bytes and the working file the LF form of them."""
    cfg = kb.cfg
    crlf = TRACE_TEXT.replace("\n", "\r\n").encode("utf-8")
    source_repo.commit("notes/crlf.md", crlf, "crlf trace")
    raw = source_repo.kb_path("notes/crlf.md")
    source_repo.write("notes/crlf.md", TRACE_BYTES)
    assert (kb.root / raw).read_bytes() == TRACE_BYTES
    assert TRACE_BYTES != crlf

    pin = gitpin.auto_pin(cfg, raw, digest(TRACE_BYTES))
    assert pin == GitPin(SOURCE_REPO, source_repo.head(), source_repo.blob("notes/crlf.md"))
    assert gitpin.verify_pin(cfg, raw, digest(TRACE_BYTES), pin).status == "ok"


def test_no_auto_pin_for_a_binary_file_with_other_line_endings(kb, source_repo):
    """A NUL byte makes the file binary: only its exact bytes are what HEAD holds."""
    cfg = kb.cfg
    crlf = b"\x00Row 101\r\n\x00Row 102\r\n"
    source_repo.commit("notes/binary.bin", crlf, "binary")
    raw = source_repo.kb_path("notes/binary.bin")
    lf = crlf.replace(b"\r\n", b"\n")
    source_repo.write("notes/binary.bin", lf)

    assert gitpin.auto_pin(cfg, raw, digest(lf)) is None
    assert gitpin.auto_pin(cfg, raw, digest(crlf)) == \
        GitPin(SOURCE_REPO, source_repo.head(), source_repo.blob("notes/binary.bin"))


def test_no_auto_pin_for_a_file_outside_head(kb, source_repo):
    cfg = kb.cfg
    raw = source_repo.kb_path("notes/untracked.md")
    source_repo.write("notes/untracked.md", "not committed\n")
    assert gitpin.auto_pin(cfg, raw, digest(b"not committed\n")) is None


def test_no_auto_pin_without_head(kb):
    """A repository with no commit has no HEAD to pin to."""
    repo = SourceRepo(kb.root, "resources/mx-notes").init()
    repo.write(TRACE_PATH, TRACE_TEXT)
    done = subprocess.run(["git", "-C", str(repo.root), "rev-parse", "--verify", "HEAD"],
                          capture_output=True)
    assert done.returncode != 0
    assert gitpin.auto_pin(kb.cfg, f"resources/mx-notes/{TRACE_PATH}", digest(TRACE_BYTES)) is None


def test_pin_in_the_repository_itself_is_dot(kb):
    """repo "." is this repository's own worktree (SPEC §5.2.2 File references)."""
    cfg = kb.cfg
    repo = SourceRepo(kb.root, ".").init()
    repo.commit("evidence/note.md", "committed here\n", "note")
    raw = "evidence/note.md"
    sha = digest(b"committed here\n")
    pin = gitpin.auto_pin(cfg, raw, sha)
    assert pin == GitPin(".", repo.head(), repo.blob(raw))
    check = gitpin.verify_pin(cfg, raw, sha, pin)
    assert check.status == "ok"
    assert check.data == b"committed here\n"


# --- the blob a rev holds (blob_at_rev) ---------------------------------------------------------


def test_blob_at_rev_reads_head_parent_a_short_hash_a_branch_and_a_tag(kb, source_repo):
    """`--rev` reads a file as committed, never the working file: every way of naming a commit works,
    and the pin it returns is the one that commit's tree holds."""
    cfg = kb.cfg
    first = source_repo.head()
    source_repo.commit(TRACE_PATH, TRACE_TEXT + "Row 104: more\n", "more")
    target = kb.root / source_repo.kb_path()

    found = gitpin.blob_at_rev(cfg, target, "HEAD~1")
    assert (found.problem, found.repo, found.rel) == ("", SOURCE_REPO, TRACE_PATH)
    assert found.toplevel == source_repo.root.resolve()
    assert found.commit == first
    assert found.pin == GitPin(SOURCE_REPO, first, source_repo.blob(TRACE_PATH, first))
    assert found.data == TRACE_BYTES

    source_repo.git("branch", "first-version", first)
    source_repo.git("tag", "-a", "-m", "first version", "v1", first)
    for rev in (first[:8], "first-version", "v1"):
        assert gitpin.blob_at_rev(cfg, target, rev) == found


def test_blob_at_rev_in_the_repository_itself_is_dot(kb):
    """repo "." is this repository's own worktree (SPEC §5.2.2 File references)."""
    repo = SourceRepo(kb.root, ".").init()
    repo.commit("evidence/note.md", "committed here\n", "note")
    found = gitpin.blob_at_rev(kb.cfg, kb.root / "evidence/note.md", "HEAD")
    assert found.problem == "" and found.repo == "." and found.rel == "evidence/note.md"
    assert found.data == b"committed here\n"
    assert found.pin == GitPin(".", repo.head(), repo.blob("evidence/note.md"))


def test_blob_at_rev_with_no_worktree(kb):
    found = gitpin.blob_at_rev(kb.cfg, kb.root / "evidence/2026-09-22-ratio/log.txt", "HEAD")
    assert found.problem == "no_worktree"
    assert (found.repo, found.rel, found.commit, found.pin, found.data) == ("", "", "", None, None)


def test_blob_at_rev_outside_the_repository(kb):
    """A path whose worktree is above the repository root cannot be pinned: kblam would record a repo
    it cannot name from here."""
    subprocess.run(["git", "init", "-q", str(kb.root.parent)], check=True, capture_output=True)
    found = gitpin.blob_at_rev(kb.cfg, kb.root / "evidence/2026-09-22-ratio/log.txt", "HEAD")
    assert found.problem == "outside"
    assert found.toplevel == kb.root.parent.resolve()
    assert found.pin is None and found.data is None


def test_blob_at_rev_with_a_name_that_is_no_commit(kb, source_repo):
    target = kb.root / source_repo.kb_path()
    for rev in ("no-such-rev", "HEAD~99"):
        found = gitpin.blob_at_rev(kb.cfg, target, rev)
        assert found.problem == "no_commit"
        assert (found.repo, found.rel, found.commit) == (SOURCE_REPO, TRACE_PATH, "")


def test_blob_at_rev_does_not_borrow_another_repository_s_commits(kb, source_repo):
    other = SourceRepo(kb.root, "resources/mx-other").init()
    elsewhere = other.commit("notes/other.md", "elsewhere\n", "other")
    found = gitpin.blob_at_rev(kb.cfg, kb.root / source_repo.kb_path(), elsewhere)
    assert found.problem == "no_commit"


def test_blob_at_rev_absent_at_the_commit(kb, source_repo):
    """The file exists in the working tree and in a later commit, but not at this one."""
    first = source_repo.head()
    source_repo.commit("notes/late.md", "late\n", "late")
    found = gitpin.blob_at_rev(kb.cfg, kb.root / source_repo.kb_path("notes/late.md"), first)
    assert found.problem == "absent"
    assert (found.repo, found.rel, found.commit) == (SOURCE_REPO, "notes/late.md", first)


def test_blob_at_rev_refuses_a_directory_at_the_commit(kb, source_repo):
    source_repo.commit("notes/folder/keep.md", "kept\n", "folder")
    found = gitpin.blob_at_rev(kb.cfg, kb.root / source_repo.kb_path("notes/folder"), "HEAD")
    assert found.problem == "not_a_file"
    assert found.rel == "notes/folder" and found.commit == source_repo.head()


def test_blob_at_rev_refuses_a_symlink_at_the_commit(kb, source_repo):
    """Mode 120000 is a blob entry, not a file a challenge could install against. The entry goes
    straight into the index, so this needs no symlink right on Windows."""
    oid = subprocess.run(["git", "-C", str(source_repo.root), "hash-object", "-w", "--stdin"],
                         input=TRACE_PATH.encode("ascii"), capture_output=True,
                         check=True).stdout.decode("ascii").strip()
    source_repo.git("update-index", "--add", "--cacheinfo", f"120000,{oid},{TRACE_PATH}")
    source_repo.git("commit", "-q", "-m", "symlink")
    found = gitpin.blob_at_rev(kb.cfg, kb.root / source_repo.kb_path(), "HEAD")
    assert found.problem == "not_a_file"
    assert found.rel == TRACE_PATH and found.commit == source_repo.head()


def test_blob_at_rev_is_read_only(kb, source_repo):
    before = source_repo.snapshot()
    assert gitpin.blob_at_rev(kb.cfg, kb.root / source_repo.kb_path(), "HEAD").problem == ""
    assert source_repo.snapshot() == before


# --- pins verify_pin refuses --------------------------------------------------------------------


def test_verify_pin_rejects_a_blob_that_is_not_at_the_path(kb, source_repo):
    cfg = kb.cfg
    other, other_text = "notes/other.md", "other notes\n"
    source_repo.commit(other, other_text, "other")
    raw = source_repo.kb_path(other)
    wrong = GitPin(SOURCE_REPO, source_repo.head(), source_repo.blob(TRACE_PATH))
    check = gitpin.verify_pin(cfg, raw, digest(other_text.encode()), wrong)
    assert check.status == "invalid"
    assert "at" in check.message
    # The committed blob at its own path is fine: the path, not the blob, was wrong.
    right = GitPin(SOURCE_REPO, source_repo.head(), source_repo.blob(other))
    assert gitpin.verify_pin(cfg, raw, digest(other_text.encode()), right).status == "ok"


def test_verify_pin_rejects_a_blob_that_does_not_exist(kb, source_repo):
    """A forged blob ID of the right length is not in the tree at the path (it need not exist)."""
    forged = GitPin(SOURCE_REPO, source_repo.head(), "dead" * 10)
    check = gitpin.verify_pin(kb.cfg, source_repo.kb_path(), digest(TRACE_BYTES), forged)
    assert check.status == "invalid"


@pytest.mark.parametrize("oid", ["0" * 39, "0" * 41, "0" * 64, "A" * 40, "z" * 40, "", "HEAD"])
def test_verify_pin_rejects_a_bad_object_id(kb, source_repo, oid):
    """SHA-1 here: a SHA-256-length ID, a shorter one, upper case, non-hex and a name are all not IDs."""
    cfg = kb.cfg
    blob = source_repo.blob(TRACE_PATH)
    for pin in (GitPin(SOURCE_REPO, oid, blob), GitPin(SOURCE_REPO, source_repo.head(), oid)):
        check = gitpin.verify_pin(cfg, source_repo.kb_path(), digest(TRACE_BYTES), pin)
        assert check.status == "invalid"
        assert "lowercase hex" in check.message


def test_verify_pin_rejects_a_non_commit(kb, source_repo):
    cfg = kb.cfg
    raw = source_repo.kb_path()
    sha = digest(TRACE_BYTES)
    blob = source_repo.blob(TRACE_PATH)
    check = gitpin.verify_pin(cfg, raw, sha, GitPin(SOURCE_REPO, blob, blob))
    assert check.status == "invalid"
    assert "not a commit" in check.message
    tree = source_repo.git("rev-parse", "HEAD^{tree}")
    assert gitpin.verify_pin(cfg, raw, sha, GitPin(SOURCE_REPO, tree, blob)).status == "invalid"


def test_verify_pin_rejects_a_blob_with_other_bytes(kb, source_repo):
    cfg = kb.cfg
    pin = GitPin(SOURCE_REPO, source_repo.head(), source_repo.blob(TRACE_PATH))
    check = gitpin.verify_pin(cfg, source_repo.kb_path(), digest(b"not the blob\n"), pin)
    assert check.status == "invalid"
    assert "hash" in check.message


def test_verify_pin_rejects_a_refused_path(kb, source_repo):
    cfg = kb.cfg
    pin = GitPin(SOURCE_REPO, source_repo.head(), source_repo.blob(TRACE_PATH))
    for raw in ("../outside.md", "/etc/passwd", "C:/notes.md", "notes/a.md:hidden", ""):
        check = gitpin.verify_pin(cfg, raw, digest(TRACE_BYTES), pin)
        assert check.status == "invalid", raw


def test_verify_pin_rejects_a_refused_repo(kb, source_repo):
    cfg = kb.cfg
    blob = source_repo.blob(TRACE_PATH)
    for repo in ("../mx-docs", "/resources/mx-docs", "resources/mx-docs:ads"):
        check = gitpin.verify_pin(cfg, source_repo.kb_path(), digest(TRACE_BYTES),
                                  GitPin(repo, source_repo.head(), blob))
        assert check.status == "invalid", repo


def test_verify_pin_rejects_another_worktree_as_the_repo(kb, source_repo):
    """The recorded repo is a worktree, but not the one that owns the file."""
    cfg = kb.cfg
    other = SourceRepo(kb.root, "resources/mx-specs").init()
    other.commit("pinout.md", "pin 1: VCC\n", "pinout")
    pin = GitPin("resources/mx-specs", source_repo.head(), source_repo.blob(TRACE_PATH))
    check = gitpin.verify_pin(cfg, source_repo.kb_path(), digest(TRACE_BYTES), pin)
    assert check.status == "invalid"
    assert "worktree" in check.message


# --- pins that cannot be checked here are absent, not wrong -------------------------------------


def test_verify_pin_absent_when_the_repository_is_missing(kb, source_repo):
    cfg = kb.cfg
    pin = GitPin("resources/elsewhere", source_repo.head(), source_repo.blob(TRACE_PATH))
    check = gitpin.verify_pin(cfg, source_repo.kb_path(), digest(TRACE_BYTES), pin)
    assert check.status == "absent"
    assert "resources/elsewhere" in check.message


def test_verify_pin_absent_when_the_directory_is_not_a_worktree(kb, source_repo):
    cfg = kb.cfg
    (kb.root / "resources" / "mx-specs").mkdir(parents=True)
    pin = GitPin("resources/mx-specs", source_repo.head(), source_repo.blob(TRACE_PATH))
    check = gitpin.verify_pin(cfg, source_repo.kb_path(), digest(TRACE_BYTES), pin)
    assert check.status == "absent"
    assert "worktree" in check.message


def test_verify_pin_absent_when_the_commit_is_missing(kb, source_repo):
    cfg = kb.cfg
    pin = GitPin(SOURCE_REPO, "0" * 40, source_repo.blob(TRACE_PATH))
    check = gitpin.verify_pin(cfg, source_repo.kb_path(), digest(TRACE_BYTES), pin)
    assert check.status == "absent"
    assert "0" * 40 in check.message


def test_verify_pin_absent_when_the_blob_cannot_be_read(kb, source_repo):
    """read is the caller's cache (sources.SourceReader.blob); None there means the object is gone."""
    cfg = kb.cfg
    pin = GitPin(SOURCE_REPO, source_repo.head(), source_repo.blob(TRACE_PATH))
    check = gitpin.verify_pin(cfg, source_repo.kb_path(), digest(TRACE_BYTES), pin,
                              read=lambda toplevel, oid: None)
    assert check.status == "absent"
    assert check.data is None


def test_verify_pin_is_not_confused_by_a_hash_that_is_not_a_hash(kb, source_repo):
    cfg = kb.cfg
    pin = GitPin(SOURCE_REPO, source_repo.head(), source_repo.blob(TRACE_PATH))
    check = gitpin.verify_pin(cfg, source_repo.kb_path(), "0" * 64, pin)
    assert check.status == "invalid"


# --- repositories that are worktrees in their own right -----------------------------------------


def test_submodule_reports_its_own_toplevel(kb, source_repo):
    cfg = kb.cfg
    specs = SourceRepo(kb.root, "resources/mx-specs").init()
    specs.commit("MX-100/pinout.md", "pin 1: VCC\n", "pinout")
    vendor = "vendor/mx-specs"
    done = subprocess.run(
        ["git", "-C", str(source_repo.root), "-c", "protocol.file.allow=always",
         "submodule", "add", specs.root.as_posix(), vendor],
        capture_output=True, text=True, check=False)
    if done.returncode:
        pytest.skip(f"this git will not add a file-protocol submodule: {done.stderr.strip()}")
    source_repo.git("commit", "-q", "-m", "vendor the pinout")

    sub = source_repo.root / vendor
    raw = f"{SOURCE_REPO}/{vendor}/MX-100/pinout.md"
    assert (kb.root / raw).read_bytes() == b"pin 1: VCC\n"    # the submodule's checkout
    assert gitpin.owning_worktree(kb.root / raw) == sub.resolve()
    sha = digest(b"pin 1: VCC\n")
    pin = gitpin.auto_pin(cfg, raw, sha)
    # The submodule's own HEAD, not the parent's: the submodule is the file's worktree.
    assert pin == GitPin(f"{SOURCE_REPO}/{vendor}", specs.head(), specs.blob("MX-100/pinout.md"))
    assert gitpin.verify_pin(cfg, raw, sha, pin).status == "ok"
    # The parent repository is a worktree, but not this file's: invalid, not absent.
    parent_pin = GitPin(SOURCE_REPO, source_repo.head(), source_repo.blob(TRACE_PATH))
    assert gitpin.verify_pin(cfg, raw, sha, parent_pin).status == "invalid"
    # In the parent's tree the submodule is an entry of type `commit`, not a file: --rev refuses it.
    # (The submodule directory's parent is in the parent worktree, so that is the worktree asked.)
    found = gitpin.blob_at_rev(cfg, sub, "HEAD")
    assert found.problem == "not_a_file"
    assert found.rel == vendor and found.commit == source_repo.head()


def test_linked_worktree_reports_its_own_toplevel(kb, source_repo):
    cfg = kb.cfg
    linked = kb.root / "resources" / "mx-docs-alt"
    done = subprocess.run(["git", "-C", str(source_repo.root), "worktree", "add", "-q", "-b", "alt",
                           str(linked)], capture_output=True, text=True, check=False)
    if done.returncode:
        pytest.skip(f"this git will not add a linked worktree: {done.stderr.strip()}")
    raw = "resources/mx-docs-alt/" + TRACE_PATH
    assert gitpin.owning_worktree(kb.root / raw) == linked.resolve()
    pin = gitpin.auto_pin(cfg, raw, digest(TRACE_BYTES))
    assert pin == GitPin("resources/mx-docs-alt", source_repo.head(), source_repo.blob(TRACE_PATH))
    assert gitpin.verify_pin(cfg, raw, digest(TRACE_BYTES), pin).status == "ok"


# --- a SHA-256 repository -----------------------------------------------------------------------


@pytest.fixture
def sha256_repo(kb, monkeypatch):
    """A source repository using SHA-256 object IDs; skipped where this git cannot make one."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(kb.root.parent / "no-global-gitconfig"))
    repo = SourceRepo(kb.root, "resources/sha256-docs")
    try:
        repo.init("--object-format=sha256")
    except subprocess.CalledProcessError as exc:
        reason = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else str(exc.stderr)
        pytest.skip(f"this git cannot create a SHA-256 repository: {reason.strip()}")
    if repo.git("rev-parse", "--show-object-format", check=False) != "sha256":
        pytest.skip("this git ignored --object-format=sha256")
    repo.commit(TRACE_PATH, TRACE_TEXT, "trace")
    return repo


def test_sha256_repository_uses_64_hex_ids(kb, sha256_repo):
    cfg = kb.cfg
    raw = sha256_repo.kb_path()
    sha = digest(TRACE_BYTES)
    assert gitpin.oid_length(sha256_repo.root) == 64
    pin = gitpin.auto_pin(cfg, raw, sha)
    assert pin is not None
    assert pin.repo == "resources/sha256-docs"
    assert len(pin.commit) == 64 and len(pin.blob) == 64
    assert gitpin.verify_pin(cfg, raw, sha, pin).status == "ok"
    # A SHA-1-length ID is the wrong length in a SHA-256 repository.
    short = GitPin(pin.repo, pin.commit[:40], pin.blob)
    check = gitpin.verify_pin(cfg, raw, sha, short)
    assert check.status == "invalid"
    assert "64 lowercase hex" in check.message


# --- read-only ----------------------------------------------------------------------------------


def test_the_source_repository_is_unchanged(kb, source_repo):
    cfg = kb.cfg
    raw = source_repo.kb_path()
    sha = digest(TRACE_BYTES)
    before = source_repo.snapshot()
    toplevel = gitpin.owning_worktree(kb.root / raw)
    pin = gitpin.auto_pin(cfg, raw, sha)
    assert pin is not None
    assert gitpin.verify_pin(cfg, raw, sha, pin).status == "ok"
    assert gitpin.oid_length(toplevel) == 40
    assert gitpin.read_blob(toplevel, pin.blob) == TRACE_BYTES
    assert gitpin.owning_worktree(kb.root / raw) == toplevel
    found = gitpin.blob_at_rev(cfg, kb.root / raw, "HEAD")
    assert (found.problem, found.pin) == ("", pin)
    assert found.data == TRACE_BYTES
    assert source_repo.snapshot() == before
