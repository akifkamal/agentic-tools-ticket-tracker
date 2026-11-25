// Calls the shared Python core (scripts/ticket_tracker.py) so OpenCode, Claude Code and Codex
// all write to the same SQLite database with the same rules.
import { spawnSync } from "node:child_process"
import { createHash } from "node:crypto"
import { mkdirSync, rmSync, statSync, writeFileSync } from "node:fs"
import { homedir } from "node:os"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"

const SCRIPT = join(dirname(fileURLToPath(import.meta.url)), "..", "scripts", "ticket_tracker.py")
let python

export function findPython() {
  if (python !== undefined) return python
  python = null
  for (const candidate of [process.env.TICKET_TRACKER_PYTHON, "python3", "python", "py"]) {
    if (!candidate) continue
    const probe = spawnSync(candidate, ["-c", "import sys, sqlite3; sys.exit(0 if sys.version_info >= (3, 8) else 1)"], {
      windowsHide: true,
    })
    if (probe.status === 0) {
      python = candidate
      break
    }
  }
  return python
}

export function bridge(kind, payload) {
  const py = findPython()
  if (!py) return { error: "Python 3.8+ not found" }
  const run = spawnSync(py, [SCRIPT, "opencode-event", kind], {
    input: JSON.stringify(payload),
    encoding: "utf-8",
    timeout: 15_000,
    windowsHide: true, // OpenCode's service has no console: without this, Windows opens one per call
  })
  try {
    return JSON.parse(run.stdout || "{}")
  } catch {
    return { error: run.stderr || "invalid tracker output" }
  }
}

// TUI <-> server signals, as files whose mtime is a heartbeat. The writer touches a file while
// the state holds and removes it when the state ends. A file that hasn't been touched within
// maxAgeMs belongs to a TUI that crashed or was killed, and is treated as absent. Reading one is
// a stat, so the server can poll it without spawning Python.
export const SIGNAL_REFRESH_MS = 5_000
export const SIGNAL_STALE_MS = 15_000
const SIGNAL_DIR = join(process.env.TICKET_TRACKER_HOME || join(homedir(), ".ticket-tracker"), "opencode")

export const signals = {
  dialog: (sessionID) => `dialog-${sessionID}`,
  tui: (directory) => `tui-${createHash("sha1").update(directory ?? "").digest("hex").slice(0, 12)}`,
  touch(name) {
    try {
      mkdirSync(SIGNAL_DIR, { recursive: true })
      writeFileSync(join(SIGNAL_DIR, name), "")
    } catch {}
  },
  clear(name) {
    try {
      rmSync(join(SIGNAL_DIR, name), { force: true })
    } catch {}
  },
  fresh(name, maxAgeMs) {
    try {
      return Date.now() - statSync(join(SIGNAL_DIR, name)).mtimeMs < maxAgeMs
    } catch {
      return false
    }
  },
}
