"""M6.12 lane C: `kblam opencode-hook`, the OpenCode plugin's adapter. It maps OpenCode's permission,
tool and idle events onto the same decisions as `kblam hook`, and it always exits 0. The edit, shell
and idle fixtures reuse test_hook's KB and fake decider, so nothing here touches the network."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from kblam import entry
from kblam import opencode
from kblam.hook import Decision, SKILL_POINTER

from conftest import KBLAM_TOML, NO_EMBEDDINGS, PROMPT_TOML
from test_check import E1, jkb  # noqa: F401 (the fake decider; jkb is a fixture)
from test_hook import hkb  # noqa: F401 (the fake decider behind the Stop check)


@pytest.fixture(autouse=True)
def no_project_dir(monkeypatch):
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.delenv("KBLAM_OPENCODE_SHELL", raising=False)


def call(payload, monkeypatch, capsys, *, argv_root: Path | None = None):
    """Run `kblam opencode-hook` through the console entry point; (exit code, stdout JSON, stderr)."""
    text = payload if isinstance(payload, str) else json.dumps(payload)
    capsys.readouterr()  # drop fixture setup output
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))
    argv = (["--root", str(argv_root)] if argv_root else []) + ["opencode-hook"]
    code = entry.main(argv)
    out, err = capsys.readouterr()
    return code, (json.loads(out) if out.strip() else None), err


def event(kb, kind: str, **fields) -> dict:
    """An OpenCode request from a primary session in `kb`'s repository."""
    payload = {"event": kind, "sessionID": "ses_1", "agent": "build", "parentID": None,
               "cwd": str(kb.root), "agent_type": ""}
    payload.update(fields)
    return payload


def permission(kb, action: str, resources: list[str], **fields) -> dict:
    return event(kb, "permission", action=action, resources=resources, **fields)


def shell_tool(kb, command: str, workdir: str | None = None, **fields) -> dict:
    tool_input = {"command": command} | ({"workdir": workdir} if workdir is not None else {})
    return event(kb, "tool", tool="shell", input=tool_input, **fields)


def idle(kb, **fields) -> dict:
    values = {"stop_hook_active": False, "background": 0} | fields
    return event(kb, "idle", **values)


def denied(answer) -> str:
    assert answer["effect"] == "deny"
    assert answer["message"].endswith(SKILL_POINTER)
    return answer["message"]


# --- permission: edit ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel, expect", [
    ("findings/calibration/F-0001-motor.md", "findings/ is written only by kblam put"),
    ("findings/INDEX.md", "findings/ is written only by kblam put"),
    ("research-review/challenges/source-challenge-0001.yaml", "under research-review/ denied"),
    (".kblam/tree.hash", "under .kblam/ denied"),
    ("kblam.toml", "only a person changes it"),
    ("kblam.resolutions.jsonl", "only kblam resolve writes it"),
    (".git/kblam/approvals.json", "commands approved on this machine"),
])
def test_permission_edit_denies_the_protected_paths(kb, monkeypatch, capsys, rel, expect):
    (kb.root / ".git").mkdir()  # the approvals live in the repository's git directory
    for resource in (rel, str(kb.root / rel)):
        code, answer, _ = call(permission(kb, "edit", [resource]), monkeypatch, capsys)
        assert code == 0 and expect in denied(answer)


@pytest.mark.parametrize("rel", [".kblam/staging/F-0001-motor.md", ".kblam/review-staging/claim-task-0001.yaml",
                                 "src/tool.py", "CLAUDE.md"])
def test_permission_edit_allows_staging_and_ordinary_files(kb, monkeypatch, capsys, rel):
    code, answer, _ = call(permission(kb, "edit", [rel]), monkeypatch, capsys)
    assert (code, answer) == (0, {"effect": "allow"})


def test_permission_edit_denies_when_any_resource_is_protected(kb, monkeypatch, capsys):
    code, answer, _ = call(permission(kb, "edit", ["src/tool.py", "findings/INDEX.md"]), monkeypatch, capsys)
    assert code == 0 and "findings/ is written only by kblam put" in denied(answer)


