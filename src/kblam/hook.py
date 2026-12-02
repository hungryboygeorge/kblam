"""`kblam hook <event>`: the Claude Code hooks (SPEC §8 items 1-3).

Claude Code sends the hook's input as JSON on stdin; the answer is JSON on stdout. Allowing is
silence, so the normal permission flow still applies. With no kblam.toml there is no knowledge base,
and the hook is silent. A hook never stops an agent's unrelated work: with an unreadable or invalid
kblam.toml, malformed input or any unexpected error it allows the action and prints a note.

- PreToolUse (Write, Edit, NotebookEdit): deny a target under findings/, the review root, .kblam/
  outside .kblam/staging/ and .kblam/review-staging/, the repository's kblam.toml (its rules and where
  the key goes) or its kblam.resolutions.jsonl (only kblam resolve writes it).
- PreToolUse (Bash, PowerShell): deny a command that visibly writes under findings/ or the review
  root, removes a finding, or writes or removes protected state, config or resolutions. Under the
  review root a removal is denied for a record, kind folder or root, not for stray files. With [kb]
  adjudicators set, also deny kblam resolve and kblam rm to an agent type not listed there.
- Stop, SubagentStop: silent while findings/ and the review root are as kblam last wrote them
  (tree.hash); otherwise check and validate, and block with the failures. With no tree.hash only
  deterministic rules run, never the decider. SubagentStop is silent for Claude Code's internal agents
  (empty agent_type), which cannot fix findings/.

Only the Stop path imports the validator and the decider client, so a PreToolUse call stays fast.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

from kblam.config import CONFIG_NAME, RESOLUTIONS_NAME, Config, ConfigError, NoConfig, load_config
from kblam.gitdir import kblam_git_dir

SKILL_POINTER = "Load the kblam-write skill for how to fix this."
STATE_USE = (".kblam/ holds kblam's own state and only kblam writes it; stage findings under .kblam/staging/ "
             "(kblam new, kblam edit).")
CONFIG_USE = (f"{CONFIG_NAME} sets the rules kblam enforces and where kblam sends the decision model's API "
              f"key, so only a person changes it; ask the user to make the change you need.")
RESOLUTIONS_USE = (f"{RESOLUTIONS_NAME} records the adjudicator's resolutions, and only kblam resolve writes "
                   f"it: the adjudicator closes an item the decider misread with kblam resolve <item-id> --distinct "
                   f"\"<reason>\", and any other agent sends the item ID to the coordinator or librarian.")
APPROVALS_USE = ("That folder holds the check: commands approved on this machine, and only kblam recheck "
                 "writes it: an agent approves a command by running kblam recheck with --approve and the "
                 "digest of the block printed for it, and a person approves one at a terminal; when "
                 "kblam.toml sets recheck_person_approval = true, only a person approves one, at a "
                 "terminal. An agent never writes that file itself.")
REMOVAL_USE = ("Removing a finding is the adjudicator's decision: once a merge has moved everything a finding "
               "states into another, the adjudicator removes it with kblam rm <id> --merged-into <target>. "
               "Any other agent sends the finding IDs to the coordinator or librarian.")
REVIEW_USE = ("Review records are written only by kblam: stage one with kblam challenge new, kblam task new "
              "or kblam use review (or kblam challenge/task edit), edit it under .kblam/review-staging/, "
              "then kblam put it.")
REVIEW_KIND_FOLDERS = ("challenges", "tasks", "uses")   # <review root>/<kind> (records.KINDS)
REVIEW_RECORD_KINDS = ("source-challenge", "claim-task", "checked-use")   # records.KINDS' ID prefixes
REVIEW_RECORD_GLOBS = tuple(f"{kind}-*.yaml" for kind in REVIEW_RECORD_KINDS)
REVIEW_RECORD_SAMPLES = tuple(f"{kind}-0001.yaml" for kind in REVIEW_RECORD_KINDS)  # one names a record
# fnmatch folds case on the platforms whose paths do (`fnmatch.fnmatch`, not `fnmatchcase`); these
# two match that, so a glob is judged the same way on Windows and on a case-sensitive filesystem.
_CASE = re.IGNORECASE if os.path.normcase("A") == "a" else 0


def _leading_parts(word: str) -> str:
    """A regex matching every leading part of `word` and of `word-`: the literal text a glob may spell
    before its first glob character in the name of a record of `word`'s kind."""
    pattern = ""
    for char in reversed(word + "-"):
        pattern = re.escape(char) + (f"(?:{pattern})?" if pattern else "")
    return pattern


def _trailing_parts(word: str) -> str:
    """A regex matching every trailing part of `word-`, longest first: the literal text a glob may spell
    after its last glob character, up to a record name's digits."""
    return "|".join(re.escape(word[index:]) + "-" for index in range(len(word))) + "|-"


