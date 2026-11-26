<!-- kblam:opencode-reading:begin -->
## kblam findings: reading guidance

- A finding's `label` says how it is known: `observed` (a capture or a live read of the hardware), `decoded` (read out of code, firmware or a data format), `inferred` (derived by reasoning or a script), `reported` (someone else's claim). Use the label when deciding how much weight a claim carries.
- A confirmed source challenge makes every finding excerpt that quotes the challenged text a K14 error until the finding is edited or a checked use is approved. Run `kblam challenge uses <id>`; each affected excerpt and the command that fixes it are printed.
- Check a record's `status` before relying on it: a stale, retired or rejected record is not current, and a pending claim task is neither confirmed nor refuted.
- Do not reword a finding to get past a check. Fix the fact, or report it to the coordinator.
- The full reading rule for Claude Code is `.claude/rules/kblam-findings.md`; the `kblam-write` skill covers writing.
<!-- kblam:opencode-reading:end -->