# --- permission: shell --------------------------------------------------------------------------


@pytest.mark.parametrize("command, expect", [
    ("echo x > findings/INDEX.md", "writes under findings/"),
    ("rm findings/calibration/F-0001-motor.md", "removes findings"),
    ("rm -rf research-review", "under research-review/ denied"),
    ("echo x > .kblam/tree.hash", "under .kblam/ denied"),
    ("echo x >> kblam.toml", "writing kblam.toml"),
    ("echo x > kblam.resolutions.jsonl", "writing kblam.resolutions.jsonl"),
])
def test_permission_shell_denies_writes_and_removals(kb, monkeypatch, capsys, command, expect):
    kb.add("F-0001", "motor", E1)
    code, answer, _ = call(permission(kb, "shell", [command]), monkeypatch, capsys)
    assert code == 0 and expect in denied(answer)


@pytest.mark.parametrize("command, expect", [
    ("Remove-Item findings/calibration/F-0001-motor.md", "removes findings"),
    ("'x' | Set-Content findings/INDEX.md", "writes under findings/"),
])
def test_permission_shell_denies_powershell_writes_and_removals(kb, monkeypatch, capsys, command, expect):
    kb.add("F-0001", "motor", E1)
    monkeypatch.setenv("KBLAM_OPENCODE_SHELL", "powershell")
    code, answer, _ = call(permission(kb, "shell", [command]), monkeypatch, capsys)
    assert code == 0 and expect in denied(answer)


def test_permission_shell_denies_the_approvals_folder(kb, monkeypatch, capsys):
    (kb.root / ".git").mkdir()
    code, answer, _ = call(permission(kb, "shell", ["echo x > .git/kblam/approvals.json"]),
                           monkeypatch, capsys)
    assert code == 0 and "commands approved on this machine" in denied(answer)


def test_permission_shell_parses_both_dialects_by_default(kb, monkeypatch, capsys):
    """Auto: a command only one dialect can see as a write is still denied."""
    powershell = "Set-Content -Path findings/INDEX.md -Value x"
    bash = "echo x > findings/INDEX.md"
    for command in (powershell, bash):
        code, answer, _ = call(permission(kb, "shell", [command]), monkeypatch, capsys)
        assert code == 0 and "writes under findings/" in denied(answer)


def test_permission_shell_honours_the_dialect_setting(kb, monkeypatch, capsys):
    powershell = "Set-Content -Path findings/INDEX.md -Value x"
    monkeypatch.setenv("KBLAM_OPENCODE_SHELL", "bash")
    code, answer, _ = call(permission(kb, "shell", [powershell]), monkeypatch, capsys)
    assert (code, answer) == (0, {"effect": "allow"})   # the Bash lexer has no Set-Content
    monkeypatch.setenv("KBLAM_OPENCODE_SHELL", "powershell")
    code, answer, _ = call(permission(kb, "shell", [powershell]), monkeypatch, capsys)
    assert code == 0 and "writes under findings/" in denied(answer)


@pytest.mark.parametrize("command", ["tee -a findings/INDEX.md", "sed -i 's/x/y/' findings/INDEX.md"])
def test_permission_shell_auto_denies_a_bash_only_write(kb, monkeypatch, capsys, command):
    """Auto parses Bash too: tee and sed are invisible to the PowerShell guard."""
    code, answer, _ = call(permission(kb, "shell", [command]), monkeypatch, capsys)
    assert code == 0 and "writes under findings/" in denied(answer)


@pytest.mark.parametrize("command", ["rg motor findings/", "cat kblam.toml", "Get-Content findings/INDEX.md"])
def test_permission_shell_allows_read_only_commands(kb, monkeypatch, capsys, command):
    assert call(permission(kb, "shell", [command]), monkeypatch, capsys) == (0, {"effect": "allow"}, "")