# A record file's name is <kind>-<4+ digits>.yaml, for the three kinds above. A glob names a record
# when the literal text before its first glob character could begin such a name and the literal text
# after its last could end one: REVIEW_RECORD_HEAD_RE matches every prefix (a partial kind word, the
# digits cut short, an incomplete dot and extension), REVIEW_RECORD_TAIL_RE every suffix.
_KINDS_PATTERN = "|".join(REVIEW_RECORD_KINDS)
REVIEW_RECORD_HEAD_RE = re.compile(
    rf"(?:{'|'.join(_leading_parts(kind) for kind in REVIEW_RECORD_KINDS)}"
    rf"|(?:{_KINDS_PATTERN})-[0-9]*(?:\.(?:y|ya|yam)?)?"
    rf"|(?:{_KINDS_PATTERN})-[0-9]{{4,}}\.yaml)?", _CASE)
REVIEW_RECORD_TAIL_RE = re.compile(
    rf"(?:l|ml|aml|yaml|(?:{'|'.join(_trailing_parts(kind) for kind in REVIEW_RECORD_KINDS)})?"
    rf"[0-9]*\.yaml)?", _CASE)
# A record's file name, as kblam.records.FILENAME_RE has it (that module imports ruamel, too slow to
# load here), case-folded as fnmatch folds it. A name with no glob character is a record only when it
# matches this, so a stray file in a kind folder (`source-challenge-draft.yaml`) can be removed (a
# K13 stray-file error is fixed that way); a glob is judged by the two regexes above instead.
RECORD_NAME_RE = re.compile(rf"^(({_KINDS_PATTERN})-(\d{{4,}}))\.yaml$", _CASE)
GLOB_CHARS = "*?["

FILE_TOOLS = {"Write": "file_path", "Edit": "file_path", "NotebookEdit": "notebook_path"}  # no MultiEdit tool
SHELL_TOOLS = ("Bash", "PowerShell")
STOP_EVENTS = ("Stop", "SubagentStop")
STOP_BLOCK_NAME = "stop-block"     # .kblam/stop-block: the tree digest at the Stop hook's last block
MAX_BLOCK_LINES = 30               # failures quoted in a Stop block; the rest are counted
ADJUDICATOR_COMMANDS = ("resolve", "rm")  # the kblam subcommands the adjudicator gate keeps (SPEC §8 item 2)
# A finding's filename, as kblam.finding.FILENAME_RE has it (that module imports ruamel, too slow to load
# here). On Windows the paths it is matched against are case-folded by os.path.normcase.
FINDING_NAME_RE = re.compile(r"^F-\d{4,}-[a-z0-9]+(?:-[a-z0-9]+)*\.md$",
                             re.IGNORECASE if sys.platform == "win32" else 0)

# --- output -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    """One policy answer, before a hook dialect formats it (M6.12 lane C: Claude Code and OpenCode
    share the decision and differ only in the JSON they emit).

    kind is "allow" (nothing to say), "deny" (a tool call), "block" (a stop) or "note" (allow, and
    say why the check did not run). `reason` is the message without the skill pointer, which each
    emitter adds.
    """
    kind: str
    reason: str = ""


ALLOW = Decision("allow")


def _note(text: str) -> Decision:
    """Allow, and tell the user why the check did not run."""
    return Decision("note", text)


def _deny(reason: str) -> Decision:
    return Decision("deny", reason)


def _block(reason: str) -> Decision:
    return Decision("block", reason)


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")


def _format(event: str, decision: Decision) -> int:
    """Emit Claude Code's JSON for `decision`; a hook always exits 0, even for a deny or a block."""
    if decision.kind == "deny":
        _emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                      "permissionDecisionReason": f"{decision.reason} {SKILL_POINTER}"}})
    elif decision.kind == "block":
        _emit({"decision": "block", "reason": f"{decision.reason}\n{SKILL_POINTER}"})
    elif decision.kind == "note":
        _emit({"systemMessage": f"kblam hook {event}: {decision.reason}; allowed"})
    return 0


# --- paths --------------------------------------------------------------------------------------


def _base_dir(data: dict) -> Path:
    cwd = data.get("cwd")
    return Path(cwd) if isinstance(cwd, str) and cwd else Path.cwd()


def _config(root: Path | None, data: dict) -> Config:
    if root is not None:
        return load_config(root=root)
    project = os.environ.get("CLAUDE_PROJECT_DIR")
    return load_config(cwd=Path(project) if project else _base_dir(data))


def _absolute(raw: str, base: Path, *, backslash: bool = False) -> str:
    """`raw` as an absolute, lexically normalised path (it may hold globs). With `backslash`
    (PowerShell), `\\` separates segments on every platform, as it does in PowerShell itself."""
    text = os.path.expanduser(os.path.expandvars(raw))
    if backslash:
        text = text.replace("\\", "/")
    if sys.platform == "win32":
        text = re.sub(r"^/([A-Za-z])(?=/|$)", r"\1:", text)  # Git Bash /c/Users -> c:/Users
    return os.path.normcase(os.path.normpath(os.path.join(base, text)))


