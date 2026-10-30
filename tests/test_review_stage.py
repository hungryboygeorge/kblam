"""Staging and reading review records (SPEC §5.2.5): `challenge new/edit/show/uses`, `task
new/edit/show`, `use review` and `review list`. Offline, deterministic: dates come from a fixed
_today, and the source of a challenge is a nested Git repository built by the source_repo fixture."""

from __future__ import annotations

import datetime
import hashlib
import json
import shlex
import shutil
import subprocess

import pytest

from conftest import (KBLAM_TOML, NO_EMBEDDINGS, PROMPT_TOML, SOURCE_REPO, TRACE_PATH, TRACE_TEXT,
                      SourceRepo, dump_record, record_data)
from kblam import cli, journal, k13, k14, matching, records, review_stage, writes
from kblam.decisions import subject_digest
from kblam.finding import fingerprint
from kblam.review_index import generate_review_index
from kblam.sources import sha256_hex
from kblam.store import StoreError
from kblam.view import load_view

from test_k14 import (CLAIM, LINE3, NEW_TEXT, REVIEW, TRACE, add_finding, deciding,
                      put as install_record, quoted, scene, sc, use)

TODAY = datetime.date(2026, 9, 28)
SC_DIR = f"{REVIEW}/{records.KINDS['source-challenge']}"
CT_DIR = f"{REVIEW}/{records.KINDS['claim-task']}"
CU_DIR = f"{REVIEW}/{records.KINDS['checked-use']}"
STAGING = ".kblam/review-staging"
RECEIPTS = ".kblam/review-receipts"
LINE2 = "Row 101: bytes 0x3A 0x3B"           # TRACE_TEXT line 2
WORD = "the two bytes are equal"             # TRACE_TEXT line 3, the assertion of sc()


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    """Every staged `created` is TODAY, so the receipts can be compared exactly."""
    monkeypatch.setattr(review_stage, "_today", lambda: TODAY)


# --- helpers ------------------------------------------------------------------------------------


def sha(data: str | bytes) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


def parse(path) -> records.Record:
    """The staged file kblam wrote, as a parsed record: it parses, and staging accepts every blank."""
    rec = records.parse_record(f"{STAGING}/{path.name}", path.read_bytes())
    assert rec.data is not None, rec.error
    assert records.schema_issues(rec, staged=True) == []
    return rec


def staged(path) -> dict:
    return parse(path).data


def receipt(kb, name: str) -> dict:
    return json.loads((kb.root / RECEIPTS / name).read_text(encoding="utf-8"))


def receipt_names(kb) -> list[str]:
    return sorted(p.name for p in (kb.root / RECEIPTS).iterdir())


def installed(kb, kind: str, data: dict) -> None:
    """Write a record straight into the review root (fixture setup: put is review_write's, U17)."""
    install_record(kb, kind, data)


def ct(kb, status: str = "open", *, rec_id: str = "claim-task-0001", fid: str = "F-0001") -> dict:
    """A task bound to the finding as it is now, with the decision `status` needs."""
    finding = next(f for f in load_view(kb.cfg).findings if f.file_id == fid)
    return deciding("claim-task", record_data("claim-task", rec_id, status=status, finding=fid,
                                      claim_fingerprint=fingerprint(finding, kb.cfg.scope_separator),
                                      base_file_sha256=sha256_hex(finding.raw)))


def assert_nothing_staged(kb, name: str) -> None:
    assert not (kb.root / STAGING / name).exists()
    assert not (kb.root / RECEIPTS / f"{name}.json").exists()


# --- allocation ---------------------------------------------------------------------------------


def test_allocation_stays_above_every_place_a_number_is_kept(kb):
    kb.write(f"{SC_DIR}/source-challenge-0003.yaml", "junk\n")
    kb.write(f"{REVIEW}/elsewhere/source-challenge-0004.yaml", "junk\n")      # any folder under the review root
    kb.write(f"{STAGING}/source-challenge-0005.yaml", "junk\n")
    kb.write(".kblam/review-ids", json.dumps(["source-challenge-0006"]))
    kb.write(f"{RECEIPTS}/source-challenge-0007.json", "{}")
    assert review_stage.allocate_record_id(kb.cfg, "source-challenge") == "source-challenge-0008"


def test_allocation_counts_a_record_file_at_any_depth_or_name_position(kb):
    kb.write(f"{SC_DIR}/older/source-challenge-0042.yaml", "junk\n")
    assert review_stage.allocate_record_id(kb.cfg, "source-challenge") == "source-challenge-0043"


def test_allocation_is_per_prefix(kb):
    kb.write(f"{STAGING}/claim-task-0009.yaml", "junk\n")
    kb.write(f"{RECEIPTS}/checked-use-0004.json", "{}")
    assert review_stage.allocate_record_id(kb.cfg, "source-challenge") == "source-challenge-0001"
    assert review_stage.allocate_record_id(kb.cfg, "claim-task") == "claim-task-0010"
    assert review_stage.allocate_record_id(kb.cfg, "checked-use") == "checked-use-0005"


def test_a_gap_in_the_numbering_is_kept(kb):
    kb.write(f"{SC_DIR}/source-challenge-0004.yaml", "junk\n")
    kb.write(f"{STAGING}/source-challenge-0002.yaml", "junk\n")
    assert review_stage.allocate_record_id(kb.cfg, "source-challenge") == "source-challenge-0005"


def test_four_digits_becomes_five_after_9999(kb):
    kb.write(f"{SC_DIR}/source-challenge-9999.yaml", "junk\n")
    assert review_stage.allocate_record_id(kb.cfg, "source-challenge") == "source-challenge-10000"


def test_an_edit_base_receipt_keeps_the_number_too(kb):
    kb.write(f"{RECEIPTS}/source-challenge-0011.edit-base.json", "{}")
    assert review_stage.allocate_record_id(kb.cfg, "source-challenge") == "source-challenge-0012"


def test_a_name_that_is_no_id_is_ignored_rather_than_crashing_allocation(kb):
    for name in ("source-challenge-abc.json", "source-challenge-.json", "source-challenge-0001x.json",
                 "source-challenge-0002.yaml.bak"):
        kb.write(f"{RECEIPTS}/{name}", "{}")
    kb.write(".kblam/review-ids",
             json.dumps(["source-challenge-x", "source-challenge-0007", "claim-task-0003",
                         "source-challenge-"]))
    kb.write(f"{STAGING}/source-challenge-0005.yaml", "junk\n")
    assert review_stage.allocate_record_id(kb.cfg, "source-challenge") == "source-challenge-0008"
    assert review_stage.allocate_record_id(kb.cfg, "claim-task") == "claim-task-0004"


def test_an_unknown_prefix_is_refused(kb):
    with pytest.raises(StoreError, match="is not a record kind"):
        review_stage.allocate_record_id(kb.cfg, "F")


def test_an_unreadable_registry_refuses_allocation(kb):
    kb.write(".kblam/review-ids", "this is not json")
    with pytest.raises(StoreError, match="cannot be read"):
        review_stage.allocate_record_id(kb.cfg, "source-challenge")


# --- challenge new ------------------------------------------------------------------------------


def test_challenge_new_pins_a_committed_source_and_writes_the_receipt(kb, source_repo):
    path = review_stage.challenge_new(kb.cfg, source_repo.kb_path(), (2, 2), "researcher-a")
    assert path == kb.root / STAGING / "source-challenge-0001.yaml"
    rec = parse(path)
    assert list(rec.data) == list(records.KEYS["source-challenge"])
    source = rec.data["source"]
    assert source == {"path": TRACE, "sha256": sha(TRACE_TEXT), "repo": SOURCE_REPO,
                      "commit": source_repo.head(), "blob": source_repo.blob(TRACE_PATH),
                      "snapshot": None,
                      "assertion": {"lines": [2, 2], "text": LINE2, "sha256": sha(LINE2),
                                    "occurrence": 1}}
    assert rec.data["created"] == "2026-09-28"
    assert rec.data["creator"] == "researcher-a"
    assert rec.data["status"] == "open"
    assert (rec.data["proposition"], rec.data["scope"], rec.data["classification"],
            rec.data["basis"], rec.data["usable"], rec.data["limits"],
            rec.data["linked_findings"], rec.data["decisions"]) == ("", [], "", [], "", "", [], [])
    assert receipt(kb, "source-challenge-0001.json") == {
        "id": "source-challenge-0001", "created": "2026-09-28", "creator": "researcher-a",
        "source": {key: source[key] for key in records.REF_KEYS},
        "captured": {"lines": [2, 2], "text": LINE2}}


def test_a_dirty_working_file_stays_provisional(kb, source_repo):
    source_repo.write(TRACE_PATH, TRACE_TEXT + "Row 104: more\n")
    data = staged(review_stage.challenge_new(kb.cfg, TRACE, (2, 2), "researcher-a"))
    assert data["source"]["sha256"] == sha(TRACE_TEXT + "Row 104: more\n")
    assert (data["source"]["repo"], data["source"]["commit"], data["source"]["blob"]) == (None,) * 3


def test_a_crlf_working_file_is_captured_as_lf_text_and_pins_to_head(kb, source_repo):
    """The recorded sha256 stays the raw CRLF file's; the pin is HEAD's LF blob, which holds the same
    bytes line endings aside, so the source is not provisional."""
    crlf = TRACE_TEXT.replace("\n", "\r\n")
    source_repo.write(TRACE_PATH, crlf)
    data = staged(review_stage.challenge_new(kb.cfg, TRACE, (1, 4), "researcher-a"))
    assert data["source"]["sha256"] == sha(crlf)
    assert (data["source"]["repo"], data["source"]["commit"], data["source"]["blob"]) == \
        (SOURCE_REPO, source_repo.head(), source_repo.blob(TRACE_PATH))
    assert data["source"]["assertion"]["text"] == TRACE_TEXT.rstrip("\n")


