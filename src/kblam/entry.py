"""The `kblam` console script.

`kblam hook <event>` runs on every Write, Edit and Bash call an agent makes, and `kblam opencode-hook`
runs on every OpenCode permission, tool and idle event, so both are dispatched without importing the
rest of the CLI (the decider client alone takes about 0.2 s to import). Every other command goes to
kblam.cli.
"""

from __future__ import annotations

import sys
from pathlib import Path


def _root_option(argv: list[str]) -> tuple[Path | None, list[str]]:
    """(--root, argv without it) for the global option kblam accepts before a subcommand."""
    if len(argv) >= 2 and argv[0] == "--root":
        return Path(argv[1]), argv[2:]
    if argv and argv[0].startswith("--root="):
        return Path(argv[0].split("=", 1)[1]), argv[1:]
    return None, argv


def _hook_call(argv: list[str]) -> tuple[str, Path | None] | None:
    """(event, --root) if argv is `[--root DIR] hook EVENT`, else None."""
    root, argv = _root_option(argv)
    if len(argv) == 2 and argv[0] == "hook" and not argv[1].startswith("-"):
        return argv[1], root
    return None


def _opencode_call(argv: list[str]) -> tuple[bool, Path | None]:
    """(whether argv is `[--root DIR] opencode-hook`, --root). The command takes no other argument."""
    root, argv = _root_option(argv)
    return argv == ["opencode-hook"], root


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    call = _hook_call(argv)
    if call is not None:
        from kblam.hook import run

        return run(*call)
    opencode_hook, root = _opencode_call(argv)
    if opencode_hook:
        from kblam.opencode import run as run_opencode

        return run_opencode(root)
    from kblam.cli import main as cli_main

    return cli_main(argv)


if __name__ == "__main__":
    sys.exit(main())