def test_permission_shell_denies_when_any_resource_is_protected(kb, monkeypatch, capsys):
    code, answer, _ = call(permission(kb, "shell", ["rg motor findings/", "rm -rf .kblam"]),
                           monkeypatch, capsys)
    assert code == 0 and "under .kblam/ denied" in denied(answer)


def test_permission_deny_keeps_the_adjudicator_gate(kb, monkeypatch, capsys):
    """agent_type is "" in the main session and the agent's ID in a child (hook.py's gate)."""
    kb.write("kblam.toml", KBLAM_TOML + 'adjudicators = ["adjudicator"]\n' + NO_EMBEDDINGS + PROMPT_TOML)
    command = "kblam resolve item-0001 --distinct 'the source says 95'"
    code, answer, _ = call(permission(kb, "shell", [command]), monkeypatch, capsys)
    assert (code, answer) == (0, {"effect": "allow"})
    code, answer, _ = call(permission(kb, "shell", [command], agent_type="reviewer", parentID="ses_0"),
                           monkeypatch, capsys)
    assert code == 0 and "the adjudicator's command" in denied(answer)
    assert 'agent type "reviewer"' in denied(answer)


def test_agent_type_is_recomputed_when_the_request_omits_it(kb, monkeypatch, capsys):
    """A request without agent_type gets the child mapping: the agent, or "subagent" when absent."""
    kb.write("kblam.toml", KBLAM_TOML + 'adjudicators = ["reviewer"]\n' + NO_EMBEDDINGS + PROMPT_TOML)
    command = "kblam resolve item-0001 --distinct 'the source says 95'"
    listed = permission(kb, "shell", [command], parentID="ses_0", agent="reviewer")
    listed.pop("agent_type")
    assert call(listed, monkeypatch, capsys)[:2] == (0, {"effect": "allow"})
    unnamed = permission(kb, "shell", [command], parentID="ses_0", agent=None)
    unnamed.pop("agent_type")
    code, answer, _ = call(unnamed, monkeypatch, capsys)
    assert code == 0 and 'agent type "subagent"' in denied(answer)


# --- tool: shell --------------------------------------------------------------------------------


def test_tool_shell_allows_an_ordinary_command(kb, monkeypatch, capsys):
    assert call(shell_tool(kb, "rg motor findings/"), monkeypatch, capsys) == (0, {"allow": True}, "")


def test_tool_shell_resolves_a_relative_workdir(kb, monkeypatch, capsys):
    kb.add("F-0001", "motor", E1)
    command = "../../findings/calibration/F-0001-motor.md"   # outside the KB from the session directory
    assert call(shell_tool(kb, f"rm {command}"), monkeypatch, capsys) == (0, {"allow": True}, "")
    code, answer, _ = call(shell_tool(kb, f"rm {command}", workdir="evidence/sub"), monkeypatch, capsys)
    assert code == 0 and answer["allow"] is False
    assert "removes findings" in answer["message"] and answer["message"].endswith(SKILL_POINTER)


def test_tool_shell_uses_an_absolute_workdir(kb, monkeypatch, capsys):
    kb.add("F-0001", "motor", E1)
    command = "rm ../findings/calibration/F-0001-motor.md"   # inside the KB only from evidence/
    code, answer, _ = call(shell_tool(kb, command, workdir=str(kb.root / "evidence")), monkeypatch, capsys)
    assert code == 0 and "removes findings" in answer["message"]


def test_tool_event_for_another_tool_is_allowed(kb, monkeypatch, capsys):
    payload = event(kb, "tool", tool="read", input={"filePath": "findings/INDEX.md"})
    assert call(payload, monkeypatch, capsys) == (0, {"allow": True}, "")


# --- idle ---------------------------------------------------------------------------------------


