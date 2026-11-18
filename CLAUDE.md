# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A plugin for three coding agents: Claude Code, Codex and OpenCode. It asks for a ticket at session start and records every model call's tokens, model and cost against that ticket in SQLite. It also shows budget updates. All three agents share one database (`~/.ticket-tracker/usage.db`, or `$TICKET_TRACKER_HOME`).

## Getting file context: use CodeGraph first

Before you use Grep, Glob or Read to understand or find code, query CodeGraph:

- **MCP tool** (preferred): `codegraph_explore`, with `projectPath` set to this repo's root. Name the symbols or files involved, for example `handle_prompt run_hook server.js prompt hook`, or ask a question in plain language. It returns the verbatim, line-numbered source of the relevant symbols plus the call paths between them. Treat that source as already read; don't open those files again.
- **Shell fallback**: `codegraph explore "<symbols or question>"`.

Fall back to Grep or Read only for things the index doesn't cover: JSON manifests (`hooks/*.json`, `scripts/pricing.json`, `.claude-plugin/`, `.codex-plugin/`), `commands/*.md`, the README, or code that changed after the last index.

CodeGraph only works when a `.codegraph/` index exists at the repo root. If it's missing, ask the user to run `codegraph init` here; don't create the index yourself. A new index is picked up live, with no restart.

## Commands

```
python -m unittest tests.test_tracker -v                                  # all tests
python -m unittest tests.test_tracker.TrackerTest.test_claude_flow        # one test
claude plugin validate .                                                  # validate the Claude Code plugin manifest
python scripts/ticket_tracker.py report [--ticket X]                      # inspect the DB
```

There is no build step or lint config. The Python is standard library only (3.8+). The OpenCode plugin is plain ESM JavaScript with no dependencies.

Live testing without touching the real DB: set `TICKET_TRACKER_HOME` to a temp folder, then run either of these:
- `claude -p "..." --plugin-dir <repo> --model haiku`
- `opencode run --standalone --model opencode/<free-model> "..."` from a project whose `.opencode/opencode.jsonc` lists `<repo>/opencode` under `plugins`.

`--standalone` is needed for OpenCode because the background service only picks up plugin changes after `opencode service restart`.

## Architecture

`scripts/ticket_tracker.py` holds all of the logic. Each agent integration is a thin adapter that feeds it JSON on stdin:

- **Claude Code**: `.claude-plugin/plugin.json` uses `hooks/hooks.json`, which runs `scripts/run.sh hook --agent claude`. Tokens come from parsing the session transcript JSONL, including `<transcript>/subagents/*.jsonl`. It runs on UserPromptSubmit, Stop, SubagentStop and SessionEnd.
- **Codex**: `.codex-plugin/plugin.json` uses `hooks/codex-hooks.json`, which runs `hook --agent codex`. Codex's hook protocol mirrors Claude's. Tokens come from the Codex-only `PostModelRequest.token_usage`. If a session never gets one, the fallback parses `token_count` events from the rollout file (`transcript_path`). Codex sets `$PLUGIN_ROOT`. `commandWindows` is the Windows override.
- **OpenCode**: `opencode/` is a v2 plugin package. `server.js` and `tui.js` call `bridge.js`, which spawns `ticket_tracker.py opencode-event <kind>`. `server.js` subscribes to `session.step.started` (to learn the model) and `session.step.ended` (to get tokens and cost), and uses the `prompt` and `context` session hooks. `tui.js` adds the ticket dialog, the toasts, and the `/ticket` and `/budget` commands.
- `scripts/run.sh` picks the first working interpreter out of `python3`, `python` and `py`. The probe uses `-c`, so the hook's stdin is left untouched for the real run.

Things that span files:

