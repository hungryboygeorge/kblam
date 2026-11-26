"""An in-memory snapshot of `findings/` and the review root, so rules can run on the tree as it is or as
it would be (SPEC §5.2.6).

`load_view` reads the working tree. `load_commit_view` reads the git index instead: `validate --commit`
judges the commit git is making, not files another agent has left unsaved (SPEC §8 item 4)."""

from __future__ import annotations

import os
import posixpath
import re
import subprocess
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path, PurePosixPath

from kblam.approval import ApprovalError
from kblam.config import Config
from kblam.finding import FILENAME_RE, Finding, parse_finding

INDEX_NAME = "INDEX.md"
SYMLINK_MODE = "120000"   # a symlink: the blob holds the link target's text, not the target file
GITLINK_MODE = "160000"   # a gitlink: a commit of another repository, not a file of this one
MODE_RE = re.compile(r"[0-7]{6}")
DRIVE_RE = re.compile(r"^[A-Za-z]:")


class CommitViewError(ApprovalError):
    """`validate --commit` cannot build the commit's view: git cannot answer, or the index holds something
    a commit of the knowledge base may not hold (an unmerged path, a symlinked finding, a gitlink). An
    ApprovalError, so the CLI's one refusal path prints it with what to do."""


@dataclass
class KBView:
    cfg: Config
    files: dict[str, bytes]                  # repo-relative POSIX path -> bytes, under cfg.findings_dir
    display: dict[str, str] = field(default_factory=dict)  # path shown in messages, when it differs
    # Results the rules derive from these files, computed once per view (like `findings`): K4, K5 and
    # K10 all need each finding's verbatim excerpts checked, and many excerpts quote one source.
    memo: dict = field(default_factory=dict, repr=False, compare=False)
    # The review root's files (SPEC §5.2): repo-relative POSIX path -> bytes, under cfg.review_dir.
    # K1-K12 and K8 see only `files`.
    review_files: dict[str, bytes] = field(default_factory=dict)
    # Paths under the review root that are symlinks: neither a record nor the index may be one (K13).
    # A flagged path need not be in review_files (a dangling link, or a link to a directory).
    review_symlinks: set[str] = field(default_factory=set)
    # The git index, when this view is the commit being made (load_commit_view); None for the working tree.
    index: IndexTree | None = field(default=None, repr=False, compare=False)

    @property
    def from_index(self) -> bool:
        """Whether this view is the commit git is making rather than the working tree."""
        return self.index is not None

    @property
    def index_paths(self) -> frozenset[str]:
        """Every path the commit's index holds, repository-relative; empty for a working-tree view."""
        return frozenset() if self.index is None else self.index.paths

    @property
    def index_path(self) -> str:
        return f"{self.cfg.findings_dir}/{INDEX_NAME}"

    def rel_to_findings(self, path: str) -> PurePosixPath:
        return PurePosixPath(path).relative_to(self.cfg.findings_dir)

    def is_finding_path(self, path: str) -> bool:
        """A finding file directly inside a topic folder; anything else is K8's business."""
        rel = self.rel_to_findings(path)
        return len(rel.parts) == 2 and FILENAME_RE.match(rel.name) is not None

    @cached_property
    def findings(self) -> list[Finding]:
        parsed = [parse_finding(p, b) for p, b in self.files.items() if self.is_finding_path(p)]
        return sorted(parsed, key=_finding_order)

    @property
    def review_index_path(self) -> str:
        return f"{self.cfg.review_dir}/{INDEX_NAME}"

    @cached_property
    def records(self) -> list:
        """Every `<review root>/<kind folder>/<name>.yaml`, parsed (records.Record), in path order.

        Whether the name is a valid ID for that folder is K13's business, not this property's.
        """
        from kblam.records import KINDS, parse_record

        folders = set(KINDS.values())
        parsed = []
        for path in sorted(self.review_files):
            rel = PurePosixPath(path).relative_to(self.cfg.review_dir)
            if len(rel.parts) == 2 and rel.parts[0] in folders and rel.name.endswith(".yaml"):
                parsed.append(parse_record(path, self.review_files[path]))
        return parsed

    def show(self, path: str) -> str:
        return self.display.get(path, path)

    def has_path(self, raw: str) -> bool:
        """Whether the tree this view describes holds `raw` as a file, or as a folder with a file under
        it (K2's evidence may name either). A working-tree view asks the disk, as `Path.exists()` does.
        A commit view asks the index: a path the last commit holds but the index does not is gone from
        the commit (a staged deletion), and a path git holds in neither is untracked, so it is read from
        the disk where it may sit (untracked evidence passes K2 here, and the commit warns about it)."""
        rel = posixpath.normpath(raw.replace("\\", "/"))
        if rel in (".", "..") or rel.startswith(("../", "/")) or DRIVE_RE.match(rel):
            return False
        if self.index is not None:
            if self.index.holds(rel):
                return True
            if self.index.holds_head(rel):
                return False
        return (self.cfg.repo_root / rel).exists()