def _forms(path: str) -> set[str]:
    """`path` as written and with symlinks resolved. The root kblam finds is a resolved path, so a
    repository reached through a symlinked directory (the hook's cwd, CLAUDE_PROJECT_DIR, or the path
    an agent was given) would not compare equal to it lexically. realpath accepts paths that do not
    exist and leaves glob characters alone."""
    try:
        return {path, os.path.normcase(os.path.realpath(path))}
    except (OSError, ValueError):  # e.g. an embedded NUL; the lexical form still counts
        return {path}


def _within(path: str, directory: Path) -> bool:
    """Whether `path` (one of _forms) is `directory` or inside it, as written or resolved."""
    return bool(_below(path, directory))


def _below(path: str, directory: Path) -> list[tuple[str, ...]]:
    """The segments of `path` (one of _forms) below each form of `directory` that holds it: () for the
    directory itself, nothing when `path` is outside it."""
    found = []
    for top in _forms(os.path.normcase(os.path.normpath(directory))):
        if path == top:
            found.append(())
        elif path.startswith(top.rstrip(os.sep) + os.sep):
            found.append(tuple(path[len(top.rstrip(os.sep)) + 1:].split(os.sep)))
    return found


def _holds_findings(directory: str, depth: int) -> bool:
    """Whether a finding file lies, on disk, directly in `directory` (depth 0: a topic folder) or directly
    in one of its folders (depth 1: the KB root)."""
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if depth and entry.is_dir() and _holds_findings(entry.path, depth - 1):
                    return True
                if not depth and FINDING_NAME_RE.match(entry.name) and entry.is_file():
                    return True
    except OSError:  # missing, not a directory, unreadable: nothing to remove there
        pass
    return False


def _glob_tokens(name: str) -> list[tuple[int, int]]:
    """The spans of `name`'s glob tokens, read as fnmatch reads them: `*` and `?` take one character
    each, and `[...]` is one token from its `[` through its closing `]` (a `]` straight after `[` or
    `[!` is a member of the set, not the end of it). An unclosed `[` is a literal character."""
    spans: list[tuple[int, int]] = []
    i, size = 0, len(name)
    while i < size:
        char = name[i]
        if char in "*?":
            spans.append((i, i + 1))
        elif char == "[":
            j = i + 1
            j += 1 if j < size and name[j] == "!" else 0
            j += 1 if j < size and name[j] == "]" else 0
            end = name.find("]", j)
            if end != -1:
                spans.append((i, end + 1))
                i = end
        i += 1
    return spans


def _names_a_record(name: str) -> bool:
    """`name` is a review record file's name, or a glob that could name one (SPEC §8: source-challenge-*,
    claim-task-* and checked-use-*.yaml). A name with no glob character is a record only when it is one
    (RECORD_NAME_RE), so a stray file in a kind folder can be removed."""
    spans = _glob_tokens(name)
    if not spans:
        return bool(RECORD_NAME_RE.fullmatch(name))
    if any(fnmatch.fnmatch(name, pattern) for pattern in REVIEW_RECORD_GLOBS):
        return True
    if any(fnmatch.fnmatch(sample, name) for sample in REVIEW_RECORD_SAMPLES):
        return True
    # A glob that does not begin with a literal kind (`c?-0010.yaml`, `[s]ource-0010.yaml`, `*0010*`):
    # the samples above miss it, so deny when the literal text before its first glob token could begin a
    # record name and the literal text after its last could end one (the registry backstop is SPEC
    # 1155-1156). Deliberately over-broad: it ignores the text between the tokens, and so denies some
    # globs that name no record.
    head, tail = name[:spans[0][0]], name[spans[-1][1]:]
    return bool(REVIEW_RECORD_HEAD_RE.fullmatch(head) and REVIEW_RECORD_TAIL_RE.fullmatch(tail))


def _review_removal(raw: str, base: Path, root: Path, *, backslash: bool = False) -> bool:
    """SPEC §8: removing the review root, a kind folder or a record file (or a glob that could name one
    of them) is denied. Removing any other file under the root is allowed: that is how a K13
    stray-file error is fixed. Both lexical and symlink-resolved forms count."""
    for form in _forms(_absolute(raw, base, backslash=backslash)):
        for segments in _below(form, root):
            if not segments:
                return True                            # the root itself
            if len(segments) == 1 and segments[0] in REVIEW_KIND_FOLDERS:
                return True                            # a kind folder
            last = segments[-1]
            if _names_a_record(last):
                return True                            # a record file, or a glob that could name one
            if len(segments) == 1 and any(char in last for char in GLOB_CHARS):
                return True
    return False


