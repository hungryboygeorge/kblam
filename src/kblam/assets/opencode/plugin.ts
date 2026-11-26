import { Plugin } from "@opencode/plugin"
import { spawn, type ChildProcess } from "node:child_process"
import { statSync } from "node:fs"
import { dirname, join } from "node:path"

/**
 * kblam's OpenCode transport (M6.12 lane C).
 *
 * All policy lives in Python: this file writes one JSON request to `kblam opencode-hook`, reads one
 * JSON answer, and applies it. A failure of any kind fails open with a console warning, because the
 * git pre-commit hook and the next idle are the backstop (SPEC §8).
 *
 * Outside a kblam project (no kblam.toml in the session directory or a parent) the plugin is inert,
 * so a copy in OpenCode's global plugin directory is safe.
 */

const PERMISSION_TIMEOUT_MS = 30_000
const TOOL_TIMEOUT_MS = 30_000
const IDLE_TIMEOUT_MS = 300_000
const INTERNAL_AGENTS = new Set(["title", "summary", "compaction", "explore"])

type Answer = Record<string, unknown>
type SessionInfo = { directory: string; parentID?: string; agent?: string }

const kblamProjects = new Set<string>()

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

/**
 * Whether `directory` is inside a kblam knowledge base: a kblam.toml file here or in a parent, the
 * same upward search `config.load_config` makes. A missing or unreadable path is "not here" and the
 * walk continues. True answers are cached by directory; false is not, so `kblam init` later in the
 * same session starts applying without a restart.
 */
function isKblamProject(directory: string): boolean {
  if (kblamProjects.has(directory)) return true
  let current = directory
  while (true) {
    try {
      if (statSync(join(current, "kblam.toml")).isFile()) {
        kblamProjects.add(directory)
        return true
      }
    } catch {
      // missing or unreadable here: try the parent, as the config search does
    }
    const parent = dirname(current)
    if (parent === current) return false
    current = parent
  }
}

function kblamBinary(): string {
  if (process.env.KBLAM_BIN) return process.env.KBLAM_BIN
  return process.platform === "win32" ? "kblam.exe" : "kblam"
}

/** Spawn `kblam opencode-hook`, pass one JSON request on stdin, parse one JSON answer from stdout. */
function askKblam(request: Record<string, unknown>, timeoutMs: number): Promise<Answer> {
  return new Promise((resolve, reject) => {
    let child: ChildProcess | undefined
    try {
      child = spawn(kblamBinary(), ["opencode-hook"], {
        stdio: ["pipe", "pipe", "pipe"],
        windowsHide: true,
      })
    } catch (error) {
      reject(error)
      return
    }

    let stdout = ""
    let stderr = ""
    let settled = false
    const finish = (error: Error | undefined, answer?: Answer) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      if (error) reject(error)
      else resolve(answer ?? {})
    }
    const timer = setTimeout(() => {
      child?.kill()
      finish(new Error(`kblam opencode-hook did not answer within ${timeoutMs} ms`))
    }, timeoutMs)

    child.stdout?.setEncoding("utf8")
    child.stdout?.on("data", (chunk: string) => {
      stdout += chunk
    })
    child.stderr?.setEncoding("utf8")
    child.stderr?.on("data", (chunk: string) => {
      stderr += chunk
    })
    child.on("error", (error) => finish(error instanceof Error ? error : new Error(messageOf(error))))
    child.on("close", (code) => {
      if (code !== 0) {
        finish(new Error(`kblam opencode-hook exited ${code}: ${stderr.trim()}`))
        return
      }
      try {
        const parsed: unknown = JSON.parse(stdout.trim())
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          throw new Error("the output is not a JSON object")
        }
        finish(undefined, parsed as Answer)
      } catch (error) {
        finish(new Error(`kblam opencode-hook wrote no JSON object: ${messageOf(error)}`))
      }
    })
    // The process may exit before it reads stdin; `close` reports why, so an EPIPE here is not news.
    child.stdin?.on("error", () => {})
    child.stdin?.end(JSON.stringify(request))
  })
}

function failOpen(what: string, error: unknown): void {
  console.warn(
    `kblam: the ${what} check failed, so the action was allowed. The OpenCode server must run the kblam ` +
      `that ran kblam init; set KBLAM_BIN to its executable if it does not. ${messageOf(error)}`,
  )
}