def _finding_order(finding: Finding) -> tuple[int, str]:
    number = int(finding.file_id[2:]) if finding.file_id else 0
    return number, finding.path


def load_view(cfg: Config) -> KBView:
    files: dict[str, bytes] = {}
    base = cfg.findings_path
    if base.is_dir():
        for dirpath, _dirnames, filenames in os.walk(base):
            for name in filenames:
                full = Path(dirpath) / name
                rel = full.relative_to(cfg.repo_root).as_posix()
                files[rel] = full.read_bytes()
    review_files, review_symlinks = _load_review(cfg)
    return KBView(cfg=cfg, files=files, review_files=review_files, review_symlinks=review_symlinks)


def _load_review(cfg: Config) -> tuple[dict[str, bytes], set[str]]:
    """Every file under the review root, at any depth and whatever its name (K13 decides which of them
    are records). Directory links are not followed; every symlink is reported by path, whether or not
    its bytes are readable, and only a link to a readable file also contributes bytes."""
    files: dict[str, bytes] = {}
    symlinks: set[str] = set()
    root = cfg.review_path
    if not root.is_dir():  # absent, or not a directory: there is nothing to load
        return files, symlinks
    for dirpath, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            full = Path(dirpath) / name
            if full.is_symlink():
                symlinks.add(full.relative_to(cfg.repo_root).as_posix())
        dirnames[:] = [n for n in dirnames if not (Path(dirpath) / n).is_symlink()]
        for name in filenames:
            full = Path(dirpath) / name
            if full.is_symlink() and not full.is_file():
                continue  # dangling, or a link to a directory: reported, but it has no bytes
            files[full.relative_to(cfg.repo_root).as_posix()] = full.read_bytes()
    return files, symlinks


# --- the commit's view (SPEC §8 item 4) -----------------------------------------------------------

# `validate --commit` runs from the git pre-commit hook, so it sees the index the commit is made from:
# for `git commit -a` or `git commit <paths>`, git hands the hook a temporary index in GIT_INDEX_FILE.
# The index's blobs are what the commit will hold, line endings included; the working tree's other
# changes are another agent's business and are reported as one note, not validated.