def _verb_list(written: list[str], removed: list[str]) -> str:
    """The `<what>` of a shell deny: "writing A, B", "removing C" or "writing A and removing C"."""
    return " and ".join(f"{verb} {', '.join(paths)}" for verb, paths in
                        (("writing", written), ("removing", removed)) if paths)


# --- Bash ---------------------------------------------------------------------------------------


HEREDOC_RE = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
WRAPPERS = {"sudo", "command", "builtin", "env", "nohup", "time", "exec"}


def _strip_heredocs(command: str) -> str:
    """Drop here-document bodies, so their text is neither parsed as commands nor breaks quoting."""
    lines, out, pending = command.split("\n"), [], []
    for line in lines:
        if pending:
            if line.strip() == pending[0]:
                pending.pop(0)
            continue
        out.append(line)
        pending = [m.group(2) for m in HEREDOC_RE.finditer(line)]
    return "\n".join(out)


def _tokens(command: str, *, backslash_escapes: bool = True) -> list[str]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
    lexer.whitespace = " \t\r"
    if not backslash_escapes:
        lexer.escape = ""  # PowerShell escapes with a backtick; a backslash is a path separator
    lexer.whitespace_split = True
    return list(lexer)


def _is_operator(token: str) -> bool:
    return bool(token) and all(c in "();<>|&\n" for c in token)


def _operands(words: list[str]) -> tuple[list[str], list[str]]:
    """(options, operands) of one command's arguments; `--` ends the options."""
    options, operands, ended = [], [], False
    for word in words:
        if not ended and word == "--":
            ended = True
        elif not ended and word.startswith("-") and word != "-":
            options.append(word)
        else:
            operands.append(word)
    return options, operands


def _simple_command(words: list[str]) -> tuple[str, list[str], list[str], list[str]]:
    """(command name, words from the command on, options, operands), after leading VAR=value words and
    wrappers; the name is "" for an empty command."""
    while words and ("=" in words[0] and not words[0].startswith("=") and not words[0].startswith("-")
                     or os.path.basename(words[0]).lower().removesuffix(".exe") in WRAPPERS):
        words = words[1:]
    if not words:
        return "", [], [], []
    options, operands = _operands(words[1:])
    return os.path.basename(words[0]).lower().removesuffix(".exe"), words, options, operands


def _copy_operands(words: list[str], options: list[str], operands: list[str]) -> tuple[list[str], list[str]]:
    """(sources, destinations) of cp or mv: `-t DIR`/`--target-directory=DIR`, else the last operand."""
    operands = list(operands)
    directory = [o.split("=", 1)[1] for o in options if o.startswith("--target-directory=")]
    for i, word in enumerate(words[1:-1], 1):
        if word == "-t" and words[i + 1] in operands:
            directory.append(words[i + 1])
            operands.remove(words[i + 1])
    if directory:
        return operands, directory
    return (operands[:-1], operands[-1:]) if len(operands) > 1 else ([], [])


def _command_targets(words: list[str]) -> list[str]:
    """Paths one simple command writes: cp/mv destinations, tee files, sed -i files."""
    name, words, options, operands = _simple_command(words)
    if name in ("cp", "mv"):
        return _copy_operands(words, options, operands)[1]
    if name == "tee":
        return operands
    if name == "sed" and any(o == "-i" or o.startswith("--in-place") or (not o.startswith("--") and "i" in o)
                             for o in options):
        scripted = any(o in ("-e", "-f") or o.startswith(("--expression", "--file")) for o in options)
        return operands if scripted else operands[1:]
    return []


def _command_removals(words: list[str]) -> list[str]:
    """Paths one simple command removes: rm and rmdir operands, and the sources of mv."""
    name, words, options, operands = _simple_command(words)
    if name in ("rm", "rmdir"):
        return operands
    if name == "mv":
        return _copy_operands(words, options, operands)[0]
    return []


def _kblam_subcommand(words: list[str]) -> list[str]:
    """[the kblam subcommand] one simple command runs, for the adjudicator gate (SPEC §8 item 2): its
    program, after VAR=value words and wrappers, is kblam, kblam.exe or a path ending in either (with `/`
    or `\\`), and the subcommand is the first word after it that is not an option (`--root <dir>` skipped).
    The same parsing serves Bash and PowerShell, whose tokens keep a backslash path whole."""
    _name, words, _options, _operands = _simple_command(words)
    if not words or re.split(r"[\\/]", words[0])[-1].lower().removesuffix(".exe") != "kblam":
        return []
    rest = words[1:]
    while rest:
        word, rest = rest[0], rest[1:]
        if word == "--root":
            rest = rest[1:]
        elif not word.startswith("-"):  # --root=<dir>, --help and the like are options
            return [word]
    return []


