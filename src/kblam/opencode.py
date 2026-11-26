"""`kblam opencode-hook`: the OpenCode plugin's policy adapter (M6.12 lane C).

OpenCode's plugin writes one JSON request on stdin and reads one JSON object from stdout; the plugin
is the only caller. Policy is decided by `kblam.hook.decide_pre_tool` and `decide_stop`, so Claude
Code and OpenCode share one implementation and differ only in the JSON they speak.

Requests (all also carry `sessionID`, `agent`, `parentID`, `cwd` and `agent_type`):

- `{"event": "permission", "action": "edit" | "shell", "resources": [...]}` -> `{"effect": "allow"}`
  or `{"effect": "deny", "message": ...}`. An edit resource is a path (checked as Claude's Write); a
  shell resource is a command (checked as Bash and PowerShell, or the dialect `KBLAM_OPENCODE_SHELL`
  names).
- `{"event": "tool", "tool": "shell", "input": {"command", "workdir"}}` -> `{"allow": true}` or
  `{"allow": false, "message": ...}`. This is the same command with its workdir, resolved against the
  session directory (the permission event does not carry it).
- `{"event": "idle", ..., "stop_hook_active": bool, "background": n}` -> `{"block": false}` or
  `{"block": true, "reason": ...}`. A session with background work or an internal/read-only agent is
  skipped. `agent_type` is "" for a primary session and the agent ID (or "subagent") for a child, as
  Claude's adjudicator gate expects.

Any response may add `"note"`. A malformed request, an unknown event, a missing kblam.toml or any
unexpected error allows the action and adds a note: a hook must never stop an agent's unrelated work
(SPEC §8). The command always exits 0.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from kblam.config import Config, ConfigError, load_config
from kblam.hook import SKILL_POINTER, Decision, decide_pre_tool, decide_stop

EVENTS = ("permission", "tool", "idle")
SHELL_DIALECTS = ("Bash", "PowerShell")           # auto: deny if either parser finds a protected write
IDLE_SKIP_AGENTS = ("title", "summary", "compaction", "explore")   # internal or read-only sessions
NOTE_PREFIX = "kblam opencode-hook: "


# --- request pieces -----------------------------------------------------------------------------


def _base_dir(data: dict) -> Path:
    cwd = data.get("cwd")
    return Path(cwd) if isinstance(cwd, str) and cwd else Path.cwd()


def _agent_type(data: dict) -> str:
    """Claude's adjudicator gate reads `agent_type`: "" in the main session, the subagent's type in a
    child. The plugin computes it; recompute it from `parentID`/`agent` when it is absent."""
    given = data.get("agent_type")
    if isinstance(given, str):
        return given
    if data.get("parentID"):
        agent = data.get("agent")
        return agent if isinstance(agent, str) and agent else "subagent"
    return ""


def _dialects() -> tuple[str, ...]:
    """The shell syntaxes to parse: both when KBLAM_OPENCODE_SHELL is unset or "auto", else the one it
    names (powershell|bash). A value kblam does not know is treated as auto."""
    chosen = os.environ.get("KBLAM_OPENCODE_SHELL", "").strip().lower()
    if chosen in ("bash", "sh", "posix"):
        return ("Bash",)
    if chosen in ("powershell", "pwsh", "ps"):
        return ("PowerShell",)
    return SHELL_DIALECTS


def _config(root: Path | None, data: dict) -> Config:
    if root is not None:
        return load_config(root=root)
    return load_config(cwd=_base_dir(data))


# --- decisions ----------------------------------------------------------------------------------


def _shell(cfg: Config, command: str, cwd: Path, agent_type: str, dialects: tuple[str, ...]) -> Decision:
    """The shell guard under each dialect; deny if any denies, and keep every reason."""
    reasons: list[str] = []
    denied = False
    for tool_name in dialects:
        decision = decide_pre_tool(cfg, {"tool_name": tool_name, "tool_input": {"command": command},
                                         "cwd": str(cwd), "agent_type": agent_type})
        if decision.kind == "deny":
            denied = True
            reasons.append(decision.reason)
        elif decision.kind == "note":
            reasons.append(decision.reason)
    if denied:
        return Decision("deny", " ".join(dict.fromkeys(reasons)))
    if reasons:
        return Decision("note", " ".join(dict.fromkeys(reasons)))
    return Decision("allow")


def _permission(cfg: Config, data: dict) -> Decision:
    action, resources = data.get("action"), data.get("resources")
    if action not in ("edit", "shell"):
        return Decision("note", f"unknown permission action {action!r}; kblam handles edit and shell")
    if not isinstance(resources, list):
        return Decision("note", "the permission request has no resources list")
    cwd, agent_type = _base_dir(data), _agent_type(data)
    notes: list[str] = []
    for resource in resources:
        if not isinstance(resource, str):
            notes.append("a permission resource is not a string")
            continue
        if action == "edit":
            # A file tool's payload: the same guard Claude Code runs for Write and Edit.
            decision = decide_pre_tool(cfg, {"tool_name": "Write", "tool_input": {"file_path": resource},
                                             "cwd": str(cwd), "agent_type": agent_type})
        else:
            decision = _shell(cfg, resource, cwd, agent_type, _dialects())
        if decision.kind == "deny":
            return decision
        if decision.reason:
            notes.append(decision.reason)
    return Decision("allow", " ".join(dict.fromkeys(notes)))


def _tool(cfg: Config, data: dict) -> Decision:
    if data.get("tool") != "shell":
        return Decision("allow")
    tool_input = data.get("input")
    if not isinstance(tool_input, dict) or not isinstance(tool_input.get("command"), str):
        return Decision("note", "the shell tool request has no command string")
    cwd = _base_dir(data)
    workdir = tool_input.get("workdir")
    if isinstance(workdir, str) and workdir:
        path = Path(os.path.expanduser(os.path.expandvars(workdir)))
        cwd = path if path.is_absolute() else cwd / path
    return _shell(cfg, tool_input["command"], cwd, _agent_type(data), _dialects())


def _idle(cfg: Config, data: dict) -> Decision:
    background = data.get("background")
    if isinstance(background, int) and not isinstance(background, bool) and background > 0:
        return Decision("allow")   # the session still has work; it is not going idle yet
    agent = data.get("agent")
    if isinstance(agent, str) and agent in IDLE_SKIP_AGENTS:
        return Decision("allow")   # internal or read-only sessions cannot fix findings/
    event = "SubagentStop" if data.get("parentID") else "Stop"
    return decide_stop(cfg, event, {"cwd": str(_base_dir(data)), "agent_type": _agent_type(data),
                                    "stop_hook_active": data.get("stop_hook_active") is True})


# --- output -------------------------------------------------------------------------------------


def _message(decision: Decision) -> str:
    """The deny/block text, with the skill pointer Claude Code's hook adds to the same reason."""
    if decision.kind == "block":
        return f"{decision.reason}\n{SKILL_POINTER}"
    return f"{decision.reason} {SKILL_POINTER}"