@dataclass
class IndexTree:
    """The git index a commit would hold: every staged path and its blob, and the paths the last commit
    holds, so a path the index dropped can be told from one git never held. `cfg` is where git runs."""
    cfg: Config
    paths: frozenset[str]                     # every path the index holds, repository-relative
    oids: dict[str, str]                      # the blob paths' object IDs (a gitlink has none)
    head_paths: frozenset[str] = frozenset()  # every path HEAD's tree holds (empty without a commit)
    _folded: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    _paths_folded: set[str] | None = field(default=None, repr=False, compare=False)
    _head_folded: set[str] | None = field(default=None, repr=False, compare=False)
    _bytes: dict[str, bytes | None] = field(default_factory=dict, repr=False, compare=False)

    @staticmethod
    def _fold(path: str) -> str:
        """A path for case-insensitive comparison: Windows folds case, and git prints '/'."""
        return os.path.normcase(path).replace("\\", "/")

    def path(self, key: str) -> str | None:
        """The index path a canonical key names, or None. Keys are compared case-folded on Windows, as
        SourceReader._view_bytes compares the view's own paths."""
        if key in self.oids:
            return key
        if not self._folded:
            self._folded = {self._fold(path): path for path in self.oids}
        return self._folded.get(self._fold(key))

    def _folded_paths(self) -> set[str]:
        """The index's paths, case-folded once, for holds()."""
        if self._paths_folded is None:
            self._paths_folded = {self._fold(path) for path in self.paths}
        return self._paths_folded

    def _folded_head(self) -> set[str]:
        """HEAD's paths, case-folded once, for in_head() and holds_head()."""
        if self._head_folded is None:
            self._head_folded = {self._fold(path) for path in self.head_paths}
        return self._head_folded

    def in_head(self, key: str) -> bool:
        """Whether the last commit's tree holds the path itself."""
        if key in self.head_paths:
            return True
        return self._fold(key) in self._folded_head()

    def holds(self, rel: str) -> bool:
        """Whether the index holds the file `rel`, or a file under the folder `rel`; case-folded on
        Windows, as `path` and `in_head` fold, so a citation spelled in another case names it."""
        return _names_file(self._folded_paths(), self._fold(rel))

    def holds_head(self, rel: str) -> bool:
        """Whether HEAD's tree holds the file `rel`, or a file under the folder `rel`; case-folded on
        Windows, as `holds`."""
        return _names_file(self._folded_head(), self._fold(rel))

    def blob(self, path: str) -> bytes | None:
        """The blob's bytes, read from git once per path; None when git has no blob there."""
        if path not in self._bytes:
            from kblam.store import GitUnavailable, blobs  # avoid an import cycle: store imports this module

            try:
                self._bytes[path] = blobs(self.cfg, [self.oids[path].encode("ascii")])[0]
            except GitUnavailable as exc:
                raise CommitViewError(f"git could not read the staged bytes of {path} ({exc}), so the commit "
                                      f"cannot be validated") from None
        return self._bytes[path]


def _names_file(paths, rel: str) -> bool:
    """Whether `paths` holds `rel` itself, or a path under the folder `rel` (both as given; IndexTree.holds
    and holds_head fold them first)."""
    prefix = rel.rstrip("/") + "/"
    return rel in paths or any(path.startswith(prefix) for path in paths)


def load_commit_view(cfg: Config) -> KBView:
    """The view of the commit being made: every file under `findings/` and the review root as the git
    index holds it (SPEC §8 item 4, "What is validated"). The last commit's paths are recorded too, so
    a staged deletion can be told from a path git never held. Raises CommitViewError when git cannot
    answer, an entry is unmerged, a finding is a symlink, or an entry is a gitlink.

    The index's paths are relative to the repository root (git runs there). A symlink under the review
    root is flagged, as the working-tree loader flags one; its bytes are the link target's text, not the
    target file's, so no record is parsed from them."""
    entries = _index_entries(cfg)
    findings_root = cfg.findings_dir.rstrip("/") + "/"
    review_root = cfg.review_dir.rstrip("/") + "/"
    wanted: dict[str, str] = {}                 # path -> blob OID, for the two roots
    review_symlinks: set[str] = set()
    paths: set[str] = set()
    oids: dict[str, str] = {}
    for mode, oid, stage, path in entries:
        if stage != "0":
            raise CommitViewError(
                f"{path} is staged unmerged (stage {stage}): the commit cannot hold a path with several "
                f"versions. Resolve the conflict (git status names it), git add {path}, then commit again")
        paths.add(path)
        if mode != GITLINK_MODE:
            oids[path] = oid
        if path.startswith(findings_root):
            where = "findings"
        elif path.startswith(review_root):
            where = "review"
        else:
            continue
        if mode == GITLINK_MODE:
            raise CommitViewError(
                f"{path} is a gitlink (a submodule) in the index: a commit of the knowledge base holds "
                f"plain files, not another repository's commit. Replace it with the file itself, or leave "
                f"it out of the commit")
        if mode == SYMLINK_MODE:
            if where == "review":
                review_symlinks.add(path)   # K13 reports it; its bytes are the link target's text
                continue
            raise CommitViewError(
                f"{path} is a symbolic link in the index: a finding must be a regular file committed in "
                f"this repository, so the commit cannot hold the link. Replace it with the file itself "
                f"(git rm --cached {path}, then git add the file)")
        wanted[path] = oid
    return _commit_view(cfg, wanted, review_symlinks, frozenset(paths), oids, _head_paths(cfg))