def test_the_captured_text_is_the_lines_without_a_final_newline(kb, source_repo):
    data = staged(review_stage.challenge_new(kb.cfg, TRACE, (2, 3), "researcher-a"))
    captured = "Row 101: bytes 0x3A 0x3B\nRow 102: bytes 0x3A 0x3B; the two bytes are equal."
    assert data["source"]["assertion"]["text"] == captured
    assert not captured.endswith("\n")
    assert data["source"]["assertion"]["sha256"] == sha(captured)


def test_the_occurrence_counts_overlapping_matches_in_the_whole_source(kb, source_repo):
    source_repo.commit("notes/overlap.md", "abababa\nababa\n")
    path_text = source_repo.kb_path("notes/overlap.md")
    data = staged(review_stage.challenge_new(kb.cfg, path_text, (2, 2), "researcher-a"))
    # "ababa" starts at 0, 2 (overlapping) and 8; the one within line 2 is the third.
    assert data["source"]["assertion"] == {"lines": [2, 2], "text": "ababa", "sha256": sha("ababa"),
                                           "occurrence": 3}


def test_an_ambiguous_assertion_is_refused_with_matching_s_own_message(kb, source_repo, monkeypatch):
    # The captured text is exactly the lines' span, so assertion_match finds one match for it; the
    # refusal path is what carries matching's wording through when it does not (put's narrowing case).
    message = "the assertion text occurs 2 times within lines 2-2; narrow it to one"
    monkeypatch.setattr(review_stage.matching, "assertion_match", lambda *args, **kwargs: message)
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, TRACE, (2, 2), "researcher-a")
    assert str(exc.value) == message
    assert_nothing_staged(kb, "source-challenge-0001")


def test_a_range_that_holds_no_text_is_refused(kb):
    kb.write("blank.md", "Row one\n   \nRow three\n")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, "blank.md", (2, 2), "researcher-a")
    assert str(exc.value) == "lines 2-2 hold no text to challenge"
    kb.write("empty.md", "")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, "empty.md", (1, 1), "researcher-a")
    assert str(exc.value) == "lines 1-1 hold no text to challenge"
    assert_nothing_staged(kb, "source-challenge-0001")


def test_lines_outside_the_source_are_refused_with_matching_s_message(kb, source_repo):
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, TRACE, (2, 9), "researcher-a")
    assert str(exc.value) == "lines 2-9 are outside the source (it has 4 lines)"
    assert_nothing_staged(kb, "source-challenge-0001")


def test_a_line_range_that_is_not_a_b_range_is_refused(kb, source_repo):
    for bad in ((3, 2), (0, 1), 3, (1, 2, 3)):
        with pytest.raises(StoreError, match="must be A-B"):
            review_stage.challenge_new(kb.cfg, TRACE, bad, "researcher-a")


@pytest.mark.parametrize("data", [b"\x00\x01binary", b"\xff\xfe\xfd"])
def test_a_binary_source_is_refused(kb, source_repo, data):
    source_repo.commit("notes/blob.bin", data)
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, source_repo.kb_path("notes/blob.bin"), (1, 1), "reviewer-a")
    assert str(exc.value) == "a binary source cannot be challenged in schema 1"
    assert_nothing_staged(kb, "source-challenge-0001")


@pytest.mark.parametrize("rel", [f"{SC_DIR}/source-challenge-0001.yaml", ".kblam/tree.hash", "history/old.md",
                                 "findings/calibration/F-0001-ratio.md"])
def test_a_protected_path_is_never_a_source(kb, rel):
    kb.write(rel, "text\n")
    with pytest.raises(StoreError, match="is never a source"):
        review_stage.challenge_new(kb.cfg, rel, (1, 1), "researcher-a")


def test_a_directory_and_a_missing_file_are_refused(kb):
    with pytest.raises(StoreError, match="evidence is a directory, not a file"):
        review_stage.challenge_new(kb.cfg, "evidence", (1, 1), "researcher-a")
    with pytest.raises(StoreError, match="evidence/nope.md does not exist"):
        review_stage.challenge_new(kb.cfg, "evidence/nope.md", (1, 1), "researcher-a")
    assert not (kb.root / STAGING).exists()


@pytest.mark.parametrize("bad,problem", [
    ("/etc/passwd", "absolute path"),
    ("../outside.md", "'..' segment"),
    ("C:/x.md", "drive letter"),
    ("resources/mx-docs/x.md:stream", "an alternate data stream"),
])
def test_a_bad_path_is_refused_with_its_own_reason(kb, bad, problem):
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, bad, (1, 1), "researcher-a")
    assert problem in str(exc.value)
    assert not (kb.root / STAGING).exists()


def test_a_history_folder_is_named_as_kblam_toml_configures_it(kb):
    kb.write("kblam.toml", KBLAM_TOML + 'history_dirs = ["retired"]\n' + NO_EMBEDDINGS + PROMPT_TOML)
    kb.write("retired/old.md", "text\n")
    with pytest.raises(StoreError, match="lies under retired/"):
        review_stage.challenge_new(kb.cfg, "retired/old.md", (1, 1), "researcher-a")


def test_a_malformed_by_name_is_refused(kb, source_repo):
    with pytest.raises(StoreError, match="is not a name"):
        review_stage.challenge_new(kb.cfg, TRACE, (1, 1), "not a name")
    assert not (kb.root / STAGING).exists()


# --- challenge new at a committed version (--rev) -----------------------------------------------


V2_LINE3 = "Row 102: bytes 0x3A 0x3B; the two bytes differ by 0x01."
V2_TEXT = TRACE_TEXT.replace(LINE3, V2_LINE3)


def run_printed(message: str, kb) -> int:
    """The git command a refusal prints after "with: ", run from the repository root as D49 requires:
    it must succeed in the state the message describes. Split as a shell would, since a path with a
    space is quoted."""
    command = message.split("with: ", 1)[1]
    return subprocess.run(shlex.split(command), cwd=kb.root, capture_output=True,
                          check=False).returncode


def test_rev_reads_the_lines_at_that_commit_and_pins_them(kb, source_repo):
    """The acceptance case: the working file holds a rewritten line 3, but --rev HEAD~1 challenges the
    first version, so the digest, the pin and the assertion text are the first version's."""
    first = source_repo.head()
    first_blob = source_repo.blob(TRACE_PATH)
    source_repo.commit(TRACE_PATH, V2_TEXT, "rewrite line 3")
    assert (kb.root / TRACE).read_text(encoding="utf-8") == V2_TEXT

    data = staged(review_stage.challenge_new(kb.cfg, TRACE, (3, 3), "researcher-a", rev="HEAD~1"))
    source = data["source"]
    assert source["path"] == TRACE
    assert source["sha256"] == sha(TRACE_TEXT)
    assert (source["repo"], source["commit"], source["blob"]) == (SOURCE_REPO, first, first_blob)
    assert source["assertion"] == {"lines": [3, 3], "text": LINE3, "sha256": sha(LINE3),
                                   "occurrence": 1}
    rec = receipt(kb, "source-challenge-0001.json")
    assert rec["source"] == {key: source[key] for key in records.REF_KEYS}
    assert rec["captured"] == {"lines": [3, 3], "text": LINE3}


def test_rev_head_on_a_clean_file_is_the_record_a_challenge_without_rev_writes(kb, source_repo):
    plain = staged(review_stage.challenge_new(kb.cfg, TRACE, (2, 3), "researcher-a"))
    at_head = staged(review_stage.challenge_new(kb.cfg, TRACE, (2, 3), "researcher-a", rev="HEAD"))
    assert (plain.pop("id"), at_head.pop("id")) == ("source-challenge-0001", "source-challenge-0002")
    assert at_head == plain


def test_rev_head_on_a_dirty_file_pins_head(kb, source_repo):
    """The rev decides: the working file's other bytes are not what is challenged."""
    source_repo.write(TRACE_PATH, TRACE_TEXT + "Row 104: written after the commit.\n")
    data = staged(review_stage.challenge_new(kb.cfg, TRACE, (2, 2), "researcher-a", rev="HEAD"))
    assert data["source"]["sha256"] == sha(TRACE_TEXT)
    assert (data["source"]["repo"], data["source"]["commit"], data["source"]["blob"]) == \
        (SOURCE_REPO, source_repo.head(), source_repo.blob(TRACE_PATH))


def test_rev_reads_the_blob_when_the_working_file_is_missing(kb, source_repo):
    (kb.root / TRACE).unlink()
    gone = staged(review_stage.challenge_new(kb.cfg, TRACE, (2, 2), "researcher-a", rev="HEAD"))
    assert gone["source"]["assertion"]["text"] == LINE2
    assert gone["source"]["commit"] == source_repo.head()


def test_rev_refuses_a_directory_in_the_working_tree(kb, source_repo):
    """The record could not be installed against a directory, whatever the commit holds, so this is
    refused before git is asked anything."""
    (kb.root / TRACE).unlink()
    (kb.root / TRACE).mkdir()
    message = (f"{TRACE} is a directory in the working tree, so a challenge on the file it was at HEAD "
               f"could not be installed; challenge the file that holds the assertion; if no file holds "
               f"it now, leave it as it is and tell the user")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, TRACE, (2, 2), "researcher-a", rev="HEAD")
    assert str(exc.value) == message
    assert_nothing_staged(kb, "source-challenge-0001")