- **Prompt gating differs per agent.** Claude and Codex can block a prompt with `{"decision":"block","reason":...}`, and the reason is shown to the user. OpenCode cannot block, so `server.js` rewrites a ticket/budget command into "Reply with exactly this line". While no ticket is set, its `context` hook pushes a system instruction telling the model to ask for one. `handle_prompt()` returns `consume` / `ask` / `pass`, and each adapter translates that into its own mechanism.
- **OpenCode dialog hand-off.** OpenCode creates a session when its first prompt is submitted, so the server's `prompt` hook runs before the TUI opens its ticket dialog. For a new session (`new`: started under 30 s ago) that gets `ask`, the server holds the prompt while the dialog is open, then lets it through if a ticket was chosen. The TUI and server coordinate through signal files in `<data dir>/opencode/` (`signals` in `bridge.js`): `tui-<dir hash>` says a TUI is attached for the directory (headless runs are never held), and `dialog-<sessionID>` says the dialog is open. The context hook also stays quiet while that flag is set. The writer touches both files every 5 s, and a file older than 15 s counts as absent, so a crashed TUI can't leave a flag behind. The server checks them with a `stat`, without spawning Python.
- **Subagent sessions** (OpenCode `session.created` with a `parentID`) store `sessions.parent_id`, take the parent's ticket (`inherit_parent_ticket()`), always get `pass` from `handle_prompt()`, are flagged `is_subagent` in usage, and don't count turns. If the parent has no ticket yet, `assign_ticket()` passes the ticket down to its children later. The TUI never opens a dialog for them.
- **Plain-text commands** (`ticket X`, `ticket status`, `budget 50`, `budget 2M tokens`) are matched by `TICKET_CMD` and `BUDGET_CMD`. The patterns also accept `/ticket-tracker:ticket X`, because Claude's UserPromptSubmit receives the raw slash-command text. The `commands/*.md` files are only fallbacks in case the hook doesn't intercept them. The `ticket(?=[\s:]|$)` lookahead stops `/ticket-tracker:usage-report` from being read as a ticket.
- **Usage is idempotent by `usage_id`.** Claude writes one API message as several transcript lines, so the id is `message.id` plus `requestId`. OpenCode uses the bus event id. The Codex rollout fallback keys on the cumulative `total_tokens`. Transcripts are read incrementally through `transcript_offsets`, which only advances past complete lines.
- **Token normalization**: `output_tokens` always includes reasoning tokens. For Codex/OpenAI, `cached_input_tokens` is subtracted from `input_tokens`. For OpenCode, `reasoning` is added to `output`. `reasoning_tokens` is informational only.
- **Cost**: OpenCode's own `cost` is used directly (`cost_source='agent'`). Everything else is priced from `scripts/pricing.json` (USD per 1M tokens, longest-prefix match on the normalized model id), merged with `~/.ticket-tracker/pricing.json`. Claude's 1-hour cache writes cost 2x input, and `speed: "fast"` costs 2x. Unknown models get `cost_usd = NULL` and are flagged in reports.
- **Ticket attribution**: a usage row takes the session's ticket at the moment it is recorded. Rows recorded before any ticket was chosen are back-filled by `assign_ticket()`.
- **Budget updates**: `turn_update()` runs after each turn (Claude/Codex Stop, OpenCode `session.execution.succeeded` in the TUI). It increments `sessions.turns` and fires every `report_every_turns` turns, or when a threshold above `tickets.last_alert_pct` is crossed. Setting a new budget resets `last_alert_pct`.
- **Budget guidance and the hard stop.** `budget_guidance()` builds the note for the model (from `budget_guidance_pct`, firmer at `budget_confirm_pct` and 100%). `hard_stop_message()` returns the pause message when `hard_budget` is on, the ticket is at 100% or more, and there's no `budget-override:<ticket>` kv row. Typing `continue anyway` (`OVERRIDE_CMD`) sets that row, and `set_budget()` clears it. Claude and Codex add the note on every UserPromptSubmit. PostToolUse adds it mid-turn only when a higher level is crossed (`guidance_due()`, which tracks `budget-told:<session>` in kv), and returns `{"continue": false}` for the hard stop. `handle_prompt()` returns `consume` with the pause message, so Claude and Codex block the prompt and OpenCode rewrites it. OpenCode gets `guidance` from the `prompt`/`usage` results, and `server.js` pushes it in the `context` hook on every request. On `usage` with `stop`, `server.js` calls `ctx.session.interrupt` on the session and its root (`root_session()`), except on a session whose prompt was just rewritten, so that reply can finish.
- **Hook entry points must never break the agent.** `hook` and `opencode-event` catch every exception, log it to `<data dir>/errors.log`, and exit 0. The tests assert that `errors.log` doesn't exist.

Config comes from `~/.ticket-tracker/config.json`, and `TICKET_TRACKER_*` environment variables override it (see `DEFAULT_CONFIG` and `load_config()`).

## Unverified integration points

- The Codex adapter was written from the hooks documentation and never run against a real Codex. That includes the PostToolUse hook and its `continue: false` output. The `token_usage` field names and the `%PLUGIN_ROOT%` expansion in `commandWindows` are assumptions.
- `ctx.session.interrupt({ sessionID })` in `server.js` was found in the OpenCode 2.2.5 binary, not in docs, and hasn't been run live.
- The OpenCode TUI part (`tui.js`) was never exercised interactively. Its APIs come from the type definitions in `@opencode/plugin` 2.3.2, while the installed OpenCode is 2.2.5, which warns about the unknown event type `session.usage.recorded`.