def _commit_view(cfg: Config, wanted: dict[str, str], review_symlinks: set[str], paths: frozenset[str],
                 oids: dict[str, str], head_paths: frozenset[str]) -> KBView:
    """The KBView of the index entries `wanted`, reading each distinct blob once."""
    from kblam.store import GitUnavailable, blobs  # avoid an import cycle: store imports this module

    read = sorted(set(wanted.values()))
    try:
        data = dict(zip(read, blobs(cfg, [oid.encode("ascii") for oid in read])))
    except GitUnavailable as exc:
        raise CommitViewError(f"git could not read the commit's staged bytes ({exc}), so the commit cannot "
                              f"be validated") from None
    findings_root = cfg.findings_dir.rstrip("/") + "/"
    files: dict[str, bytes] = {}
    review_files: dict[str, bytes] = {}
    for path, oid in wanted.items():
        blob = data[oid]
        if blob is None:
            raise CommitViewError(f"git could not read {path}'s staged bytes ({oid}); the commit cannot be "
                                  f"validated")
        (files if path.startswith(findings_root) else review_files)[path] = blob
    index = IndexTree(cfg=cfg, paths=paths, oids=oids, head_paths=head_paths)
    return KBView(cfg=cfg, files=files, review_files=review_files, review_symlinks=review_symlinks,
                  index=index)


# --- git -------------------------------------------------------------------------------------------


def _run(cfg: Config, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", *args], cwd=cfg.repo_root, capture_output=True)
    except OSError as exc:
        raise CommitViewError(
            f"cannot run git ({exc.strerror}), so the commit cannot be checked; kblam validate --commit is "
            f"what the git pre-commit hook runs, in a git work tree") from None


def _git(cfg: Config, *args: str) -> bytes:
    """git's standard output; CommitViewError with what to do when it fails."""
    done = _run(cfg, *args)
    if done.returncode != 0:
        name = next((a for a in args if not a.startswith("-")), "")
        lines = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise CommitViewError(
            f"git {name} failed ({lines[-1] if lines else f'exit {done.returncode}'}), so the commit cannot "
            f"be checked; kblam validate --commit is what the git pre-commit hook runs, in a git work tree")
    return done.stdout


def _index_entries(cfg: Config) -> list[tuple[str, str, str, str]]:
    """Every index entry as (mode, blob OID, stage, repository-relative path), `git ls-files -s -z`.

    git runs in cfg.repo_root, so it prints the paths relative to that directory: `<mode> SP <oid> SP
    <stage> TAB <path> NUL`, a path NUL-terminated and never quoted."""
    out = _git(cfg, "--no-optional-locks", "ls-files", "-s", "-z")
    entries = []
    for raw in out.split(b"\0"):
        if not raw:
            continue
        entry = _index_entry(raw.decode("utf-8", "replace"))
        if entry is None:
            raise CommitViewError(f"git printed an index entry kblam cannot read ({raw!r})")
        entries.append(entry)
    return entries


def _index_entry(field: str) -> tuple[str, str, str, str] | None:
    meta, tab, path = field.partition("\t")
    parts = meta.split(" ")
    if not tab or not path or len(parts) != 3 or not MODE_RE.fullmatch(parts[0]) or parts[2] not in ("0", "1",
                                                                                                   "2", "3"):
        return None
    return parts[0], parts[1], parts[2], path


def _head_paths(cfg: Config) -> frozenset[str]:
    """Every path HEAD's tree holds, repository-relative; empty when there is no commit yet. `ls-tree -r`
    runs in cfg.repo_root, so it prints paths relative to that directory."""
    if _run(cfg, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").returncode != 0:
        return frozenset()
    out = _git(cfg, "--no-optional-locks", "ls-tree", "-r", "-z", "--name-only", "HEAD")
    return frozenset(path for path in out.decode("utf-8", "replace").split("\0") if path)