def test_rev_judges_binary_on_the_blob_not_the_working_file(kb, source_repo):
    source_repo.commit("notes/blob.bin", b"\x00\x01binary", "binary")
    raw = source_repo.kb_path("notes/blob.bin")
    source_repo.write("notes/blob.bin", "text\n")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, raw, (1, 1), "reviewer-a", rev="HEAD")
    assert str(exc.value) == "a binary source cannot be challenged in schema 1"
    assert_nothing_staged(kb, "source-challenge-0001")


def test_rev_challenges_a_text_blob_while_the_working_file_is_binary(kb, source_repo):
    source_repo.write(TRACE_PATH, b"\x00\x01binary")
    data = staged(review_stage.challenge_new(kb.cfg, TRACE, (2, 2), "researcher-a", rev="HEAD"))
    assert data["source"]["assertion"]["text"] == LINE2
    assert data["source"]["sha256"] == sha(TRACE_TEXT)


def test_rev_keeps_the_path_syntax_and_protected_refusals_first(kb):
    """A path kblam will not read is refused before git is asked anything about the rev."""
    with pytest.raises(StoreError, match="is not a repository-relative path"):
        review_stage.challenge_new(kb.cfg, "/etc/passwd", (1, 1), "researcher-a", rev="HEAD")
    kb.write(f"{SC_DIR}/source-challenge-0001.yaml", "junk\n")
    with pytest.raises(StoreError, match="is never a source"):
        review_stage.challenge_new(kb.cfg, f"{SC_DIR}/source-challenge-0001.yaml", (1, 1),
                                  "researcher-a", rev="HEAD")
    assert_nothing_staged(kb, "source-challenge-0001")


def test_rev_line_refusals_are_about_the_blob_s_text(kb, source_repo):
    first = source_repo.head()
    source_repo.commit(TRACE_PATH, V2_TEXT + "Row 104: more\n", "more")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, TRACE, (2, 5), "researcher-a", rev=first)
    assert str(exc.value) == "lines 2-5 are outside the source (it has 4 lines)"


def test_rev_refuses_a_path_in_no_worktree_when_the_working_file_exists(kb):
    path = "evidence/2026-09-22-ratio/log.txt"
    message = (f"{path} is not in a Git repository, so there is no commit HEAD to read it from; run "
               f"kblam challenge new without --rev to challenge the working file")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, path, (1, 1), "researcher-a", rev="HEAD")
    assert str(exc.value) == message
    assert_nothing_staged(kb, "source-challenge-0001")
    # D49: the step it prints succeeds in that state.
    assert cli.main(["--root", str(kb.root), "challenge", "new", path, "--lines", "1-1",
                     "--by", "researcher-a"]) == 0
    assert (kb.root / STAGING / "source-challenge-0001.yaml").is_file()


def test_rev_refuses_a_path_in_no_worktree_with_no_working_file(kb):
    path = "evidence/2026-09-22-ratio/log.txt"
    (kb.root / path).unlink()
    message = (f"{path} is not in a Git repository, so there is no commit HEAD to read it from; there "
               f"is no working file to challenge either, so leave it as it is and tell the user")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, path, (1, 1), "researcher-a", rev="HEAD")
    assert str(exc.value) == message
    assert_nothing_staged(kb, "source-challenge-0001")


def test_rev_refuses_a_path_whose_worktree_is_outside_the_repository(kb):
    path = "evidence/2026-09-22-ratio/log.txt"
    subprocess.run(["git", "init", "-q", str(kb.root.parent)], check=True, capture_output=True)
    message = (f"{path} is in the Git repository at {kb.root.parent.resolve()}, which is outside this "
               f"repository, so kblam cannot pin it; run kblam challenge new without --rev to challenge "
               f"the working file")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, path, (1, 1), "researcher-a", rev="HEAD")
    assert str(exc.value) == message
    assert_nothing_staged(kb, "source-challenge-0001")
    # D49: the step it prints succeeds in that state (the pin is simply absent).
    assert cli.main(["--root", str(kb.root), "challenge", "new", path, "--lines", "1-1",
                     "--by", "researcher-a"]) == 0
    assert (kb.root / STAGING / "source-challenge-0001.yaml").is_file()


def test_rev_refuses_a_path_outside_the_repository_with_no_working_file(kb):
    path = "evidence/2026-09-22-ratio/log.txt"
    (kb.root / path).unlink()
    subprocess.run(["git", "init", "-q", str(kb.root.parent)], check=True, capture_output=True)
    message = (f"{path} is in the Git repository at {kb.root.parent.resolve()}, which is outside this "
               f"repository, so kblam cannot pin it; there is no working file to challenge either, so "
               f"leave it as it is and tell the user")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, path, (1, 1), "researcher-a", rev="HEAD")
    assert str(exc.value) == message
    assert_nothing_staged(kb, "source-challenge-0001")


def test_rev_refuses_a_name_that_is_no_commit(kb, source_repo):
    rev = "no-such-rev"
    message = (f"{rev} names no commit in {SOURCE_REPO}, the Git repository that holds {TRACE}; list "
               f"its commits from the repository root with: git -C {SOURCE_REPO} log --oneline --all "
               f"-- {TRACE_PATH}")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, TRACE, (1, 1), "researcher-a", rev=rev)
    assert str(exc.value) == message
    assert_nothing_staged(kb, "source-challenge-0001")
    assert run_printed(message, kb) == 0


def test_rev_refuses_head_in_a_repository_with_no_commits_and_its_step_succeeds(kb, source_repo):
    """The printed step lists every ref (--all), which succeeds with no refs at all."""
    repo = SourceRepo(kb.root, "resources/empty").init_by_git()
    path = repo.kb_path("notes/missing.md")
    message = (f"HEAD names no commit in resources/empty, the Git repository that holds {path}; list "
               f"its commits from the repository root with: git -C resources/empty log --oneline --all "
               f"-- notes/missing.md")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, path, (1, 1), "researcher-a", rev="HEAD")
    assert str(exc.value) == message
    assert_nothing_staged(kb, "source-challenge-0001")
    assert run_printed(message, kb) == 0


def test_rev_quotes_a_repository_and_a_path_with_spaces_in_the_no_commit_step(kb, source_repo):
    repo = SourceRepo(kb.root, "resources/mx docs").init_by_git()
    repo.commit("notes/trace one.md", TRACE_TEXT, "trace")
    path = repo.kb_path("notes/trace one.md")
    message = (f"no-such-rev names no commit in resources/mx docs, the Git repository that holds "
               f"{path}; list its commits from the repository root with: git -C 'resources/mx docs' "
               f"log --oneline --all -- 'notes/trace one.md'")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, path, (1, 1), "researcher-a", rev="no-such-rev")
    assert str(exc.value) == message
    assert run_printed(message, kb) == 0


def test_rev_quotes_a_repository_and_a_path_with_spaces_in_the_absent_step(kb, source_repo):
    repo = SourceRepo(kb.root, "resources/mx docs").init_by_git()
    first = repo.commit("notes/early one.md", "early\n", "early")
    repo.commit("notes/late one.md", "late\n", "late")
    path = repo.kb_path("notes/late one.md")
    message = (f"{path} does not exist at {first} (commit {first[:12]}) in resources/mx docs (Git "
               f"compares paths case-sensitively, so check the path's case); list the commits that "
               f"changed it from the repository root with: git -C 'resources/mx docs' log --oneline "
               f"--all -- 'notes/late one.md'")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, path, (1, 1), "researcher-a", rev=first)
    assert str(exc.value) == message
    assert run_printed(message, kb) == 0


def test_rev_refuses_a_path_absent_at_the_commit(kb, source_repo):
    first = source_repo.head()
    source_repo.commit("notes/late.md", "late\n", "late")
    path = source_repo.kb_path("notes/late.md")
    message = (f"{path} does not exist at {first} (commit {first[:12]}) in {SOURCE_REPO} (Git "
               f"compares paths case-sensitively, so check the path's case); list the commits that "
               f"changed it from the repository root with: git -C {SOURCE_REPO} log --oneline --all "
               f"-- notes/late.md")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, path, (1, 1), "researcher-a", rev=first)
    assert str(exc.value) == message
    assert_nothing_staged(kb, "source-challenge-0001")
    assert run_printed(message, kb) == 0


def test_rev_refuses_a_directory_at_the_commit(kb, source_repo):
    """The working tree holds no directory at the path, so the commit's tree is what is refused."""
    source_repo.commit("notes/folder/keep.md", "kept\n", "folder")
    commit = source_repo.head()
    shutil.rmtree(source_repo.root / "notes/folder")
    path = source_repo.kb_path("notes/folder")
    message = (f"{path} is not a file at {commit} (commit {commit[:12]}): Git records a directory, a "
               f"symlink or a submodule there; challenge the file that holds the assertion; if no file "
               f"holds it now, leave it as it is and tell the user")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, path, (1, 1), "researcher-a", rev=commit)
    assert str(exc.value) == message
    assert_nothing_staged(kb, "source-challenge-0001")