PS_WRITERS = {  # cmdlet or alias -> (parameters naming the written path, position it takes unnamed)
    "set-content": (("path", "literalpath"), 1), "add-content": (("path", "literalpath"), 1),
    "ac": (("path", "literalpath"), 1), "out-file": (("filepath", "path", "literalpath"), 1),
    "new-item": (("path",), 1), "ni": (("path",), 1),
    "copy-item": (("destination",), 2), "copy": (("destination",), 2), "cp": (("destination",), 2),
    "cpi": (("destination",), 2), "move-item": (("destination",), 2), "move": (("destination",), 2),
    "mv": (("destination",), 2), "mi": (("destination",), 2),
}
PS_SWITCHES = ("force", "recurse", "append", "noclobber", "nonewline", "passthru", "whatif", "confirm",
               "asbytestream", "container")
PS_PARAMETERS = ("path", "literalpath", "filepath", "destination", "name", "itemtype", "value", "encoding")


PS_REMOVERS = {"remove-item", "rm", "del", "ri", "erase", "rd", "rmdir"}  # Remove-Item and its aliases
PS_MOVERS = {"move-item", "move", "mv", "mi"}


def _ps_arguments(rest: list[str]) -> tuple[dict[str, str], list[str]]:
    """(named parameters, positional arguments) of one PowerShell command's arguments. Parameter names
    match case-insensitively by unique prefix; `-Param:value` is accepted; switches take no value."""
    named: dict[str, str] = {}
    positional: list[str] = []
    while rest:
        word, rest = rest[0], rest[1:]
        if not (word.startswith("-") and len(word) > 1):
            positional.append(word)
            continue
        given, _, value = word[1:].partition(":")
        given = given.lower()
        if not value and any(s.startswith(given) for s in PS_SWITCHES):
            continue
        name = next((p for p in PS_PARAMETERS if p.startswith(given)), given)  # unique prefixes are allowed
        if not value and rest:
            value, rest = rest[0], rest[1:]
        named[name] = value
    return named, positional


def _ps_list(values: list[str]) -> list[str]:
    """The items of PowerShell array arguments (`a, b` or `a,b`)."""
    return [item.strip() for value in values for item in value.split(",") if item.strip()]


def _ps_command_removals(words: list[str]) -> list[str]:
    """Paths one PowerShell command removes: the paths of Remove-Item (every positional argument, since
    -Path takes an array) and the source of Move-Item (and their aliases)."""
    if not words:
        return []
    command = words[0].lower()
    if command not in PS_REMOVERS and command not in PS_MOVERS:
        return []
    named, positional = _ps_arguments(words[1:])
    given = [named[p] for p in ("path", "literalpath") if p in named]
    if command in PS_REMOVERS:
        return _ps_list(given + positional)
    return _ps_list(given or positional[:1])


def _ps_command_targets(words: list[str]) -> list[str]:
    """Paths one PowerShell command writes: the path of Set-Content, Add-Content, Out-File and New-Item
    (joined with -Name), and the destination of Copy-Item and Move-Item (and their aliases)."""
    if not words or words[0].lower() not in PS_WRITERS:
        return []
    wanted, position = PS_WRITERS[words[0].lower()]
    named, positional = _ps_arguments(words[1:])
    path = next((named[w] for w in wanted if w in named), None)
    if path is None and len(positional) >= position:
        path = positional[position - 1]
    if "name" in named and wanted == ("path",):
        path = os.path.join(path or ".", named["name"])
    return [path] if path else []


def bash_write_targets(command: str) -> list[str]:
    """Paths that a Bash `command` visibly writes: redirection targets plus _command_targets of each
    simple command. Best effort (SPEC §8 item 2); the Stop hook catches what this misses."""
    return _write_targets(_tokens(_strip_heredocs(command)), _command_targets)


def powershell_write_targets(command: str) -> list[str]:
    """The same for a PowerShell `command`: redirection targets plus _ps_command_targets."""
    return _write_targets(_tokens(command, backslash_escapes=False), _ps_command_targets)


def bash_removal_targets(command: str) -> list[str]:
    """Paths that a Bash `command` visibly removes (_command_removals of each simple command)."""
    return _write_targets(_tokens(_strip_heredocs(command)), _command_removals, redirections=False)


def powershell_removal_targets(command: str) -> list[str]:
    """The same for a PowerShell `command` (_ps_command_removals)."""
    return _write_targets(_tokens(command, backslash_escapes=False), _ps_command_removals, redirections=False)


def bash_kblam_subcommands(command: str) -> list[str]:
    """The kblam subcommands a Bash `command` runs, one per simple command that runs kblam."""
    return _write_targets(_tokens(_strip_heredocs(command)), _kblam_subcommand, redirections=False)


def powershell_kblam_subcommands(command: str) -> list[str]:
    """The same for a PowerShell `command`."""
    return _write_targets(_tokens(command, backslash_escapes=False), _kblam_subcommand, redirections=False)


