// OpenCode server part: records token usage per step and gates prompts until a ticket is set.
import { bridge, signals, SIGNAL_STALE_MS } from "./bridge.js"

const USAGE_EVENTS = ["session.created", "session.step.started", "session.step.ended", "session.usage.recorded"]
const CREATED_WAIT_MS = 1_000 // time for session.created (which carries parentID) to follow a new session's first prompt
const DIALOG_GRACE_MS = 5_000 // time for an attached TUI to open its dialog after session.created
const POLL_MS = 100 // signal polls are a stat, not a Python spawn

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

export default {
  id: "ticket-tracker",
  async setup(ctx) {
    const directory = ctx.location?.directory
    const stepModels = new Map() // assistantMessageID -> "provider/model"
    const sessionModels = new Map() // sessionID -> last model used
    const needsTicket = new Set() // sessions whose next model call should ask for a ticket
    const created = new Set() // recent sessions whose session.created has been recorded

    const modelName = (model) => (model ? `${model.providerID}/${model.id}` : undefined)

    function onEvent(event) {
      const data = event.data ?? {}
      switch (event.type) {
        case "session.created":
          // parentID links a subagent's session to its parent, whose ticket it inherits.
          bridge("session", { sessionID: data.sessionID, parentID: data.parentID, directory })
          created.add(data.sessionID)
          if (created.size > 500) created.delete(created.values().next().value)
          break
        case "session.step.started": {
          const model = modelName(data.model)
          stepModels.set(data.assistantMessageID, model)
          sessionModels.set(data.sessionID, model)
          break
        }
        case "session.step.ended":
          bridge("usage", {
            id: event.id,
            sessionID: data.sessionID,
            directory,
            model: stepModels.get(data.assistantMessageID) ?? sessionModels.get(data.sessionID),
            tokens: data.tokens,
            cost: data.cost,
          })
          stepModels.delete(data.assistantMessageID)
          break
        case "session.usage.recorded": // title, compaction and generate requests
          bridge("usage", {
            id: event.id,
            sessionID: data.sessionID,
            directory,
            model: sessionModels.get(data.sessionID),
            tokens: data.tokens,
            cost: data.cost,
          })
          break
      }
    }

    const controller = new AbortController()
    void (async () => {
      for await (const event of ctx.event.subscribe({ types: USAGE_EVENTS, signal: controller.signal })) {
        try {
          onEvent(event)
        } catch (error) {
          console.error("[ticket-tracker]", error)
        }
      }
    })().catch(() => {})

    async function waitUntil(done, ms) {
      const end = Date.now() + ms
      while (!done() && Date.now() < end) await sleep(POLL_MS)
    }

    // OpenCode creates the session when the first prompt is submitted, so this runs before the TUI
    // has seen session.created and opened its ticket dialog. Holds the prompt while the dialog is
    // open, so the model doesn't ask for the ticket a second time in chat. Returns whether a dialog
    // was shown. Without an attached TUI for this directory there is nothing to wait for.
    async function waitForDialog(sessionID) {
      if (!signals.fresh(signals.tui(directory), SIGNAL_STALE_MS)) return false
      const flag = signals.dialog(sessionID)
      const graceEnd = Date.now() + DIALOG_GRACE_MS
      let seenOpen = false
      for (;;) {
        // A flag the TUI stopped refreshing (it crashed) reads as closed.
        if (signals.fresh(flag, SIGNAL_STALE_MS)) seenOpen = true
        else if (seenOpen || Date.now() > graceEnd) return seenOpen
        await sleep(POLL_MS)
      }
    }

    // Prompts can't be blocked here, so ticket commands are rewritten into a one-line reply and,
    // while no ticket is set, the model is told to ask for one before doing anything else.
    const prompt = await ctx.session.hook("prompt", async (event) => {
      const sessionID = event.sessionID
      const handle = () => bridge("prompt", { sessionID, text: event.prompt.text, directory })
      let result = handle()
      // Only a new session's first prompt waits; ticket commands were already handled above.
      if (result.action === "ask" && result.new) {
        if (!created.has(sessionID)) {
          // If this is a subagent, its parentID arrives with session.created; it then passes.
          await waitUntil(() => created.has(sessionID), CREATED_WAIT_MS)
          if (created.has(sessionID)) result = handle()
        }
        if (result.action === "ask" && (await waitForDialog(sessionID)) && bridge("session", { sessionID, directory }).ticket)
          result = { action: "pass" } // answered in the dialog
      }
      if (result.action === "consume") {
        needsTicket.delete(sessionID)
        const resume = result.message?.includes("Session linked to ticket")
          ? "If I asked for something earlier in this session, continue with it now. Otherwise, "
          : ""
        event.prompt.text = `${resume}Reply with exactly this line and nothing else:\n${result.message}`
      } else if (result.action === "ask") {
        needsTicket.add(sessionID)
      }
    })

    const context = await ctx.session.hook("context", (event) => {
      if (!needsTicket.has(event.sessionID)) return
      // The pop-up dialog is asking for this session right now; don't inject a second prompt.
      if (signals.fresh(signals.dialog(event.sessionID), SIGNAL_STALE_MS)) return
      if (bridge("session", { sessionID: event.sessionID, directory }).ticket) {
        // A ticket was already chosen (e.g. via the TUI dialog): stop asking.
        needsTicket.delete(event.sessionID)
        return
      }
      event.system.push({
        type: "text",
        text:
          "Ticket tracking is required for this session and no ticket is set yet. Do not start the task. " +
          "Ask the user which ticket this session is for (for example PROJ-123), or to type 'none' to work " +
          "without one, then stop and wait for the answer.",
      })
    })

    return async () => {
      controller.abort()
      await prompt.dispose()
      await context.dispose()
    }
  },
}