def test_rev_refuses_a_symlink_at_the_commit(kb, source_repo):
    """Mode 120000 is a blob in the tree but not a file kblam could install a challenge against. The
    entry is written straight into the index, so this needs no symlink right on Windows."""
    oid = subprocess.run(["git", "-C", str(source_repo.root), "hash-object", "-w", "--stdin"],
                         input=TRACE_PATH.encode("ascii"), capture_output=True,
                         check=True).stdout.decode("ascii").strip()
    source_repo.git("update-index", "--add", "--cacheinfo", f"120000,{oid},{TRACE_PATH}")
    source_repo.git("commit", "-q", "-m", "symlink")
    commit = source_repo.head()
    message = (f"{TRACE} is not a file at {commit} (commit {commit[:12]}): Git records a directory, a "
               f"symlink or a submodule there; challenge the file that holds the assertion; if no file "
               f"holds it now, leave it as it is and tell the user")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_new(kb.cfg, TRACE, (1, 1), "researcher-a", rev=commit)
    assert str(exc.value) == message
    assert_nothing_staged(kb, "source-challenge-0001")


def test_the_source_path_is_kept_as_written(kb, source_repo):
    written = f"./{TRACE}".replace("/", "\\")
    data = staged(review_stage.challenge_new(kb.cfg, written, (2, 2), "researcher-a"))
    assert data["source"]["path"] == TRACE
    assert receipt(kb, "source-challenge-0001.json")["source"]["path"] == TRACE


def test_an_existing_receipt_is_never_rewritten(kb, source_repo):
    kb.write(f"{RECEIPTS}/source-challenge-0001.json", "mine\n")
    path = review_stage.challenge_new(kb.cfg, TRACE, (2, 2), "researcher-a")
    assert path.name == "source-challenge-0002.yaml"
    assert (kb.root / RECEIPTS / "source-challenge-0001.json").read_text(encoding="utf-8") == "mine\n"


# --- challenge edit -----------------------------------------------------------------------------


def test_challenge_edit_copies_the_installed_bytes_and_records_the_edit_base(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo, "open"))
    before = (kb.root / SC_DIR / "source-challenge-0001.yaml").read_bytes()
    path = review_stage.challenge_edit(kb.cfg, "source-challenge-0001")
    assert path == kb.root / STAGING / "source-challenge-0001.yaml"
    assert path.read_bytes() == before
    assert receipt(kb, "source-challenge-0001.edit-base.json") == {"id": "source-challenge-0001", "sha256": sha256_hex(before)}
    assert receipt_names(kb) == ["source-challenge-0001.edit-base.json"]


def test_editing_a_challenge_that_is_not_open_is_refused(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo, "confirmed"))
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_edit(kb.cfg, "source-challenge-0001")
    assert str(exc.value) == "source-challenge-0001 is confirmed; only an open challenge can be edited"
    assert not (kb.root / STAGING).exists()


def test_editing_a_staged_challenge_again_is_refused(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo, "open"))
    review_stage.challenge_edit(kb.cfg, "source-challenge-0001")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_edit(kb.cfg, "source-challenge-0001")
    assert "source-challenge-0001 is already staged at .kblam/review-staging/source-challenge-0001.yaml" in str(exc.value)
    assert "delete it to start again" in str(exc.value)


def test_editing_an_unknown_or_malformed_challenge_is_refused(kb):
    with pytest.raises(StoreError, match="is not installed at research-review/challenges/source-challenge-0001.yaml"):
        review_stage.challenge_edit(kb.cfg, "source-challenge-0001")
    with pytest.raises(StoreError, match="is not a challenge ID like source-challenge-0001"):
        review_stage.challenge_edit(kb.cfg, "F-0001")
    kb.write(f"{SC_DIR}/source-challenge-0001.yaml", "- not a mapping\n")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_edit(kb.cfg, "source-challenge-0001")
    assert str(exc.value) == ("research-review/challenges/source-challenge-0001.yaml did not parse (not a YAML "
                             "mapping); run kblam validate and do what its line for research-review/"
                             "challenges/source-challenge-0001.yaml says; once it is fixed, run kblam challenge edit "
                             "source-challenge-0001 again")
    assert not (kb.root / STAGING).exists()


# --- task new and edit --------------------------------------------------------------------------


def test_task_new_binds_the_finding_and_writes_the_receipt(kb):
    kb.add("F-0001", "ratio", CLAIM)
    finding = load_view(kb.cfg).findings[0]
    path = review_stage.task_new(kb.cfg, "F-0001", "replication", "researcher-a", "researcher-b")
    assert path == kb.root / STAGING / "claim-task-0001.yaml"
    rec = parse(path)
    assert list(rec.data) == list(records.KEYS["claim-task"])
    assert rec.data == {
        "schema": 1, "id": "claim-task-0001", "created": "2026-09-28", "creator": "researcher-a",
        "proponent": "researcher-b", "status": "open", "kind": "replication", "finding": "F-0001",
        "claim_fingerprint": fingerprint(finding, kb.cfg.scope_separator), "base_file_sha256": sha256_hex(finding.raw),
        "question": "", "method": "", "outcomes": {"supports": "", "refutes": "", "inconclusive": ""},
        "controls": [], "stop": "", "expected_evidence": [], "decisions": []}
    assert receipt(kb, "claim-task-0001.json") == {
        "id": "claim-task-0001", "created": "2026-09-28", "creator": "researcher-a", "proponent": "researcher-b",
        "kind": "replication", "finding": "F-0001", "claim_fingerprint": fingerprint(finding, kb.cfg.scope_separator),
        "base_file_sha256": sha256_hex(finding.raw)}


def test_task_new_refuses_a_kind_that_is_not_a_task_kind(kb):
    kb.add("F-0001", "ratio", CLAIM)
    with pytest.raises(StoreError, match="replication, confirmation"):
        review_stage.task_new(kb.cfg, "F-0001", "re-run", "researcher-a", "researcher-b")
    assert not (kb.root / STAGING).exists()


def test_task_new_refuses_a_finding_that_is_missing_or_present_twice(kb):
    with pytest.raises(StoreError, match="is not a finding ID like F-0137"):
        review_stage.task_new(kb.cfg, "F-1", "replication", "researcher-a", "researcher-b")
    with pytest.raises(StoreError, match="F-0001 is not in findings/"):
        review_stage.task_new(kb.cfg, "F-0001", "replication", "researcher-a", "researcher-b")
    kb.add("F-0001", "ratio", CLAIM)
    kb.write("findings/other/F-0001-twin.md", kb.root.joinpath(
        "findings/calibration/F-0001-ratio.md").read_text(encoding="utf-8"))
    with pytest.raises(StoreError, match="is the ID of 2 findings"):
        review_stage.task_new(kb.cfg, "F-0001", "replication", "researcher-a", "researcher-b")
    assert not (kb.root / STAGING).exists()


def test_task_new_refuses_a_finding_that_does_not_parse(kb):
    kb.write("findings/calibration/F-0001-broken.md", "no frontmatter at all\n")
    with pytest.raises(StoreError, match="F-0001 does not parse; run kblam validate"):
        review_stage.task_new(kb.cfg, "F-0001", "replication", "researcher-a", "researcher-b")
    assert not (kb.root / STAGING).exists()


def test_task_edit_copies_the_installed_bytes_and_records_the_edit_base(kb):
    kb.add("F-0001", "ratio", CLAIM)
    installed(kb, "claim-task", ct(kb))
    before = (kb.root / CT_DIR / "claim-task-0001.yaml").read_bytes()
    path = review_stage.task_edit(kb.cfg, "claim-task-0001")
    assert path.read_bytes() == before
    assert receipt(kb, "claim-task-0001.edit-base.json") == {"id": "claim-task-0001", "sha256": sha256_hex(before)}


def test_editing_a_staged_task_again_is_refused(kb):
    kb.add("F-0001", "ratio", CLAIM)
    installed(kb, "claim-task", ct(kb))
    review_stage.task_edit(kb.cfg, "claim-task-0001")
    with pytest.raises(StoreError) as exc:
        review_stage.task_edit(kb.cfg, "claim-task-0001")
    assert "claim-task-0001 is already staged at .kblam/review-staging/claim-task-0001.yaml" in str(exc.value)
    assert "delete it to start again" in str(exc.value)


def test_editing_a_task_that_is_not_open_is_refused(kb):
    kb.add("F-0001", "ratio", CLAIM)
    installed(kb, "claim-task", ct(kb, "confirmed"))
    with pytest.raises(StoreError) as exc:
        review_stage.task_edit(kb.cfg, "claim-task-0001")
    assert str(exc.value) == "claim-task-0001 is confirmed; only an open task can be edited"
    with pytest.raises(StoreError, match="is not a task ID like claim-task-0001"):
        review_stage.task_edit(kb.cfg, "source-challenge-0001")
    with pytest.raises(StoreError, match="is not installed at research-review/tasks/claim-task-0002.yaml"):
        review_stage.task_edit(kb.cfg, "claim-task-0002")


# --- use review ---------------------------------------------------------------------------------