def _write_targets(tokens: list[str], command_targets, *, redirections: bool = True) -> list[str]:
    """command_targets of each simple command in `tokens` (paths it writes or removes, or the kblam
    subcommand it runs), plus redirection targets if `redirections`."""
    targets: list[str] = []
    words: list[str] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if _is_operator(token) and ">" in token:
            if words and (words[-1].isdigit() or words[-1] == "*"):
                words.pop()  # the stream of 2> or *>, split off by the lexer
            following = tokens[i + 1] if i + 1 < len(tokens) else None
            if following is not None and not _is_operator(following):
                if redirections and not (token.endswith("&") and (following.isdigit() or following == "-")):
                    targets.append(following)
                i += 1
        elif _is_operator(token) and "<" in token:
            if words and words[-1].isdigit():
                words.pop()
            i += 1  # the input file or here-document delimiter
        elif _is_operator(token):
            targets += command_targets(words)
            words = []
        else:
            words.append(token)
        i += 1
    return targets + command_targets(words)


# --- events -------------------------------------------------------------------------------------


def decide_pre_tool(cfg: Config, data: dict) -> Decision:
    """The PreToolUse policy for one Claude-shaped tool call, shared with OpenCode (M6.12 lane C)."""
    tool, tool_input = data.get("tool_name"), data.get("tool_input")
    if tool not in FILE_TOOLS and tool not in SHELL_TOOLS:
        return ALLOW
    if not isinstance(tool_input, dict):
        return _note(f"no tool_input object for {tool}")
    base, findings, review = _base_dir(data), cfg.findings_path, cfg.review_path
    use = (f"{cfg.findings_dir}/ is written only by kblam put: stage the finding with kblam new <topic> "
           f"\"<title>\" or kblam edit <id>, edit the staged copy under .kblam/staging/, then kblam put it.")

    def forms(path: str) -> set[str]:
        return _forms(_absolute(path, base, backslash=tool == "PowerShell"))

    def in_findings(path: str) -> bool:
        return any(_within(form, findings) for form in forms(path))

    def state(path: str) -> bool:
        """Protected state outside findings and record staging, as written or resolved (SPEC §8)."""
        return any(_within(form, cfg.state_dir) and not _within(form, cfg.staging_dir)
                   and not _within(form, cfg.review_staging_dir) for form in forms(path))

    def config(path: str) -> bool:
        """The repository's kblam.toml (SPEC §8): it sets the rules and where the API key goes."""
        return any(_within(form, cfg.repo_root / CONFIG_NAME) for form in forms(path))

    def resolutions(path: str) -> bool:
        """The repository's kblam.resolutions.jsonl (SPEC §8): the adjudicator's resolutions (§6.4)."""
        return any(_within(form, cfg.resolutions_path) for form in forms(path))

    approvals_dir = kblam_git_dir(cfg)

    def approvals(path: str) -> bool:
        """<git common dir>/kblam/ (SPEC §7 recheck, §8): the check: commands approved here, by an agent
        or a person."""
        return approvals_dir is not None and any(_within(form, approvals_dir) for form in forms(path))

    def removes_findings(path: str) -> bool:
        """A finding file (F-NNNN-<slug>.md directly in a topic folder), or the KB root or a topic folder
        that holds one on disk (SPEC §8 item 2): removing a finding is the adjudicator's decision. Any
        other file under the KB root, such as a stray file K8 reports, may be removed."""
        for form in forms(path):
            for rel in _below(form, findings):
                if len(rel) == 2 and FINDING_NAME_RE.match(rel[1]):
                    return True
                if len(rel) < 2 and _holds_findings(form, 1 - len(rel)):
                    return True
        return False

    def in_review(path: str) -> bool:
        return any(_within(form, review) for form in forms(path))

    if tool in FILE_TOOLS:
        path = tool_input.get(FILE_TOOLS[tool])
        if not isinstance(path, str):
            return _note(f"{tool} has no {FILE_TOOLS[tool]} string")
        if in_findings(path):
            return _deny(f"kblam: {tool} of {path} denied. {use}")
        if in_review(path):
            return _deny(f"kblam: {tool} of {path} under {cfg.review_dir}/ denied. {REVIEW_USE}")
        if state(path):
            return _deny(f"kblam: {tool} of {path} under .kblam/ denied. {STATE_USE}")
        if config(path):
            return _deny(f"kblam: {tool} of {path} denied. {CONFIG_USE}")
        if resolutions(path):
            return _deny(f"kblam: {tool} of {path} denied. {RESOLUTIONS_USE}")
        if approvals(path):
            return _deny(f"kblam: {tool} of {path} denied. {APPROVALS_USE}")
        return ALLOW
    command = tool_input.get("command")
    if not isinstance(command, str):
        return _note(f"{tool} has no command string")
    agent = data.get("agent_type")
    gated = (cfg.adjudicators is not None and isinstance(agent, str) and agent != ""
             and agent not in cfg.adjudicators)  # no agent_type: the main session, or a person (§8 item 2)
    try:
        if tool == "Bash":
            targets, removals = bash_write_targets(command), bash_removal_targets(command)
            runs = bash_kblam_subcommands(command) if gated else []
        else:
            targets, removals = powershell_write_targets(command), powershell_removal_targets(command)
            runs = powershell_kblam_subcommands(command) if gated else []
    except ValueError:
        return ALLOW  # unbalanced quoting: the shell will refuse it too; the Stop hook covers the rest
    reasons = []
    hits = [t for t in targets if in_findings(t)]
    if hits:
        reasons.append(f"kblam: this command writes under {cfg.findings_dir}/ ({', '.join(hits)}), so it is "
                       f"denied. {use}")
    lost = [t for t in removals if removes_findings(t)]
    if lost:
        reasons.append(f"kblam: this command removes findings ({', '.join(lost)}), so it is denied. "
                       f"{REMOVAL_USE}")
    # SPEC §8: a write under the review root is denied outright; a removal only for the root, a kind
    # folder, a record file or a glob that could name one of those.
    written = [t for t in targets if in_review(t)]
    removed = [t for t in removals if _review_removal(t, base, review, backslash=tool == "PowerShell")]
    if written or removed:
        reasons.append(f"kblam: {_verb_list(written, removed)} under {cfg.review_dir}/ denied. {REVIEW_USE}")
    for protected, where, why in ((state, " under .kblam/", STATE_USE), (config, "", CONFIG_USE),
                                  (resolutions, "", RESOLUTIONS_USE),
                                  (approvals, " (kblam recheck's approvals)", APPROVALS_USE)):
        written, removed = [t for t in targets if protected(t)], [t for t in removals if protected(t)]
        if written or removed:
            what = " and ".join(f"{verb} {', '.join(paths)}" for verb, paths in
                                (("writing", written), ("removing", removed)) if paths)
            reasons.append(f"kblam: {what}{where} denied. {why}")
    adjudicated = [c for c in dict.fromkeys(runs) if c in ADJUDICATOR_COMMANDS]
    if adjudicated:
        reasons.append(_gate_reason(cfg, agent, adjudicated))
    return _deny(" ".join(reasons)) if reasons else ALLOW


