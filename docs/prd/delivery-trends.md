# PRD: Turns on the dashboard and delivery-maturity trends

Status: shipped (plan in `docs/plan.md`, 2026-11-24).

## Problem

Clients already sync each session's `turns`, `started_at` and `last_seen_at` (`sessions` table), but no server page
shows them. Admins can see what a ticket cost, not how much back-and-forth it took, and can't tell whether the team
is getting better at delivering tickets with AI agents over time.

## Decisions (user, 2026-11-24)

- Trends are **per ticket, bucketed by finish week**: each week shows the median (and p75) per-ticket effort of the
  tickets that finished in that week. Falling lines = tickets get done with less effort.
- A ticket is **finished** when it has had no usage for `FINISHED_DAYS` (7) days, whatever its issue state (local
  and non-GitHub projects have no state). Its finish date is its last usage `recorded_at`. `UNTRACKED` tickets
  (`validation_status = 'none'`) and usage without a ticket are excluded.
- **Session time** = `last_seen_at − started_at` (first hook to last activity), summed over the ticket's sessions.

## Definitions (shared by every page)

- A ticket's **sessions** are the distinct `(client_id, session_id)` pairs of its usage rows whose `sessions` row has
  `parent_id IS NULL` (subagent sessions are left out of sessions, turns and time, so nothing is counted twice;
  their tokens still count).
- **Turns** = `SUM(sessions.turns)` over those sessions; **session time** = `SUM(last_seen_at − started_at)` over
  them. A session that switched tickets mid-way counts in full for each ticket it has usage on (known limitation).
  A ticket whose usage has no synced `sessions` row counts as 0 sessions, 0 turns and 0 time.
  A session with `last_seen_at` before `started_at` (client clock skew) adds no time.
- **Tokens** = `TOKENS` over the ticket's usage, subagents included (as everywhere else).

## Requirements and acceptance criteria

### T. Turns on existing pages

- **T1 Dashboard column.** The tickets table gets a **Turns** column after Sessions (sessions in the date range, as
  defined above). The project group row's `colspan` grows by one so totals still line up. *Test:* page test with
  two sessions (3 + 4 turns) and one subagent session (turns ignored) shows `7`.
- **T2 Dashboard tile.** A "Turns" tile next to "Model calls" with the range total.
- **T3 Ticket page.** The lifetime summary (`#summary`) shows turns, sessions and session time (`1h 05m` format);
  the date-filtered usage tiles show turns for the range.
- **T4** `docs/prd/dashboard-ux.md` C3 lists the new column.

### M. Trends page (`GET /trends`)

- **M1 Reachable.** Topbar link `trends` (between `dashboard` and `settings`); breadcrumb `trends` with
  `aria-current="page"`.
- **M2 Filters.** `--from`, `--to` (the finish-date range, default the last 12 weeks), `--project` (`*` = all).
  Same parsing and 422 rules as the dashboard (`Filters.parse`, with `days=84`); the agent filter is not offered.
  A range over 5 × 366 days (`TREND_MAX_DAYS`) is a 422 (one chart point per week).
- **M3 Weekly buckets.** Weeks start Monday (UTC, `date_trunc('week', …)`). For each week with at least one finished
  ticket: ticket count, and median and p75 (`percentile_cont`) of per-ticket turns, tokens, sessions and session
  hours. Weeks with no finished tickets are shown as gaps (no row, `null` in the chart), not zeros.
- **M4 Summary tiles.** Finished tickets in the range, and the median turns, tokens, sessions and session time per
  ticket over the whole range.
- **M5 Charts.** Four line charts (turns, tokens, sessions, session hours per ticket): median solid, p75 dashed,
  colours from the theme tokens, redrawn on `themechange`, `role="img"` with an `aria-label` summary (first vs last
  week median). Chart.js from the same cdnjs URL as the dashboard.
- **M6 Table.** The same numbers in a table with a `<caption>` (A4/A7 of the UX PRD: nothing chart-only).
- **M7 Empty state.** No finished tickets in the range → `no finished tickets in this period` and no script.
- **M8 Accuracy.** *Tests (DB):* finish week, idle-7-days rule (a ticket used 2 days ago is absent), UNTRACKED and
  no-ticket usage excluded, project filter, subagent sessions excluded from sessions/turns/time but their tokens
  included, median/p75 values for a 3-ticket week.
- **M9 Accessibility.** Page passes the existing `test_ui.py` checks (captions, no inline `display:flex` /
  `color:var(` styles).

## Out of scope

- Month granularity, per-user or per-agent trends, JSON API for trends.
- Client changes (the client already sends everything needed).
- Splitting a session's turns/time between tickets when it switched tickets.