def test_use_review_binds_the_challenge_the_finding_and_the_citation(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", LINE3)
    path = review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 1, "reviewer-b", "researcher-a")
    assert path == kb.root / STAGING / "checked-use-0001.yaml"
    rec = parse(path)
    view, reader = scene(kb)
    challenge = next(r for r in view.records if r.id == "source-challenge-0001")
    finding = view.findings[0]
    match = matching.finding_matches(view, reader, finding)[0]
    assert list(rec.data) == list(records.KEYS["checked-use"])
    assert rec.data == {
        "schema": 1, "id": "checked-use-0001", "created": "2026-09-28", "creator": "reviewer-b",
        "proponent": "researcher-a", "status": "open", "challenge": "source-challenge-0001",
        "challenge_bind": subject_digest("source-challenge", challenge.data), "finding": "F-0001",
        "finding_fingerprint": fingerprint(finding, kb.cfg.scope_separator), "finding_file_sha256": sha256_hex(finding.raw),
        "citation": {"ordinal": 1, "path": TRACE, "range": list(match.range),
                     "tag_sha256": match.tag_sha256},
        "disposition": "", "reason": "", "decisions": []}
    assert receipt(kb, "checked-use-0001.json") == {
        "id": "checked-use-0001", "created": "2026-09-28", "creator": "reviewer-b", "proponent": "researcher-a",
        "challenge": "source-challenge-0001", "challenge_bind": subject_digest("source-challenge", challenge.data),
        "finding": "F-0001", "finding_fingerprint": fingerprint(finding, kb.cfg.scope_separator),
        "finding_file_sha256": sha256_hex(finding.raw),
        "citation": {"ordinal": 1, "path": TRACE, "range": list(match.range),
                     "tag_sha256": match.tag_sha256}}


def test_use_review_refuses_each_precondition_with_its_own_message(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", LINE3)

    with pytest.raises(StoreError, match="is not installed at research-review/challenges/source-challenge-0002.yaml"):
        review_stage.use_review(kb.cfg, "source-challenge-0002", "F-0001", 1, "reviewer-b", "researcher-a")
    with pytest.raises(StoreError, match="is not a challenge ID like source-challenge-0001"):
        review_stage.use_review(kb.cfg, "F-0001", "F-0001", 1, "reviewer-b", "researcher-a")
    with pytest.raises(StoreError, match="is not a finding ID like F-0137"):
        review_stage.use_review(kb.cfg, "source-challenge-0001", "F-1", 1, "reviewer-b", "researcher-a")
    with pytest.raises(StoreError, match="ordinal 0 must be an integer >= 1"):
        review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 0, "reviewer-b", "researcher-a")
    with pytest.raises(StoreError, match="--proponent 'not a name' is not a name"):
        review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 1, "reviewer-b", "not a name")
    with pytest.raises(StoreError, match="F-0002 is not in findings/"):
        review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0002", 1, "reviewer-b", "researcher-a")
    with pytest.raises(StoreError, match="has no excerpt 2; it has 1 verbatim"):
        review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 2, "reviewer-b", "researcher-a")

    kb.write(f"{SC_DIR}/source-challenge-0001.yaml", "- not a record\n")
    with pytest.raises(StoreError, match="did not parse"):
        review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 1, "reviewer-b", "researcher-a")
    assert not (kb.root / STAGING).exists()
    assert not (kb.root / RECEIPTS).exists()


@pytest.mark.parametrize("status", ["open", "rejected", "stale"])
def test_use_review_needs_a_confirmed_challenge(kb, source_repo, status):
    """The refusal for a challenge that is not confirmed, and the step it prints (D49): an open one is
    confirmed; a rejected or stale one is reopened and then confirmed, the only route back from those
    (decisions.transition_problem)."""
    data = sc(source_repo, status)
    installed(kb, "source-challenge", data)
    add_finding(kb, "3", LINE3)
    digest = subject_digest("source-challenge", data)
    if status == "open":
        message = ("source-challenge-0001 is open; only a confirmed challenge can be used (kblam review "
                   "decide source-challenge-0001 --status confirmed --by NAME --reason TEXT --expect D)")
    else:
        message = (f"source-challenge-0001 is {status}; only a confirmed challenge can be used, and a "
                   f"{status} challenge cannot be confirmed directly. If it should be judged again, "
                   f"reopen it (kblam review decide source-challenge-0001 --status open --by NAME "
                   f"--reason TEXT --expect D), then confirm it; otherwise no use is needed")
    with pytest.raises(StoreError) as exc:
        review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 1, "reviewer-b", "researcher-a")
    assert str(exc.value) == message

    def decide(set_status: str) -> int:
        return cli.main(["--root", str(kb.root), "review", "decide", "source-challenge-0001", "--status",
                         set_status, "--by", "reviewer-b", "--reason", "judged it again", "--expect", digest])

    if status != "open":                            # the step the message prints, run in that state
        assert decide("open") == 0
    assert decide("confirmed") == 0


def test_use_review_needs_an_available_source(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo, pin=False))
    add_finding(kb, "3", LINE3)
    (source_repo.root / TRACE_PATH).unlink()
    with pytest.raises(StoreError) as exc:
        review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 1, "reviewer-b", "researcher-a")
    message = str(exc.value)
    assert message == (
        f"source-challenge-0001's source is not available (the working file is missing); restore the version source-challenge-0001 "
        f"was judged on, or retire it (kblam review decide source-challenge-0001 --status stale --by NAME --reason "
        f"TEXT --expect D) and write a new challenge "
        f"(kblam challenge new {TRACE} --lines A-B --by NAME)")
    assert "challenge pin" not in message      # pin takes an open challenge, and this one is confirmed


def test_use_review_refuses_a_finding_that_does_not_parse_or_is_present_twice(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    kb.write("findings/calibration/F-0001-broken.md", "no frontmatter at all\n")
    with pytest.raises(StoreError, match="F-0001 does not parse; run kblam validate"):
        review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 1, "reviewer-b", "researcher-a")
    (kb.root / "findings/calibration/F-0001-broken.md").unlink()
    kb.add("F-0001", "ratio", CLAIM)
    kb.write("findings/other/F-0001-twin.md", kb.root.joinpath(
        "findings/calibration/F-0001-ratio.md").read_text(encoding="utf-8"))
    with pytest.raises(StoreError, match="is the ID of 2 findings"):
        review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 1, "reviewer-b", "researcher-a")


def test_use_review_refuses_an_excerpt_that_fails_k10(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", "Row 102: bytes 0x3A 0x3C; the two bytes are equal.")
    with pytest.raises(StoreError, match="is not a verified text match"):
        review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 1, "reviewer-b", "researcher-a")


def test_use_review_refuses_a_binary_exempt_excerpt(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    source_repo.commit("notes/blob.bin", b"\x00\x01binary")
    add_finding(kb, "@0x0", "anything at all", path=source_repo.kb_path("notes/blob.bin"))
    with pytest.raises(StoreError, match="is binary-exempt"):
        review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 1, "reviewer-b", "researcher-a")


def test_use_review_refuses_an_excerpt_the_challenge_does_not_affect(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "2", LINE2)                     # beside the assertion, not affected by it
    with pytest.raises(StoreError, match=rf"source-challenge-0001 does not affect excerpt 1 of F-0001 \({TRACE}:2-2\)"):
        review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 1, "reviewer-b", "researcher-a")


# --- use review-all -----------------------------------------------------------------------------


def batch_scene(kb, source_repo):
    """The scene the batch tests share: one confirmed challenge on line 3 of the trace and seven
    findings — F-0001 and F-0002 affected and uncovered; F-0003 covered by an approved use; F-0004 named
    by an open use; F-0005 already staged by `use review`; F-0006 a range-only overlap; F-0007 an
    evidence and prose mention. Every finding has its own claim, so K9 does not read them as duplicates.
    Returns the hand-staged path of F-0005's use (checked-use-0003)."""
    installed(kb, "source-challenge", sc(source_repo))
    claims = {
        "F-0001": "The two sensor curve types agree to about 0.1% on line 0.",
        "F-0002": "The capture device records twelve-bit samples at the documented rate.",
        "F-0003": "Firmware version three stores calibration constants in a writable block.",
        "F-0004": "The exchange protocol sends three command bytes before the payload.",
        "F-0005": "The preheat window lasts four hundred milliseconds after power-on.",
        "F-0006": "Transfers split the payload into frames of sixty-four bytes.",
    }
    for finding_id, claim in claims.items():
        if finding_id == "F-0006":                   # a range overlap: cited lines 2-3, quoting line 2
            body = quoted(f"{TRACE}:2-3", LINE2)
        else:
            body = quoted(f"{TRACE}:3", LINE3)
        kb.add(finding_id, "ratio", claim, body=body)
    kb.add("F-0007", "ratio", "The driver logs one status word for every completed transfer.",
           body=f"See {TRACE} for the trace.", evidence=f"[{TRACE}]")
    installed(kb, "checked-use", use(kb, fid="F-0003", rec_id="checked-use-0001"))
    installed(kb, "checked-use", use(kb, status="open", fid="F-0004", rec_id="checked-use-0002"))
    return review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0005", 1, "reviewer-a",
                                   "researcher-a")


def test_use_review_all_stages_every_excerpt_no_use_covers(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", LINE3, fid="F-0001")
    add_finding(kb, "3", LINE3, fid="F-0002")
    batch = review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-a", "researcher-a")
    assert [row.path for row in batch.staged] == [kb.root / STAGING / "checked-use-0001.yaml",
                                                  kb.root / STAGING / "checked-use-0002.yaml"]
    assert [(row.finding, row.ordinal, row.relation) for row in batch.staged] == [
        ("F-0001", 1, "same"), ("F-0002", 1, "same")]
    assert (batch.covered, batch.open, batch.staged_already, batch.warnings) == ((), (), (), 0)
    for row in batch.staged:
        data = staged(row.path)
        assert (data["id"], data["status"], data["disposition"], data["reason"]) == (
            row.path.stem, "open", "", "")
        assert receipt(kb, f"{row.path.stem}.json")["id"] == row.path.stem


def test_use_review_all_stages_what_use_review_stages_for_one_pair(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", LINE3, fid="F-0001")
    add_finding(kb, "3", LINE3, fid="F-0002")
    batch = review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-a", "researcher-a",
                                        findings=("F-0001",))
    single = review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 1, "reviewer-a",
                                     "researcher-a")
    from_batch, from_single = staged(batch.staged[0].path), staged(single)
    for data in (from_batch, from_single):
        data.pop("id")
        data.pop("created")
    assert from_batch == from_single


