"""The console entry point: exit codes, root discovery and agent-facing output."""

from __future__ import annotations

import re
from importlib.metadata import PackageNotFoundError

import pytest

from kblam.cli import main

from conftest import DEFAULT_PROMPT_ID
from test_store import CLAIM_A, fill


def test_cli_new_put_validate_from_subdirectory(kb, monkeypatch, capsys):
    subdir = kb.root / "evidence"
    monkeypatch.chdir(subdir)  # root is found by walking up to kblam.toml

    assert main(["new", "calibration", "sensor curve types"]) == 0
    staged = kb.root / capsys.readouterr().out.strip()
    fill(staged, CLAIM_A)

    assert main(["put", str(staged)]) == 0
    assert "F-0001 -> findings/calibration/F-0001-sensor-curve-types.md" in capsys.readouterr().out
    assert main(["validate"]) == 0
    assert "OK (1 findings)" in capsys.readouterr().out


def test_cli_put_rejection_exits_nonzero(kb, capsys):
    root = ["--root", str(kb.root)]
    assert main(root + ["new", "calibration", "Superseded types"]) == 0
    staged = capsys.readouterr().out.strip()
    fill(kb.root / staged, CLAIM_A)
    assert main(root + ["put", staged]) == 1
    out = capsys.readouterr().out
    assert 'K4 .kblam/staging/F-0001-superseded-types.md:3: revision-history language "supersed"' in out
    assert "findings/ is unchanged" in out


def test_cli_validate_reports_hand_edit(kb, capsys):
    (kb.findings / "INDEX.md").write_text("edited\n", encoding="utf-8")
    assert main(["--root", str(kb.root), "validate"]) == 1
    assert "K7 findings/INDEX.md: INDEX.md differs" in capsys.readouterr().out
    assert main(["--root", str(kb.root), "index"]) == 0
    assert main(["--root", str(kb.root), "validate"]) == 0


def test_cli_without_config_explains(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["validate"]) == 2
    assert "no kblam.toml found" in capsys.readouterr().err


def test_cli_prompt_id_prints_the_configs_prompt_id(kb, capsys):
    """`kblam prompt-id`: the id of this project's wording, what [decider.thresholds] must record."""
    assert main(["--root", str(kb.root), "prompt-id"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == f"kblam prompt-id: {DEFAULT_PROMPT_ID}"

    toml = (kb.root / "kblam.toml").read_text(encoding="utf-8")
    changed = toml.replace("The claims are about different subjects.", "The claims are about other subjects.")
    assert changed != toml
    kb.write("kblam.toml", changed)
    assert main(["--root", str(kb.root), "prompt-id"]) == 0
    out = capsys.readouterr().out
    assert re.match(r"kblam prompt-id: [0-9a-f]{12}\n", out) and DEFAULT_PROMPT_ID not in out


# --- `kblam --version` (M6.12 F21) ---------------------------------------------------------------


class VersionedDist:
    """The parts of importlib.metadata.Distribution that `kblam --version` reads."""

    def __init__(self, version: str = "0.1.0", direct_url: str | None = None):
        self.version = version
        self.direct_url = direct_url

    def read_text(self, name: str) -> str | None:
        assert name == "direct_url.json"
        return self.direct_url


def version_output(monkeypatch, dist, capsys) -> str:
    monkeypatch.setattr("importlib.metadata.distribution", lambda name: dist)
    with pytest.raises(SystemExit) as stopping:
        main(["--version"])
    assert stopping.value.code == 0
    return capsys.readouterr().out


def test_version_prints_the_version_and_the_commit_the_install_records(monkeypatch, capsys):
    dist = VersionedDist(direct_url='{"url": "https://example.invalid/kblam", "vcs_info": {"vcs": "git", '
                                    '"commit_id": "abd7a558a8f90bc6d8bee6fb9bc51ceb061e9306"}}')
    assert version_output(monkeypatch, dist, capsys) == "kblam 0.1.0 (abd7a558a8f9)\n"


def test_version_prints_the_version_only_without_a_recorded_commit(monkeypatch, capsys):
    editable = '{"url": "file:///home/agent/kblam", "dir_info": {"editable": true}}'
    assert version_output(monkeypatch, VersionedDist(direct_url=editable), capsys) == "kblam 0.1.0\n"
    assert version_output(monkeypatch, VersionedDist(), capsys) == "kblam 0.1.0\n"
    assert version_output(monkeypatch, VersionedDist(direct_url="{not json"), capsys) == "kblam 0.1.0\n"


def test_version_works_outside_a_knowledge_base_and_without_package_metadata(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)  # no kblam.toml anywhere
    dist = VersionedDist(direct_url='{"vcs_info": {"commit_id": "abd7a558a8f9"}}')
    assert version_output(monkeypatch, dist, capsys) == "kblam 0.1.0 (abd7a558a8f9)\n"

    def missing(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr("importlib.metadata.distribution", missing)
    with pytest.raises(SystemExit) as stopping:
        main(["--version"])
    assert stopping.value.code == 0
    assert capsys.readouterr().out == "kblam (version unknown)\n"