def _emit(event: str | None, decision: Decision) -> None:
    note = decision.reason if decision.kind in ("allow", "note") else ""
    if event == "permission":
        payload = ({"effect": "deny", "message": _message(decision)} if decision.kind == "deny"
                   else {"effect": "allow"})
    elif event == "tool":
        payload = ({"allow": False, "message": _message(decision)} if decision.kind == "deny"
                   else {"allow": True})
    elif event == "idle":
        payload = ({"block": True, "reason": _message(decision)} if decision.kind == "block"
                   else {"block": False})
    else:  # malformed or unknown request: one object that every caller can read as allow
        payload = {"effect": "allow", "allow": True, "block": False}
    if note:
        payload["note"] = NOTE_PREFIX + note
    sys.stdout.write(json.dumps(payload) + "\n")


def run(root: Path | None = None) -> int:
    """Answer one OpenCode plugin request. Always exits 0: a deny or block is carried by the JSON."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    try:
        data = json.loads(sys.stdin.read())
    except (ValueError, OSError) as exc:
        _emit(None, Decision("note", f"request is not JSON ({exc})"))
        return 0
    if not isinstance(data, dict):
        _emit(None, Decision("note", "request is not a JSON object"))
        return 0
    event = data.get("event")
    if event not in EVENTS:
        _emit(event if isinstance(event, str) else None,
              Decision("note", f"unknown event {event!r}; kblam handles {', '.join(EVENTS)}"))
        return 0
    try:
        cfg = _config(root, data)
    except ConfigError as exc:   # includes NoConfig: no knowledge base here
        _emit(event, Decision("note", str(exc)))
        return 0
    try:
        if event == "permission":
            decision = _permission(cfg, data)
        elif event == "tool":
            decision = _tool(cfg, data)
        else:
            decision = _idle(cfg, data)
    except Exception as exc:  # a hook must never break the agent's work (SPEC §8)
        decision = Decision("note", f"unexpected {type(exc).__name__}: {exc}")
    _emit(event, decision)
    return 0
