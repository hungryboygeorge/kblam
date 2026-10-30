"""Git pins of file references (SPEC §5.2.2 Git pins).

Read-only: kblam never checks out, writes or stages anything in a source repository. Every git call
is `subprocess.run(["git", "-C", <dir>, ...], check=False, capture_output=True)`.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from kblam import paths
from kblam.config import Config

HEX_RE = re.compile(r"[0-9a-f]+")


@dataclass(frozen=True)
class GitPin:
    repo: str      # the owning worktree's toplevel relative to the repository root, POSIX; "." for itself
    commit: str    # lowercase hex, 40 (SHA-1) or 64 (SHA-256)
    blob: str


@dataclass(frozen=True)
class PinCheck:
    """What verify_pin found.

    ok: the whole relationship verified; `data` holds the blob's bytes, which hash to sha256.
    absent: the pin may be right but cannot be checked here: the repo directory is missing or is not a
      Git worktree, or the commit or blob object is missing. The reference is then unavailable (SPEC
      §5.2.2 resolver), not structurally wrong. `message` says what is missing.
    invalid: the pin is wrong: `repo` is not the file's owning worktree, an object ID has the wrong
      length or is not lowercase hex, the commit object is not a commit, the commit's tree does not
      hold `blob` at the path, or the blob's bytes do not hash to sha256. A K13 structural error;
      `message` says which.
    """
    status: str            # "ok" | "absent" | "invalid"
    message: str = ""
    data: bytes | None = None


def _git(directory: Path, *args: str) -> subprocess.CompletedProcess:
    """One git command. Nothing kblam runs through here writes to a repository (SPEC §5.2.2)."""
    return subprocess.run(["git", "-C", str(directory), *args], check=False, capture_output=True)


def _out(done: subprocess.CompletedProcess) -> str:
    """A single-value command's stdout as text, without the newline. git prints repository paths as
    UTF-8; surrogateescape keeps a path that is not valid UTF-8 round-trippable on POSIX."""
    return done.stdout.decode("utf-8", "surrogateescape").strip()


def _same(left: Path, right: Path) -> bool:
    """Path equality, case-folded on Windows (SPEC §5.2.2 Paths)."""
    return os.path.normcase(str(left)) == os.path.normcase(str(right))


def _under(path: Path, base: Path) -> str | None:
    """`path` relative to `base` as a POSIX path, or None when path is not under base; "" when they are
    the same directory. Case-folded on Windows (SPEC §5.2.2 Paths)."""
    full, root = str(path), str(base)
    folded, prefix = os.path.normcase(full), os.path.normcase(root).rstrip(os.sep) + os.sep
    if folded == os.path.normcase(root):
        return ""
    if not folded.startswith(prefix):
        return None
    return Path(full[len(prefix):]).as_posix()


def _existing(directory: Path) -> Path | None:
    """The nearest existing directory at or above `directory`, as a resolved Path, or None."""
    directory = directory.resolve()
    while not directory.is_dir():
        if directory.parent == directory:
            return None
        directory = directory.parent
    return directory


def _toplevel_in(directory: Path) -> Path | None:
    """`git -C <directory> rev-parse --show-toplevel`: the toplevel as a resolved Path, or None when
    that directory is in no worktree."""
    done = _git(directory, "rev-parse", "--show-toplevel")
    if done.returncode:
        return None
    text = _out(done)
    return Path(text).resolve() if text else None


def _tree_entry(toplevel: Path, commit: str, rel: str) -> tuple[str, str, str] | None:
    """The (mode, object type, object ID) that `git ls-tree -z <commit> -- <rel>` maps `rel` to, or None
    when that tree holds no entry there. A symlink is a blob entry whose mode is `120000`."""
    done = _git(toplevel, "ls-tree", "-z", commit, "--", rel)
    if done.returncode:
        return None
    entry = done.stdout.split(b"\x00", 1)[0]
    meta, _, _path = entry.partition(b"\t")     # "<mode> <type> <oid>\t<path>" (SPEC §5.2.2)
    fields = meta.split(b" ")
    if len(fields) != 3:
        return None
    return (fields[0].decode("ascii"), fields[1].decode("ascii"), fields[2].decode("ascii"))


def _tree_blob(toplevel: Path, commit: str, rel: str) -> str | None:
    """The blob object ID that `git ls-tree -z <commit> -- <rel>` maps `rel` to, or None when that tree
    holds no blob there: no entry at all, a directory, or a submodule (an entry of type `commit`)."""
    found = _tree_entry(toplevel, commit, rel)
    if found is None or found[1] != "blob":
        return None
    return found[2]


def owning_worktree(path: Path) -> Path | None:
    """`git -C <dir> rev-parse --show-toplevel`, run in the nearest existing directory at or above
    path.parent: the toplevel as a resolved Path, or None if that directory is in no worktree. Nested
    repositories, submodules and linked worktrees are their own toplevel (their `.git` may be a file)."""
    directory = _existing(path.parent)
    return None if directory is None else _toplevel_in(directory)


def oid_length(toplevel: Path) -> int:
    """40 or 64, from `git -C <toplevel> rev-parse --show-object-format` (sha1 or sha256); 40 when this
    git does not know the option."""
    done = _git(toplevel, "rev-parse", "--show-object-format")
    return 64 if not done.returncode and _out(done) == "sha256" else 40


def _object_type(toplevel: Path, oid: str) -> str | None:
    """`git -C <toplevel> cat-file -t <oid>`: the object's type, or None when it is not there."""
    done = _git(toplevel, "cat-file", "-t", oid)
    return None if done.returncode else _out(done)