def test_use_review_all_stages_an_excerpt_quoting_another_version(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    source_repo.write(TRACE_PATH, NEW_TEXT)          # the working file is now another version
    add_finding(kb, "4", LINE3)                      # quotes the same text at the new line
    batch = review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-a", "researcher-a")
    assert [(row.finding, row.ordinal, row.relation) for row in batch.staged] == [("F-0001", 1, "other")]
    assert review_stage.format_use_batch(batch, "source-challenge-0001").splitlines()[1] == (
        f"  {batch.staged[0].path}  F-0001 excerpt 1 "
        f"(quotes its text from another version of the source)")


def test_use_review_all_classifies_every_relation(kb, source_repo):
    handmade = batch_scene(kb, source_repo)
    batch = review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-a", "researcher-a")
    assert [(row.finding, row.ordinal, row.relation) for row in batch.staged] == [
        ("F-0001", 1, "same"), ("F-0002", 1, "same")]
    assert [row.path.name for row in batch.staged] == ["checked-use-0004.yaml", "checked-use-0005.yaml"]
    assert batch.covered == (review_stage.HandledUse("F-0003", 1, use="checked-use-0001"),)
    assert batch.open == (review_stage.HandledUse("F-0004", 1, use="checked-use-0002",
                                                  proponent="researcher-a"),)
    assert batch.staged_already == (review_stage.HandledUse("F-0005", 1, path=handmade),)
    assert batch.warnings == 3                       # one range overlap and the evidence and prose mentions


def test_use_review_all_lists_covered_open_and_staged_rows_on_a_second_run(kb, source_repo):
    handmade = batch_scene(kb, source_repo)
    first = review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-a", "researcher-a")
    batch = review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-a", "researcher-a")
    assert batch.staged == ()
    text = review_stage.format_use_batch(batch, "source-challenge-0001")
    assert text.splitlines()[:7] == [
        "kblam use review-all: nothing staged for source-challenge-0001: every excerpt it affects is "
        "covered, named by an open use or already staged.",
        "kblam use review-all: already handled, nothing staged for:",
        "  F-0003 excerpt 1: covered by checked-use-0001, which is approved and current",
        "  F-0004 excerpt 1: checked-use-0002 names it and is open; an agent other than its proponent "
        "(researcher-a) approves it: kblam review list --open prints its digest D, then kblam review "
        "decide checked-use-0002 --status approved --by NAME --reason TEXT --expect D (if kblam review "
        "list --open shows it stale, run kblam review rebind checked-use-0002 --by NAME --reason TEXT "
        "--expect D first)",
        f"  F-0001 excerpt 1: already staged at {first.staged[0].path}; fill it and put it as below",
        f"  F-0002 excerpt 1: already staged at {first.staged[1].path}; fill it and put it as below",
        f"  F-0005 excerpt 1: already staged at {handmade}; fill it and put it as below",
    ]
    assert text.splitlines()[7].startswith(
        "kblam use review-all: 3 warning(s) for source-challenge-0001 need no use")
    assert text.splitlines()[8].startswith("Next, for each staged file: ")


def test_use_review_all_restricts_to_the_named_findings(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", LINE3, fid="F-0001")
    add_finding(kb, "3", LINE3, fid="F-0002")
    batch = review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-a", "researcher-a",
                                        findings=("F-0002",))
    assert [(row.finding, row.ordinal) for row in batch.staged] == [("F-0002", 1)]
    assert batch.staged[0].path == kb.root / STAGING / "checked-use-0001.yaml"
    assert batch.warnings == 0


def test_use_review_all_refuses_a_named_finding_with_no_excerpt_relation(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", LINE3, fid="F-0001")
    kb.add("F-0003", "ratio", CLAIM)                 # prose, but no verbatim excerpt
    for finding_id in ("F-0003", "F-0009"):
        message = (f"{finding_id} has no excerpt source-challenge-0001 affects; kblam challenge uses "
                   f"source-challenge-0001 lists what it affects")
        with pytest.raises(StoreError) as exc:
            review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-a", "researcher-a",
                                        findings=(finding_id,))
        assert str(exc.value) == message
    assert not (kb.root / STAGING).exists()


def test_use_review_all_accepts_a_named_finding_whose_only_relation_is_a_warning(kb, source_repo):
    """A range overlap is an excerpt relation, so naming that finding is not the R2 refusal; it is a
    warning and stages nothing."""
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "2-3", LINE2)
    batch = review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-a", "researcher-a",
                                        findings=("F-0001",))
    assert (batch.staged, batch.warnings) == ((), 1)
    assert review_stage.format_use_batch(batch, "source-challenge-0001") == (
        "kblam use review-all: source-challenge-0001 affects no finding excerpt that needs a use; "
        "nothing staged.\n"
        "kblam use review-all: 1 warning(s) for source-challenge-0001 need no use (a line range that "
        "only overlaps the challenged lines, or a mention in evidence or prose); kblam challenge uses "
        "source-challenge-0001 lists them.\n")


def test_use_review_all_refuses_every_precondition_before_writing_anything(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", LINE3)                      # F-0001 twice: the second pair's check fails
    kb.write("findings/other/F-0001-twin.md", kb.root.joinpath(
        "findings/calibration/F-0001-ratio.md").read_text(encoding="utf-8"))
    with pytest.raises(StoreError) as exc:
        review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-a", "researcher-a")
    assert str(exc.value) == "F-0001 is the ID of 2 findings in findings/; run kblam validate"
    assert not (kb.root / STAGING).exists()
    assert not (kb.root / RECEIPTS).exists()


def test_use_review_all_needs_a_confirmed_challenge(kb, source_repo):
    data = sc(source_repo, "rejected")
    installed(kb, "source-challenge", data)
    add_finding(kb, "3", LINE3)
    with pytest.raises(StoreError) as exc:
        review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-a", "researcher-a")
    assert str(exc.value) == (
        "source-challenge-0001 is rejected; only a confirmed challenge can be used, and a rejected "
        "challenge cannot be confirmed directly. If it should be judged again, reopen it (kblam review "
        "decide source-challenge-0001 --status open --by NAME --reason TEXT --expect D), then confirm "
        "it; otherwise no use is needed")


def test_use_review_all_names_the_finding_flags_to_run_again(kb, source_repo):
    """The run-again command a damaged challenge's refusal prints carries the --finding flags the run
    was given, once each and in their order, so running it stages the same pairs."""
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", LINE3, fid="F-0001")
    add_finding(kb, "3", LINE3, fid="F-0002")
    path = f"{SC_DIR}/source-challenge-0001.yaml"
    sound = (kb.root / path).read_bytes()
    kb.write(path, "- not a mapping\n")

    with pytest.raises(StoreError) as exc:
        review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-b", "researcher-a",
                                    findings=("F-0002", "F-0001", "F-0002"))
    assert str(exc.value) == (
        f"{path} did not parse (not a YAML mapping); run kblam validate and do what its line for {path} "
        f"says; once it is fixed, run kblam use review-all source-challenge-0001 --by reviewer-b "
        f"--proponent researcher-a --finding F-0002 --finding F-0001 again")

    (kb.root / path).write_bytes(sound)                    # the fix its line names, run
    batch = review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-b", "researcher-a",
                                        findings=("F-0002", "F-0001"))
    assert [row.finding for row in batch.staged] == ["F-0001", "F-0002"]    # the command it prints, run


def test_an_interrupted_use_review_all_names_what_it_staged_and_the_rest(kb, source_repo, monkeypatch):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", LINE3, fid="F-0001")
    add_finding(kb, "3", LINE3, fid="F-0002")
    real = review_stage._stage
    calls = []

    def failing(cfg, kind, rec_id, data):
        calls.append(rec_id)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        return real(cfg, kind, rec_id, data)

    monkeypatch.setattr(review_stage, "_stage", failing)
    with pytest.raises(StoreError) as exc:
        review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-a", "researcher-a")
    path = kb.root / STAGING / "checked-use-0002.yaml"
    assert str(exc.value) == (
        f"staged 1 of 2 checked uses for source-challenge-0001, then could not write {path} (No space "
        f"left on device); the staged ones are complete drafts: run kblam use review-all "
        f"source-challenge-0001 again with the same options to stage the rest (it skips the ones "
        f"already staged)")
    assert (path.parent / "checked-use-0001.yaml").is_file()
    assert (kb.root / RECEIPTS / "checked-use-0001.json").is_file()
    assert not path.exists()
    assert (kb.root / RECEIPTS / "checked-use-0002.json").is_file()   # the receipt precedes the file

    # D49: the printed step, run in that state, stages only the rest. The receipt the failed staging
    # left behind keeps its number, so the rest gets the next free one.
    assert cli.main(["--root", str(kb.root), "use", "review-all", "source-challenge-0001", "--by",
                     "reviewer-a", "--proponent", "researcher-a"]) == 0
    third = kb.root / STAGING / "checked-use-0003.yaml"
    assert third.is_file()
    assert (kb.root / RECEIPTS / "checked-use-0003.json").is_file()
    assert not path.exists()


