# Ticket Tracker

Tracks token usage and cost per **ticket** across Claude Code, Codex and OpenCode sessions.

- At the start of a session you're asked which ticket you're working on. Work is held until you answer
  (`PROJ-123`, `4521`, `same` to reuse the last ticket, or `none`).
- Every model call is recorded in one SQLite database with the session, ticket, agent, **model**, input tokens
  (uncached, cache read, cache write) and output tokens, plus its cost.
- Budget updates appear every N turns and whenever a ticket crosses 50/75/90/100% of its budget.
- The model is kept within the budget (see [Budgets](#budgets)).

All three agents write to the same database (`~/.ticket-tracker/usage.db`), so a ticket's total includes
work from every tool.

## Requirements

Python 3.8+ (standard library only). OpenCode 2.x for the OpenCode plugin.

## Install

### Claude Code

```
/plugin marketplace add C:\Users\akifk\Documents\Projects\ticket-tracker
/plugin install ticket-tracker@ticket-tracker
```

To try it without installing: `claude --plugin-dir C:\Users\akifk\Documents\Projects\ticket-tracker`.

Optional live status line (in `~/.claude/settings.json`):

```json
"statusLine": { "type": "command", "command": "sh \"C:/Users/akifk/Documents/Projects/ticket-tracker/scripts/run.sh\" statusline" }
```

### Codex

The folder is also a Codex plugin (`.codex-plugin/plugin.json` → `hooks/codex-hooks.json`). Install it as a
local plugin, then approve its hooks with `/hooks` (Codex requires a review of plugin hooks before they run).
Token usage comes from the `PostModelRequest` hook. If a Codex build sends no `token_usage`, the tracker falls
back to reading `token_count` events from the session's rollout file.

To use the hooks without the plugin, copy the `hooks` object from `hooks/codex-hooks.json` into
`~/.codex/hooks.json` and replace `$PLUGIN_ROOT` / `%PLUGIN_ROOT%` with this folder's absolute path.

### OpenCode

Add the `opencode` folder to `plugins` in `~/.config/opencode/opencode.jsonc` (or a project's
`.opencode/opencode.jsonc`):

```jsonc
{ "plugins": ["C:/Users/akifk/Documents/Projects/ticket-tracker/opencode"] }
```

Then run `opencode service restart`, because the background service only loads new plugins after a restart.

- The **server** part records usage from `session.step.ended` (it uses OpenCode's own cost figure) and, while no
  ticket is set, tells the model to ask for one before starting work.
- The **TUI** part opens a dialog for the ticket when a session starts, shows budget updates as toasts, and adds
  `/ticket` and `/budget`. The session's first prompt waits until the dialog is answered or dismissed.
- Subagent (task) sessions use their parent session's ticket and are never asked for one.

## Commands

You can type these as plain messages in any agent. They're handled locally and never sent to the model
(in OpenCode the model only echoes the one-line result):

| Message | Effect |
|---|---|
| `PROJ-123` (when asked) | Links the session to the ticket |
| `ticket PROJ-456` | Switches the ticket. Later usage counts toward the new ticket |
| `ticket` / `ticket status` | Shows the budget status now |
| `budget 50` / `budget $12.5` | Sets the ticket's budget in USD |
| `budget 2M tokens` | Sets a token budget (you can have both kinds) |
| `continue anyway` | With `hard_budget`, allows work on an over-budget ticket until its budget changes |

Claude Code also has `/ticket-tracker:ticket`, `/ticket-tracker:budget` and `/ticket-tracker:usage-report`.

Command line:

```
python scripts/ticket_tracker.py report [--ticket PROJ-123]
python scripts/ticket_tracker.py set-budget PROJ-123 50
python scripts/ticket_tracker.py set-budget PROJ-123 2M tokens
python scripts/ticket_tracker.py set-ticket PROJ-123 --session <id>|latest
```

## Budgets

Once a ticket has used 50% of its budget, every request to the model includes a note on how much is left:

| Used | The model is told to |
|---|---|
| 50% | work economically: read only what it needs, avoid broad searches and long outputs, use few subagents |
| 75% | also describe any large piece of work and ask you to confirm before starting it |
| 100% | finish the step in progress, then stop and summarise what was done and what remains |

The note is also given mid-turn, when a threshold is crossed during a long run: in Claude Code and Codex
after a tool call, and in OpenCode on every model request.

With `hard_budget` on, an over-budget ticket also stops work. The agent is stopped mid-turn: Claude Code and
Codex end the turn after the next tool call, and OpenCode interrupts the session and its parent session.
New prompts are refused until you raise the budget or type `continue anyway`. That allows over-budget work
on the ticket until its budget next changes. In OpenCode, a refused prompt is answered with the one-line
"work is paused" message. Subagent sessions are refused too.

## Configuration

Settings go in `~/.ticket-tracker/config.json`, and environment variables override them:

| Key | Env var | Default |
|---|---|---|
| `ticket_pattern` | `TICKET_TRACKER_PATTERN` | `PROJ-123` style or a number |
| `require_ticket` | `TICKET_TRACKER_REQUIRE` | `true` |
| `default_budget_usd` | `TICKET_TRACKER_DEFAULT_BUDGET_USD` | none |
| `default_budget_tokens` | `TICKET_TRACKER_DEFAULT_BUDGET_TOKENS` | none |
| `report_every_turns` | `TICKET_TRACKER_REPORT_EVERY` | `3` (`0` = thresholds only) |
| `alert_thresholds` | `TICKET_TRACKER_THRESHOLDS` | `50,75,90,100` |
| `budget_guidance_pct` | `TICKET_TRACKER_GUIDANCE_PCT` | `50` |
| `budget_confirm_pct` | `TICKET_TRACKER_CONFIRM_PCT` | `75` |
| `hard_budget` | `TICKET_TRACKER_HARD_BUDGET` | `false` |

`TICKET_TRACKER_HOME` moves the data folder. `TICKET_TRACKER_DB` points to a different database file.

**Pricing.** `scripts/pricing.json` holds USD per 1M tokens. Models are matched by id prefix, and 1-hour cache
writes and fast mode are priced too. To change prices or add models, put a file with the same shape at
`~/.ticket-tracker/pricing.json`. Calls on models without a price are still counted in tokens, and reports flag
them. The OpenAI rates in the bundled file are estimates, so check them against OpenAI's pricing page.

## Database

| Table | Contents |
|---|---|
| `tickets` | budget (USD and/or tokens), last alert threshold |
| `sessions` | agent, current ticket, model, cwd, turns |
| `ticket_assignments` | history of ticket changes per session |
| `usage` | one row per model call: ticket, model, input/cache/output/reasoning tokens, cost |

## Tests

```
python -m unittest tests.test_tracker -v
```