class PinQueries:
    """The git questions verify_pin asks, each asked once per instance and its answer kept, None
    included. A sources.SourceReader holds one, so each is asked once per validation, as each blob is
    read once (SPEC §5.2.6); verify_pin without one asks them afresh."""

    def __init__(self) -> None:
        self._answers: dict = {}

    def _once(self, question: tuple, ask):
        if question not in self._answers:
            self._answers[question] = ask()
        return self._answers[question]

    def toplevel_in(self, directory: Path) -> Path | None:
        return self._once(("toplevel", str(directory)), lambda: _toplevel_in(directory))

    def owning_worktree(self, path: Path) -> Path | None:
        directory = _existing(path.parent)
        return None if directory is None else self.toplevel_in(directory)

    def oid_length(self, toplevel: Path) -> int:
        return self._once(("oid_length", str(toplevel)), lambda: oid_length(toplevel))

    def object_type(self, toplevel: Path, oid: str) -> str | None:
        return self._once(("type", str(toplevel), oid), lambda: _object_type(toplevel, oid))

    def tree_blob(self, toplevel: Path, commit: str, rel: str) -> str | None:
        return self._once(("tree_blob", str(toplevel), commit, rel), lambda: _tree_blob(toplevel, commit, rel))


def read_blob(toplevel: Path, blob: str) -> bytes | None:
    """`git -C <toplevel> cat-file blob <blob>`: the raw blob bytes (no filters), or None if absent."""
    done = _git(toplevel, "cat-file", "blob", blob)
    return done.stdout if not done.returncode else None


@dataclass(frozen=True)
class RevBlob:
    """What blob_at_rev found. problem is "" when `pin` and `data` are set; otherwise one of
    "no_worktree" (the path is in no Git worktree), "outside" (its worktree is not at or below the
    repository root), "no_commit" (rev names no commit there), "absent" (the commit's tree has no entry
    at the path), "not_a_file" (the entry is a directory, a symlink or a submodule)."""
    problem: str
    repo: str = ""        # the pin's repo value ("." for the repository itself), when the worktree is known
    toplevel: Path | None = None
    rel: str = ""         # the path inside that worktree, POSIX
    commit: str = ""      # full lowercase hex, when rev resolved
    pin: GitPin | None = None
    data: bytes | None = None


def blob_at_rev(cfg: Config, target: Path, rev: str) -> RevBlob:
    """The blob `target` holds at `rev` in its own Git worktree, read through git only: no working file
    is consulted, so it may differ, be missing, or be a directory. `rev` is anything git resolves to a
    commit there (a hash, a branch, a tag or HEAD~N). The problems RevBlob names are refused by the
    caller; with none, `pin` is the GitPin to record and `data` the blob's bytes."""
    toplevel = owning_worktree(target)
    if toplevel is None:
        return RevBlob("no_worktree")
    repo = _under(toplevel, cfg.repo_root.resolve())
    if repo is None:
        return RevBlob("outside", toplevel=toplevel)
    rel = _under(target, toplevel)
    if not rel:
        return RevBlob("not_a_file", repo=repo or ".", toplevel=toplevel)
    done = _git(toplevel, "rev-parse", "--verify", "-q", "--end-of-options", f"{rev}^{{commit}}")
    commit = _out(done) if not done.returncode else ""
    if not commit:
        return RevBlob("no_commit", repo=repo or ".", toplevel=toplevel, rel=rel)
    found = _tree_entry(toplevel, commit, rel)
    if found is None:
        return RevBlob("absent", repo=repo or ".", toplevel=toplevel, rel=rel, commit=commit)
    mode, kind, oid = found
    if kind != "blob" or mode == "120000":      # a directory, a submodule, or a symlink
        return RevBlob("not_a_file", repo=repo or ".", toplevel=toplevel, rel=rel, commit=commit)
    data = read_blob(toplevel, oid)
    if data is None:
        return RevBlob("absent", repo=repo or ".", toplevel=toplevel, rel=rel, commit=commit)
    return RevBlob("", repo=repo or ".", toplevel=toplevel, rel=rel, commit=commit,
                   pin=GitPin(repo or ".", commit, oid), data=data)