def test_an_open_use_with_no_proponent_drops_the_parenthetical():
    batch = review_stage.UseBatch(open=(review_stage.HandledUse("F-0001", 1, use="checked-use-0009"),))
    text = review_stage.format_use_batch(batch, "source-challenge-0001")
    assert ("  F-0001 excerpt 1: checked-use-0009 names it and is open; an agent other than its "
            "proponent approves it: kblam review list --open prints its digest D, then kblam review "
            "decide checked-use-0009 --status approved --by NAME --reason TEXT --expect D (if kblam "
            "review list --open shows it stale, run kblam review rebind checked-use-0009 --by NAME "
            "--reason TEXT --expect D first)") in text


def test_use_review_all_says_when_nothing_needs_a_use(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    batch = review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-a", "researcher-a")
    assert (batch.staged, batch.covered, batch.open, batch.staged_already, batch.warnings) == (
        (), (), (), (), 0)
    assert review_stage.format_use_batch(batch, "source-challenge-0001") == (
        "kblam use review-all: source-challenge-0001 affects no finding excerpt that needs a use; "
        "nothing staged.\n")


def test_use_review_all_says_when_every_excerpt_is_already_handled(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", LINE3)
    installed(kb, "checked-use", use(kb))
    batch = review_stage.use_review_all(kb.cfg, "source-challenge-0001", "reviewer-a", "researcher-a")
    assert review_stage.format_use_batch(batch, "source-challenge-0001") == (
        "kblam use review-all: nothing staged for source-challenge-0001: every excerpt it affects is "
        "covered, named by an open use or already staged.\n"
        "kblam use review-all: already handled, nothing staged for:\n"
        "  F-0001 excerpt 1: covered by checked-use-0001, which is approved and current\n")


# --- challenge uses -----------------------------------------------------------------------------


def relation_lines(kb, challenge_id: str = "source-challenge-0001") -> list[str]:
    return review_stage.challenge_uses(kb.cfg, challenge_id).splitlines()


def excerpt_line(kb, extra: str = "") -> str:
    """The reported line of the one excerpt of F-0001, with the finding path and line K14 gives it."""
    view, reader = scene(kb)
    finding = view.findings[0]
    match = matching.finding_matches(view, reader, finding)[0]
    where = f"{finding.path}:{finding.body_start_line + match.start}"
    return f"F-0001 {where} excerpt 1{extra}"


def test_challenge_uses_lists_an_affected_excerpt_and_the_command(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", LINE3)
    assert relation_lines(kb) == [
        f"{excerpt_line(kb)} same: error; kblam use review source-challenge-0001 F-0001 1 --by NAME --proponent NAME"]
    assert review_stage.challenge_uses(kb.cfg, "source-challenge-0001").endswith("\n")


def test_a_covering_use_is_named_instead_of_an_error(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", LINE3)
    installed(kb, "checked-use", use(kb))
    assert relation_lines(kb) == [f"{excerpt_line(kb)} same: covered by checked-use-0001"]


def open_decide(use_id: str = "checked-use-0001", proponent: str = "researcher-a") -> str:
    """The step `challenge uses` names where an open use already covers the excerpt: the decision that
    approves it, with a `--by` of its own (k14._review_step)."""
    return (f"kblam review decide {use_id} --status approved --by NAME --reason TEXT --expect D; its --by "
            f"must not be its proponent ({use_id}'s proponent is {proponent})")


def test_an_open_use_makes_the_line_name_the_decide_that_clears_k14(kb, source_repo):
    """D49 for N1: where an open use already names the excerpt, `challenge uses` names that use's approving
    decision rather than a second `kblam use review`, and running the decision it prints approves the use
    and leaves K14 clean."""
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", LINE3)
    data = use(kb, status="open")
    installed(kb, "checked-use", data)
    assert relation_lines(kb) == [f"{excerpt_line(kb)} same: error; {open_decide()}"]

    view = load_view(kb.cfg)
    kb.write(view.review_index_path, generate_review_index(view))
    assert cli.main(["--root", str(kb.root), "review", "decide", "checked-use-0001", "--status", "approved",
                     "--by", "reviewer-b", "--reason", "the excerpt really is used for the printed bytes",
                     "--expect", subject_digest("checked-use", data)]) == 0
    assert relation_lines(kb) == [f"{excerpt_line(kb)} same: covered by checked-use-0001"]


def test_an_open_use_makes_a_version_unproved_line_name_the_same_decide(kb, source_repo):
    """N1: the "version unproved" line names the open use's approving decision too, beside the new
    challenge that version needs."""
    installed(kb, "source-challenge", sc(source_repo))
    source_repo.write(TRACE_PATH, NEW_TEXT)
    add_finding(kb, "4", LINE3)
    installed(kb, "checked-use", use(kb, status="open"))
    assert relation_lines(kb) == [
        f"{excerpt_line(kb)} other: error; {open_decide()}; or kblam challenge new {TRACE} --lines 4-4 --by NAME"]


def test_a_version_unproved_excerpt_names_both_commands(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    source_repo.write(TRACE_PATH, NEW_TEXT)
    add_finding(kb, "4", LINE3)
    assert relation_lines(kb) == [
        f"{excerpt_line(kb)} other: error; kblam use review source-challenge-0001 F-0001 1 --by NAME --proponent NAME; "
        f"or kblam challenge new {TRACE} --lines 4-4 --by NAME"]


def test_a_range_overlap_is_a_warning_to_read_the_finding(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", "Row 102: bytes 0x3A 0x3B")
    assert relation_lines(kb) == [f"{excerpt_line(kb)} range: warning; kblam edit F-0001"]


def test_a_range_overlap_stays_a_warning_even_when_a_use_covers_it(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", "Row 102: bytes 0x3A 0x3B")
    installed(kb, "checked-use", use(kb))                # a current use of that very excerpt
    view, reader = scene(kb)
    rec = next(r for r in view.records if r.id == "checked-use-0001")
    assert k13.use_current(view, reader, rec) is True
    assert relation_lines(kb) == [f"{excerpt_line(kb)} range: warning; kblam edit F-0001"]


def test_the_evidence_and_prose_warnings_are_each_listed_once(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    kb.add("F-0001", "ratio", CLAIM, body=f"See {TRACE} for the trace.", evidence=f"[{TRACE}]")
    lines = relation_lines(kb)
    assert [line.split(": ")[-1] for line in lines] == ["warning; kblam edit F-0001"] * 2
    assert " evidence: warning; " in lines[0]
    assert " prose: warning; " in lines[1]
    assert lines[0].startswith("F-0001 findings/calibration/F-0001-ratio.md:")


def test_challenge_uses_of_a_challenge_that_is_not_confirmed_says_so(kb, source_repo):
    for status in ("open", "rejected", "stale"):
        installed(kb, "source-challenge", sc(source_repo, status))
        assert relation_lines(kb) == [f"source-challenge-0001 is {status}; only a confirmed challenge affects findings"]


def test_challenge_uses_reports_nothing_for_a_confirmed_challenge_nothing_relates_to(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "2", LINE2)
    assert relation_lines(kb) == ["no finding excerpt or reference relates to source-challenge-0001"]


def test_challenge_relations_is_empty_for_a_challenge_k14_does_not_confirm(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo, "open"))
    add_finding(kb, "3", LINE3)
    view, reader = scene(kb)
    assert k14.challenge_relations(view, reader, "source-challenge-0001") == []
    assert k14.challenge_relations(view, reader, "source-challenge-0009") == []


def test_challenge_uses_refuses_an_unknown_or_malformed_challenge(kb):
    with pytest.raises(StoreError, match="is not installed at research-review/challenges/source-challenge-0001.yaml"):
        review_stage.challenge_uses(kb.cfg, "source-challenge-0001")
    kb.write(f"{SC_DIR}/source-challenge-0001.yaml", "- not a mapping\n")
    with pytest.raises(StoreError, match="did not parse"):
        review_stage.challenge_uses(kb.cfg, "source-challenge-0001")


# --- show ---------------------------------------------------------------------------------------


def test_challenge_show_prints_the_digest_the_version_and_the_decision(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo, "confirmed"))
    rec = next(r for r in load_view(kb.cfg).records if r.id == "source-challenge-0001")
    digest = subject_digest("source-challenge", rec.data)
    lines = review_stage.challenge_show(kb.cfg, "source-challenge-0001").splitlines()
    assert lines[0] == "source-challenge-0001 confirmed"
    assert lines[1] == f"subject digest: {digest}"
    assert lines[2] == f"source: {TRACE}"
    assert lines[3] == f"version: {source_repo.blob(TRACE_PATH)}"
    assert lines[4] == "state: current"
    assert lines[5] == "assertion: lines 3-3"
    assert lines[6] == f"  {WORD}"
    assert "proposition: The printed byte equality follows from the printed byte values" in lines
    assert "scope: MX-100 capture transcription" in lines
    assert "classification: contradicted" in lines
    assert "basis:" in lines
    assert (f"  {TRACE} current: row 102: printed byte values (internal-inconsistency, observed)"
            in lines)
    assert "usable: The printed byte values may be cited as a report." in lines
    assert "limits: Do not infer the capture bytes from this row." in lines
    assert "linked findings: none" in lines
    assert lines[-1].endswith(f"confirmed: reviewed the record bind {digest[:12]}")
    assert review_stage.challenge_show(kb.cfg, "source-challenge-0001").endswith("\n")


def test_challenge_show_reports_a_provisional_and_an_unavailable_source(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo, "open", pin=False))
    text = review_stage.challenge_show(kb.cfg, "source-challenge-0001")
    assert "version: provisional" in text
    assert "state: current" in text
    (source_repo.root / TRACE_PATH).unlink()
    text = review_stage.challenge_show(kb.cfg, "source-challenge-0001")
    assert "state: unavailable (the working file is missing)" in text


def test_challenge_show_refuses_a_malformed_record(kb):
    with pytest.raises(StoreError, match="is not installed at"):
        review_stage.challenge_show(kb.cfg, "source-challenge-0001")
    kb.write(f"{SC_DIR}/source-challenge-0001.yaml", "- not a mapping\n")
    with pytest.raises(StoreError) as exc:
        review_stage.challenge_show(kb.cfg, "source-challenge-0001")
    assert str(exc.value) == ("research-review/challenges/source-challenge-0001.yaml did not parse (not a YAML "
                             "mapping); run kblam validate and do what its line for research-review/"
                             "challenges/source-challenge-0001.yaml says")


def test_task_show_prints_the_binding_and_whether_it_holds(kb):
    kb.add("F-0001", "ratio", CLAIM)
    installed(kb, "claim-task", ct(kb))
    lines = review_stage.task_show(kb.cfg, "claim-task-0001").splitlines()
    rec = next(r for r in load_view(kb.cfg).records if r.id == "claim-task-0001")
    finding = load_view(kb.cfg).findings[0]
    assert lines[0] == "claim-task-0001 open"
    assert lines[1] == f"subject digest: {subject_digest('claim-task', rec.data)}"
    assert lines[2] == "kind: replication"
    assert lines[3] == "finding: F-0001"
    assert lines[4] == "proponent: researcher-a"
    assert lines[5] == (f"binding: fingerprint {fingerprint(finding, kb.cfg.scope_separator)}, file sha256 "
                        f"{sha256_hex(finding.raw)}")
    assert lines[6] == "binding: current"
    assert "question: Does an independent measurement establish the claim?" in lines
    assert "outcomes.supports: The ratio is within 0.1%." in lines
    assert "outcomes.inconclusive: The capture is too noisy to tell." in lines
    assert "controls: same firmware version" in lines
    assert "expected evidence: an evidence/ capture package" in lines
    assert any(line.startswith("decisions:") for line in lines)

    kb.add("F-0001", "ratio", CLAIM + " Edited.")
    lines = review_stage.task_show(kb.cfg, "claim-task-0001").splitlines()
    bound = [line for line in lines if line.startswith("binding: ")]
    assert bound[0] == (f"binding: fingerprint {rec.data['claim_fingerprint']}, file sha256 "
                        f"{rec.data['base_file_sha256']}")
    problems = bound[1:]
    assert "binding: current" not in problems
    assert any("'s fingerprint is now " in line for line in problems)
    assert any("file now hashes to " in line for line in problems)


# --- review list --------------------------------------------------------------------------------


def listed(kb, **kw):
    return review_stage.review_list(kb.cfg, **kw)


def test_review_list_orders_by_kind_then_id_and_shows_each_subject(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo, "confirmed"))
    installed(kb, "source-challenge", record_data("source-challenge", "source-challenge-0010"))               # a stale one: sha256 is a placeholder
    installed(kb, "source-challenge", record_data("source-challenge", "source-challenge-0002"))
    add_finding(kb, "3", LINE3)
    installed(kb, "claim-task", ct(kb))
    installed(kb, "checked-use", use(kb, status="open"))
    items = listed(kb)
    assert [item.id for item in items] == ["source-challenge-0001", "source-challenge-0002", "source-challenge-0010", "claim-task-0001", "checked-use-0001"]
    assert [item.kind for item in items] == ["source-challenge", "source-challenge", "source-challenge", "claim-task", "checked-use"]
    assert review_stage.format_listed(items[0]) == (
        f"source-challenge-0001 challenge confirmed {items[0].digest[:12]} {TRACE}:3-3 current")
    assert review_stage.format_listed(items[1]) == (
        f"source-challenge-0002 challenge open {items[1].digest[:12]} {TRACE}:3-3 stale")
    assert review_stage.format_listed(items[3]) == (
        f"claim-task-0001 task open {items[3].digest[:12]} replication of F-0001 current")
    assert review_stage.format_listed(items[4]) == (
        f"checked-use-0001 use open {items[4].digest[:12]} source-challenge-0001 in F-0001 excerpt 1 current")
    assert items[0].digest == subject_digest("source-challenge", next(
        r for r in load_view(kb.cfg).records if r.id == "source-challenge-0001").data)


def test_review_list_open_filter_and_skips_records_that_do_not_parse(kb, source_repo):
    installed(kb, "source-challenge", sc(source_repo, "confirmed"))
    installed(kb, "source-challenge", record_data("source-challenge", "source-challenge-0002", status="rejected"))
    installed(kb, "source-challenge", record_data("source-challenge", "source-challenge-0003"))
    kb.write(f"{SC_DIR}/source-challenge-0004.yaml", "- not a mapping\n")
    kb.write(f"{SC_DIR}/notes.yaml", "junk\n")
    assert [item.id for item in listed(kb, only_open=True)] == ["source-challenge-0003"]
    assert [item.status for item in listed(kb)] == ["confirmed", "rejected", "open"]


# --- the lock, the journal and the review root --------------------------------------------------


def test_a_staging_command_recovers_a_leftover_journal(kb, source_repo, capsys):
    journal.begin(kb.cfg, "put", ["findings/calibration/F-0001-ratio.md"])
    path = review_stage.challenge_new(kb.cfg, TRACE, (2, 2), "researcher-a")
    assert path.is_file()
    assert not kb.cfg.journal_path.exists()
    assert "the interrupted put may be partial" in capsys.readouterr().err


def test_a_staging_command_does_not_refuse_a_changed_review_root(kb, source_repo):
    installed(kb, "source-challenge", record_data("source-challenge", "source-challenge-0001"))
    kb.write(".kblam/tree.hash", f"kblam-tree-v2 other-review {'a' * 64}\n")
    assert writes.mutation_refusal(kb.cfg) is not None      # a mutating command would refuse here
    path = review_stage.challenge_new(kb.cfg, TRACE, (2, 2), "researcher-a")
    assert path.is_file()
    assert (kb.root / RECEIPTS / "source-challenge-0002.json").is_file()


def test_staging_leaves_the_review_root_the_registry_and_tree_hash_alone(kb, source_repo):
    kb.add("F-0001", "ratio", CLAIM)
    kb.write(f"{SC_DIR}/source-challenge-0001.yaml", dump_record(record_data("source-challenge", "source-challenge-0001")))
    tree_hash = (kb.root / ".kblam/tree.hash").read_bytes()
    review_before = {p.relative_to(kb.root).as_posix(): p.read_bytes()
                     for p in (kb.root / REVIEW).rglob("*") if p.is_file()}
    review_stage.challenge_new(kb.cfg, TRACE, (2, 2), "researcher-a")
    review_stage.task_new(kb.cfg, "F-0001", "replication", "researcher-a", "researcher-b")
    assert (kb.root / ".kblam/tree.hash").read_bytes() == tree_hash
    assert not (kb.root / ".kblam/review-ids").exists()
    assert {p.relative_to(kb.root).as_posix(): p.read_bytes()
            for p in (kb.root / REVIEW).rglob("*") if p.is_file()} == review_before


# --- R3e 1b: the command to run again once an unparseable record is fixed --------------------------


def test_use_review_names_the_command_to_run_again_after_a_damaged_challenge(kb, source_repo):
    """D49 for the step `use review` adds when the challenge it needs does not parse (R3e 1b): the refusal
    names kblam validate's line for the file and the command to run again once it is fixed. The probe puts
    the file back as it was and runs that command, which then stages the use."""
    installed(kb, "source-challenge", sc(source_repo))
    add_finding(kb, "3", LINE3)
    path = f"{SC_DIR}/source-challenge-0001.yaml"
    sound = (kb.root / path).read_bytes()
    kb.write(path, "- not a mapping\n")

    with pytest.raises(StoreError) as exc:
        review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 1, "reviewer-b", "researcher-a")
    assert str(exc.value) == (
        f"{path} did not parse (not a YAML mapping); run kblam validate and do what its line for {path} "
        f"says; once it is fixed, run kblam use review source-challenge-0001 F-0001 1 --by reviewer-b --proponent "
        f"researcher-a again")

    (kb.root / path).write_bytes(sound)                    # the fix its line names, run
    staged = review_stage.use_review(kb.cfg, "source-challenge-0001", "F-0001", 1, "reviewer-b", "researcher-a")
    assert staged == kb.root / STAGING / "checked-use-0001.yaml"    # the command it says to run again, run


# --- printed shell words ------------------------------------------------------------------------


def test_shell_word_quotes_a_word_that_starts_with_a_tilde_or_an_at():
    """A leading `~` would expand to a home path and `@` starts a glob qualifier in some shells, so a
    printed command quotes such a word even though both characters are safe inside one."""
    assert review_stage._shell_word("notes/trace.md") == "notes/trace.md"
    assert review_stage._shell_word("notes/~draft.md") == "notes/~draft.md"
    assert review_stage._shell_word("~notes.md") == "'~notes.md'"
    assert review_stage._shell_word("@notes.md") == "'@notes.md'"
    assert review_stage._shell_word("notes/it's.md") == "'notes/it'\\''s.md'"