def _gate_reason(cfg: Config, agent: str, commands: list[str]) -> str:
    """Why the adjudicator gate (SPEC §8 item 2) denies `commands` to agent type `agent`."""
    names = " and ".join(f"kblam {c}" for c in commands)
    listed = (f"which lists {', '.join(cfg.adjudicators)}" if cfg.adjudicators
              else "which is empty, so only the main session adjudicates")
    return (f"kblam: this command runs {names}, the adjudicator's command{'' if len(commands) == 1 else 's'}, "
            f"and agent type \"{agent}\" is not in [kb] adjudicators in {CONFIG_NAME} ({listed}), so it is "
            f"denied. Send the item or finding IDs to the coordinator or librarian, who decides them, and carry "
            f"on.")


def decide_stop(cfg: Config, event: str, data: dict) -> Decision:
    """The Stop/SubagentStop policy, shared with OpenCode's idle hook (M6.12 lane C)."""
    from kblam.gitdir import tracked_state, tracked_state_problem
    from kblam.review import check_findings, open_items
    from kblam.rules import errors, validate
    from kblam.treehash import read_recorded, tree_digest_v2
    from kblam.view import load_view

    # SPEC §8.3: while git tracks files under .kblam/, a pull may have written another machine's tree.hash and
    # review items there, so none of it is trusted: the tree is checked as a new clone's, and the stop blocked.
    tracked = tracked_state(cfg)
    if not tracked:
        from kblam.upgrade import old_state, old_state_problem

        stale = old_state(cfg)
        if stale:  # SPEC §7 upgrade: read now, every open item would close and every finding be re-checked
            return _note(f"{old_state_problem(stale)}. The Stop hook checks nothing until then")
    recorded = None if tracked else read_recorded(cfg)
    if recorded is None and not cfg.findings_path.exists() and not cfg.review_path.exists() and not tracked:
        return ALLOW  # no knowledge base yet
    digest = tree_digest_v2(load_view(cfg))
    if recorded == (2, cfg.review_dir, digest):
        return ALLOW
    if recorded is not None:
        check_findings(cfg, None, command=f"hook {event}")
    # else a new clone, or .kblam/ was deleted or is tracked (SPEC §8 item 3): checking every finding with the
    # decider could not finish within the hook's timeout, so only the deterministic rules run, which the committing
    # machines' pre-commit hooks already ran. Nothing is recorded; kblam validate --record accepts the tree.
    view = load_view(cfg)
    # Warnings alone never block, so only the errors reach the block (SPEC §5, §5.2.4).
    lines = [issue.format(view) for issue in errors(validate(view, trust_state=not tracked))]
    if not tracked:
        lines += [item.describe() for item in open_items(cfg, view)]
    marker = cfg.state_dir / STOP_BLOCK_NAME
    if not lines and not tracked:
        return ALLOW
    last = marker.read_text(encoding="ascii").strip() if marker.is_file() else None
    # The digest covers both roots, so the hook cannot tell which one changed: when the review root folder
    # exists, the texts name both (SPEC §8 item 3).
    review = cfg.review_path.is_dir()
    if data.get("stop_hook_active") is True and last == tree_digest_v2(view):
        if not review:
            what = ("git still tracks files under .kblam/" if tracked
                    else f"{cfg.findings_dir}/ still fails kblam validate ({len(lines)} failure(s))")
            return _note(f"{what} and {cfg.findings_dir}/ is unchanged since the last block, so the stop "
                         f"is not blocked again")
        roots = f"neither {cfg.findings_dir}/ nor {cfg.review_dir}/ changed since the last block"
        if tracked:
            return _note(f"git still tracks files under .kblam/, and {roots}, so the stop is not blocked "
                         f"again. If you cannot do what the block said, tell the user")
        return _note(f"the knowledge base still fails kblam validate ({len(lines)} failure(s)), and {roots}, "
                     f"so the stop is not blocked again. If you cannot fix the failures through kblam, leave "
                     f"{cfg.findings_dir}/ and {cfg.review_dir}/ as they are and tell the user")
    from kblam.store import atomic_write

    atomic_write(marker, (tree_digest_v2(view) + "\n").encode("ascii"))
    shown = lines[:MAX_BLOCK_LINES]
    if len(lines) > len(shown):
        shown.append(f"... and {len(lines) - len(shown)} more; run kblam validate for all of them")
    if review:
        changed = f"{cfg.findings_dir}/ or {cfg.review_dir}/ was changed outside kblam"
        fix = (f"Fix each failure through kblam. A finding: kblam edit <id>, change the staged copy, kblam put "
               f"it. A record: do what its failure line says (the kblam command it names, a restore from git, "
               f"or leaving it and telling the user); or change a free field with kblam challenge edit or "
               f"kblam task edit and kblam put it. Never write under {cfg.findings_dir}/ or {cfg.review_dir}/ "
               f"directly. Once the tree is clean, kblam validate --record accepts the change.")
    else:
        changed = f"{cfg.findings_dir}/ was changed outside kblam put"
        fix = (f"Fix each failure through kblam (kblam edit <id>, change the staged copy, kblam put it); never "
               f"write under {cfg.findings_dir}/ directly. Once the tree is clean, kblam validate --record accepts "
               f"the change.")
    if tracked:
        return _block(f"kblam: {tracked_state_problem(tracked)}. Until then the knowledge base is checked as on a new "
                      f"clone" + (", and it fails kblam validate:\n" + "\n".join(shown) + "\n" + fix if shown else "."))
    return _block(f"kblam: {changed}, and the knowledge base fails kblam validate:\n" + "\n".join(shown) + "\n"
                  + fix)