def test_idle_blocks_a_dirty_tree(hkb, monkeypatch, capsys):
    hkb.add("F-0001", "motor", E1)
    (hkb.findings / "calibration" / "notes.md").write_text("scratch\n", encoding="utf-8")
    code, answer, _ = call(idle(hkb), monkeypatch, capsys)
    assert code == 0 and answer["block"] is True
    assert "K8" in answer["reason"] and "notes.md" in answer["reason"]
    assert answer["reason"].endswith(SKILL_POINTER)


def test_idle_allows_a_clean_tree(hkb, monkeypatch, capsys):
    hkb.add("F-0001", "motor", E1)
    assert call(idle(hkb), monkeypatch, capsys) == (0, {"block": False}, "")
    assert hkb.fake.requests == []


@pytest.mark.parametrize("field", [{"background": 1}, {"agent": "explore"}, {"agent": "title"},
                                   {"agent": "summary"}, {"agent": "compaction"}])
def test_idle_skips_background_work_and_read_only_agents(hkb, monkeypatch, capsys, field):
    hkb.add("F-0001", "motor", E1)
    (hkb.findings / "calibration" / "notes.md").write_text("scratch\n", encoding="utf-8")
    payload = {"background": 0, **idle(hkb), **field}
    assert call(payload, monkeypatch, capsys) == (0, {"block": False}, "")
    assert hkb.fake.requests == []


def test_idle_honours_the_stop_block_loop_guard(hkb, monkeypatch, capsys):
    hkb.add("F-0001", "motor", E1)
    (hkb.findings / "calibration" / "notes.md").write_text("scratch\n", encoding="utf-8")
    first = call(idle(hkb), monkeypatch, capsys)[1]
    assert first["block"] is True

    # the agent continued because of that block and nothing changed: release it, with a note
    code, answer, _ = call(idle(hkb, stop_hook_active=True), monkeypatch, capsys)
    assert code == 0 and answer["block"] is False and "unchanged since the last block" in answer["note"]

    # continuing, but findings/ changed and still fails: block again
    (hkb.findings / "calibration" / "more.md").write_text("scratch\n", encoding="utf-8")
    assert call(idle(hkb, stop_hook_active=True), monkeypatch, capsys)[1]["block"] is True


def test_idle_of_a_child_session_is_a_subagent_stop(hkb, monkeypatch, capsys):
    hkb.add("F-0001", "motor", E1)
    (hkb.findings / "calibration" / "notes.md").write_text("scratch\n", encoding="utf-8")
    payload = idle(hkb, parentID="ses_0", agent="reviewer", agent_type="reviewer")
    code, answer, _ = call(payload, monkeypatch, capsys)
    assert code == 0 and "K8" in answer["reason"]


def test_idle_maps_a_child_session_to_subagent_stop_and_keeps_agent_type(hkb, monkeypatch, capsys):
    """The adapter never invents a gate answer: "" is the main session, the child's agent otherwise."""
    seen = {}

    def capture(cfg, event, data):
        seen.update(event=event, data=data)
        return Decision("allow")

    monkeypatch.setattr(opencode, "decide_stop", capture)
    assert call(idle(hkb), monkeypatch, capsys) == (0, {"block": False}, "")
    assert seen["event"] == "Stop" and seen["data"]["agent_type"] == ""
    assert seen["data"]["stop_hook_active"] is False
    assert call(idle(hkb, parentID="ses_0", agent="reviewer", agent_type="reviewer",
                     stop_hook_active=True), monkeypatch, capsys) == (0, {"block": False}, "")
    assert seen["event"] == "SubagentStop" and seen["data"]["agent_type"] == "reviewer"
    assert seen["data"]["stop_hook_active"] is True


# --- failing open -------------------------------------------------------------------------------


def test_malformed_json_allows_with_a_note(monkeypatch, capsys):
    code, answer, _ = call("not json", monkeypatch, capsys)
    assert code == 0 and answer["effect"] == "allow" and answer["allow"] is True and answer["block"] is False
    assert "not JSON" in answer["note"]


def test_a_request_that_is_not_an_object_allows_with_a_note(monkeypatch, capsys):
    code, answer, _ = call("[1, 2]", monkeypatch, capsys)
    assert code == 0 and answer["block"] is False and "not a JSON object" in answer["note"]