def _digest_matches(data: bytes, sha256: str) -> bool:
    """sources.digest_matches, imported at call time: sources imports this module at load, so the shared
    predicate cannot be imported at the top without a cycle. A blob whose bytes differ from a text
    file's only in line endings still holds the recorded bytes (the CRLF checkout of an LF blob)."""
    from kblam.sources import digest_matches
    return digest_matches(data, sha256)


def verify_pin(cfg: Config, raw_path: str, sha256: str, pin: GitPin, *,
               read: Callable[[Path, str], bytes | None] = read_blob,
               queries: PinQueries | None = None) -> PinCheck:
    """Verify a stored pin (SPEC §5.2.2): cfg.repo_root / pin.repo is the owning worktree of the resolved
    path (paths.resolve); both IDs are lowercase hex of oid_length's length; `cat-file -t <commit>` prints
    commit; `ls-tree <commit> -- <path relative to the toplevel>` maps the path to `blob`; and
    `read(toplevel, blob)` hashes to sha256, line endings aside for a text file (sources.digest_matches).
    Callers pass `read` and `queries` to share caches
    (sources.SourceReader.blob and .pin_queries). A raw_path that paths refuses is invalid."""
    queries = queries if queries is not None else PinQueries()
    try:
        target = paths.resolve(cfg, raw_path)
    except paths.PathRefused as exc:
        return PinCheck("invalid", f"path {raw_path!r}: {exc}")
    if not isinstance(pin.repo, str):
        return PinCheck("invalid", f"repo {pin.repo!r} is not a path")
    try:
        recorded = paths.resolve(cfg, pin.repo)
    except paths.PathRefused as exc:
        return PinCheck("invalid", f"repo {pin.repo!r}: {exc}")
    if not recorded.is_dir():
        return PinCheck("absent", f"the repository {pin.repo} is not here")
    toplevel = queries.toplevel_in(recorded)
    if toplevel is None or not _same(toplevel, recorded):
        return PinCheck("absent", f"{pin.repo} is not the top level of a Git worktree")
    owner = queries.owning_worktree(target)
    if owner is None or not _same(owner, recorded):
        return PinCheck("invalid", f"{pin.repo} is not the worktree that owns {raw_path}")
    length = queries.oid_length(toplevel)
    for name, oid in (("commit", pin.commit), ("blob", pin.blob)):
        if not isinstance(oid, str) or len(oid) != length or HEX_RE.fullmatch(oid) is None:
            return PinCheck("invalid", f"{name} {oid!r} is not {length} lowercase hex digits")
    kind = queries.object_type(toplevel, pin.commit)
    if kind is None:
        return PinCheck("absent", f"commit {pin.commit} is not in {pin.repo}")
    if kind != "commit":
        return PinCheck("invalid", f"{pin.commit} is a {kind}, not a commit")
    rel = _under(target, toplevel)
    if not rel:
        return PinCheck("invalid", f"{raw_path} is the worktree itself, not a file in it")
    found = queries.tree_blob(toplevel, pin.commit, rel)
    if found is None:
        return PinCheck("invalid", f"the tree of {pin.commit} holds no blob at {rel}")
    if found != pin.blob:
        return PinCheck("invalid", f"the tree of {pin.commit} holds {found} at {rel}, not {pin.blob}")
    data = read(toplevel, pin.blob)
    if data is None:
        return PinCheck("absent", f"blob {pin.blob} is not in {pin.repo}")
    if not _digest_matches(data, sha256):
        return PinCheck("invalid", f"blob {pin.blob} does not hash to {sha256}")
    return PinCheck("ok", "", data)


def auto_pin(cfg: Config, raw_path: str, sha256: str, *,
             read: Callable[[Path, str], bytes | None] = read_blob) -> GitPin | None:
    """The pin to record for a file, or None: the owning worktree's HEAD commit, when HEAD's tree holds a
    blob at the path whose bytes hash to `sha256`, line endings aside for a text file
    (sources.digest_matches). `challenge new`, basis entries and `--evidence` pass the working file's
    sha256; `challenge pin` passes source.sha256. None when the file is in no worktree, is not in HEAD's
    tree, has other bytes there (a dirty file), or there is no HEAD."""
    try:
        target = paths.resolve(cfg, raw_path)
    except paths.PathRefused:
        return None
    toplevel = owning_worktree(target)
    if toplevel is None:
        return None
    repo = _under(toplevel, cfg.repo_root.resolve())
    if repo is None:
        return None
    rel = _under(target, toplevel)
    if not rel:
        return None
    head = _git(toplevel, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    commit = _out(head) if not head.returncode else ""
    if not commit:
        return None
    blob = _tree_blob(toplevel, commit, rel)
    if blob is None:
        return None
    data = read(toplevel, blob)
    if data is None or not _digest_matches(data, sha256):
        return None
    return GitPin(repo or ".", commit, blob)
