// OpenCode TUI part: asks for the ticket in a dialog, shows budget toasts, and adds /ticket and /budget.
import { bridge, findPython, signals, SIGNAL_REFRESH_MS } from "./bridge.js"

export default {
  id: "ticket-tracker-tui",
  setup(ctx) {
    const directory = ctx.location?.directory
    const asked = new Set()

    // Tells the server a TUI is attached for this directory, so a new session's first prompt is
    // held for the ticket dialog. Headless runs have no such signal and are never held.
    const attached = signals.tui(directory)
    signals.touch(attached)
    setInterval(() => signals.touch(attached), SIGNAL_REFRESH_MS).unref?.()
    // Probe for Python now, not while the first session's dialog is pending.
    setTimeout(findPython, 0)

    const toast = (message, sessionID, variant = "info") =>
      message && ctx.ui.toast.show({ title: "Ticket tracker", message, variant, sessionID, duration: 8000 })

    async function askForTicket(sessionID) {
      if (asked.has(sessionID)) return
      asked.add(sessionID)
      // The server holds the session's first prompt while this flag is fresh. It is raised before
      // any Python call so the server sees it early, and refreshed so a crashed TUI's flag expires.
      const flag = signals.dialog(sessionID)
      signals.touch(flag)
      const heartbeat = setInterval(() => signals.touch(flag), SIGNAL_REFRESH_MS)
      try {
        const state = bridge("session", { sessionID, directory })
        if (state.ticket || state.child) return
        const answer = await ctx.ui.dialog.prompt({
          title: "Ticket for this session",
          description: "Token usage and cost are recorded against this ticket. Leave empty to answer in chat.",
          placeholder: "PROJ-123, or 'none'",
          value: state.previous ?? "",
        })
        if (!answer?.trim()) return
        const result = bridge("set-ticket", { sessionID, ticket: answer.trim(), directory })
        toast(result.message, sessionID, result.action === "consume" ? "success" : "warning")
      } finally {
        // Cleared after set-ticket, so the server sees the ticket before it sees the dialog close.
        clearInterval(heartbeat)
        signals.clear(flag)
      }
    }

    ctx.data.on("session.created", (event) => {
      // A subagent's session works for its parent's ticket, so only top-level sessions are asked.
      if (!event.data.parentID) void askForTicket(event.data.sessionID)
    })

    ctx.data.on("session.execution.succeeded", (event) => {
      const result = bridge("turn", { sessionID: event.data.sessionID, directory })
      const over = result.message?.includes("OVER BUDGET") || result.message?.includes("crossed")
      toast(result.message, event.data.sessionID, over ? "warning" : "info")
    })

    const currentSession = () => {
      const route = ctx.ui.router.current()
      return route.type === "session" ? route.sessionID : undefined
    }

    ctx.keymap.layer(() => ({
      commands: [
        {
          id: "ticket-tracker.ticket",
          title: "Ticket: set or show",
          description: "Set the ticket for this session, or show its budget status",
          palette: true,
          slash: { name: "ticket", arguments: true },
          run: async (input) => {
            const sessionID = currentSession()
            if (!sessionID) return toast("Open a session first.")
            const arg = (input ?? "").trim()
            if (!arg) {
              asked.delete(sessionID)
              const state = bridge("status", { sessionID, directory })
              toast(state.message, sessionID)
              if (!bridge("session", { sessionID, directory }).ticket) await askForTicket(sessionID)
              return
            }
            const result = bridge("set-ticket", { sessionID, ticket: arg, directory })
            toast(result.message, sessionID, "success")
          },
        },
        {
          id: "ticket-tracker.budget",
          title: "Ticket: set budget",
          description: "Set the current ticket's budget, e.g. /budget 50 or /budget 2M tokens",
          palette: true,
          slash: { name: "budget", arguments: true },
          run: (input) => {
            const sessionID = currentSession()
            if (!sessionID) return toast("Open a session first.")
            const result = bridge("prompt", { sessionID, text: `budget ${input ?? ""}`.trim(), directory })
            toast(result.message, sessionID)
          },
        },
      ],
    }))
  },
}