def _stop(cfg: Config, event: str, data: dict) -> int:
    """One Stop/SubagentStop call as Claude Code reads it (the decision itself is decide_stop)."""
    return _format(event, decide_stop(cfg, event, data))


def run(event: str, root: Path | None = None) -> int:
    """Answer one hook call. Always exits 0: a deny or block is carried by the JSON on stdout."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    try:
        data = json.loads(sys.stdin.read())
    except (ValueError, OSError) as exc:
        return _format(event, _note(f"hook input is not JSON ({exc})"))
    if not isinstance(data, dict):
        return _format(event, _note("hook input is not a JSON object"))
    if event != "PreToolUse" and event not in STOP_EVENTS:
        return _format(event, _note(f"unknown event; kblam handles PreToolUse, {', '.join(STOP_EVENTS)}"))
    try:
        cfg = _config(root, data)
    except NoConfig:
        return 0  # no knowledge base here (hooks configured in a parent directory or a copied settings file)
    except ConfigError as exc:
        return _format(event, _note(str(exc)))
    try:
        if event == "PreToolUse":
            return _format(event, decide_pre_tool(cfg, data))
        if event == "SubagentStop" and data.get("agent_type") == "":
            return 0  # an internal agent (prompt suggestions, /btw), not a subagent (SPEC §8 item 3)
        return _stop(cfg, event, data)
    except ConfigError as exc:  # e.g. a [decider] value kblam.toml may not hold (SPEC §9), found by the check
        return _format(event, _note(str(exc)))
    except Exception as exc:  # a hook must never break the agent's work (SPEC §8)
        return _format(event, _note(f"unexpected {type(exc).__name__}: {exc}"))