export default Plugin.define({
  id: "kblam",
  async setup(ctx) {
    const sessions = new Map<string, SessionInfo>()

    async function sessionInfo(sessionID: string): Promise<SessionInfo> {
      const cached = sessions.get(sessionID)
      if (cached) return cached
      const session = (await ctx.session.get({ sessionID })) as unknown as {
        parentID?: string
        agent?: string
        location?: { directory?: string }
      }
      const resolved: SessionInfo = {
        directory: session.location?.directory ?? ctx.location.directory,
        parentID: session.parentID,
        agent: session.agent,
      }
      sessions.set(sessionID, resolved)
      return resolved
    }

    function request(
      event: string,
      sessionID: string,
      session: SessionInfo,
      fields: Record<string, unknown>,
    ): Record<string, unknown> {
      return {
        event,
        sessionID,
        agent: session.agent ?? "",
        parentID: session.parentID ?? null,
        cwd: session.directory,
        // Claude's adjudicator gate reads "": a primary session, never a child.
        agent_type: session.parentID ? session.agent || "subagent" : "",
        ...fields,
      }
    }

    await ctx.permission.hook("evaluate", async (event) => {
      if (event.action !== "edit" && event.action !== "shell") return
      let answer: Answer
      try {
        const session = await sessionInfo(event.sessionID)
        if (!isKblamProject(session.directory)) return
        answer = await askKblam(
          request("permission", event.sessionID, session, {
            action: event.action,
            resources: [...event.resources],
          }),
          PERMISSION_TIMEOUT_MS,
        )
      } catch (error) {
        failOpen(event.action, error)
        return
      }
      if (answer.effect === "deny") {
        event.effect = "deny"
        event.message = typeof answer.message === "string" ? answer.message : "kblam denied this action"
      } else if (typeof answer.note === "string") {
        console.warn(`kblam: ${answer.note}`)
      }
    })

    // The permission event has no workdir; this one does, so a relative command is resolved against
    // the directory it actually runs in. A throw denies the call.
    await ctx.tool.hook("execute.before", async (event) => {
      if (event.tool !== "shell") return
      const input = event.input as { command?: unknown; workdir?: unknown } | undefined
      if (typeof input?.command !== "string") return
      let answer: Answer
      try {
        const session = await sessionInfo(event.sessionID)
        if (!isKblamProject(session.directory)) return
        answer = await askKblam(
          request("tool", event.sessionID, session, {
            tool: "shell",
            input: {
              command: input.command,
              workdir: typeof input.workdir === "string" ? input.workdir : undefined,
            },
          }),
          TOOL_TIMEOUT_MS,
        )
      } catch (error) {
        failOpen("shell", error)
        return
      }
      if (answer.allow === false) {
        throw new Error(typeof answer.message === "string" ? answer.message : "kblam denied this command")
      }
      if (typeof answer.note === "string") console.warn(`kblam: ${answer.note}`)
    })

    // The idle hook is the Stop equivalent: a synthetic message keeps the session working. The flag
    // tells the next idle that it continues because of a block, so `.kblam/stop-block` can release a
    // session that cannot fix the tree instead of blocking forever.
    const stopActive = new Map<string, boolean>()

    async function checkIdle(event: {
      sessionID: string
      background: ReadonlyArray<unknown>
    }): Promise<void> {
      if (event.background.length > 0) return
      const session = await sessionInfo(event.sessionID)
      if (!isKblamProject(session.directory)) return
      if (session.agent && INTERNAL_AGENTS.has(session.agent)) return
      const active = stopActive.get(event.sessionID) === true
      stopActive.delete(event.sessionID)
      const answer = await askKblam(
        request("idle", event.sessionID, session, {
          stop_hook_active: active,
          background: event.background.length,
        }),
        IDLE_TIMEOUT_MS,
      )
      if (typeof answer.note === "string") console.warn(`kblam: ${answer.note}`)
      if (answer.block !== true) return
      stopActive.set(event.sessionID, true)
      await ctx.session.synthetic({
        sessionID: event.sessionID,
        text: typeof answer.reason === "string" ? answer.reason : "kblam validate failed",
        description: "kblam validate failed",
        metadata: { source: "kblam" },
        delivery: "steer",
      })
    }

    try {
      await ctx.session.hook("experimental.idle", async (event) => {
        try {
          await checkIdle(event)
        } catch (error) {
          failOpen("idle", error)
        }
      })
    } catch (error) {
      // The hook is experimental; older servers may not have it. The permission and tool hooks and
      // the git pre-commit hook remain.
      console.error(`kblam: the experimental.idle hook is unavailable: ${messageOf(error)}`)
    }
  },
})