def test_an_unknown_event_allows_with_a_note(monkeypatch, capsys):
    code, answer, _ = call({"event": "startup"}, monkeypatch, capsys)
    assert code == 0 and answer["block"] is False and "unknown event" in answer["note"]


def test_a_missing_config_allows_with_a_note(tmp_path, monkeypatch, capsys):
    plain = tmp_path / "plain"
    plain.mkdir()
    payload = {"event": "permission", "action": "edit", "resources": ["findings/INDEX.md"],
               "sessionID": "ses_1", "agent": "build", "parentID": None, "cwd": str(plain), "agent_type": ""}
    code, answer, _ = call(payload, monkeypatch, capsys)
    assert (code, answer["effect"]) == (0, "allow")
    assert "no kblam.toml" in answer["note"]


def test_an_invalid_config_allows_with_a_note(kb, monkeypatch, capsys):
    kb.write("kblam.toml", "[kb]\nroot = 7\n")
    code, answer, _ = call(permission(kb, "edit", ["findings/INDEX.md"]), monkeypatch, capsys)
    assert (code, answer["effect"]) == (0, "allow") and "[kb] root must be str" in answer["note"]


@pytest.mark.parametrize("event_name, fields", [
    ("permission", {"action": "edit", "resources": [7]}),
    ("permission", {"action": "delete", "resources": ["x"]}),
    ("permission", {"action": "shell", "resources": "echo x"}),
    ("tool", {"tool": "shell", "input": {}}),
    ("tool", {"tool": "shell", "input": {"command": 7}}),
])
def test_a_malformed_event_fails_open(kb, monkeypatch, capsys, event_name, fields):
    code, answer, _ = call(event(kb, event_name, **fields), monkeypatch, capsys)
    assert code == 0 and answer["note"].startswith("kblam opencode-hook: ")


def test_root_option_is_honoured(tmp_path, monkeypatch, capsys):
    kb_root = tmp_path / "kb"
    kb_root.mkdir()
    (kb_root / "kblam.toml").write_text(KBLAM_TOML, encoding="utf-8")
    payload = {"event": "permission", "action": "edit",
               "resources": [str(kb_root / "findings" / "INDEX.md")],
               "sessionID": "ses_1", "agent": "build", "parentID": None, "cwd": str(tmp_path), "agent_type": ""}
    code, answer, _ = call(payload, monkeypatch, capsys, argv_root=kb_root)
    assert code == 0 and answer["effect"] == "deny"


def test_opencode_hook_is_dispatched_without_the_cli(kb):
    """The fast path: `kblam opencode-hook` does not import the CLI or the decider client."""
    probe = ("import json, sys; from kblam.entry import main; code = main(['opencode-hook']); "
             "print(json.dumps([code, 'kblam.cli' in sys.modules, 'kblam.decider' in sys.modules]))")
    payload = json.dumps({"event": "permission", "action": "edit",
                          "resources": [str(kb.root / "src" / "a.py")], "sessionID": "ses_1",
                          "agent": "build", "parentID": None, "cwd": str(kb.root), "agent_type": ""})
    done = subprocess.run([sys.executable, "-c", probe], input=payload, capture_output=True, text=True,
                          check=True, env={k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"})
    # the hook itself writes one JSON line first; the probe's answer is the last line
    assert json.loads(done.stdout.strip().splitlines()[-1]) == [0, False, False]


def test_every_answer_is_one_json_object_and_exits_zero(kb, monkeypatch, capsys):
    payloads = [permission(kb, "edit", ["findings/INDEX.md"]), permission(kb, "shell", ["rg motor findings/"]),
                shell_tool(kb, "rg motor findings/"), idle(kb), {"event": "nope"}, "not json"]
    for payload in payloads:
        code, answer, err = call(payload, monkeypatch, capsys)
        assert code == 0 and isinstance(answer, dict) and err == ""
