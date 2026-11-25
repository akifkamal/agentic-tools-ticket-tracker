# Plan: turns on the dashboard and delivery-maturity trends

Spec: `docs/prd/delivery-trends.md` (criteria T1-T4, M1-M9). Earlier plans: `docs/archive/`.

Tests: server `unittest`. DB tests need a throwaway Postgres:
`docker run -d --rm --name tt-test-db -p 55432:5432 -e POSTGRES_PASSWORD=test postgres:16`, then
`cd server && TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/postgres .venv/Scripts/python -m unittest discover -s tests -t .`
Stop it at the end with `docker stop tt-test-db`.

Only server code changes: `queries.py`, `main.py`, templates, tests, docs. No schema change (`sessions.turns`,
`started_at`, `last_seen_at`, `parent_id` already exist), no client or JSON API change.

## Task 1: shared session aggregate + turns on dashboard and ticket page (T1-T4) (done)

- `queries.py`: a `SESSION_SUMS` SQL fragment / CTE that, for a set of usage rows, joins the distinct
  `(client_id, session_id)` pairs to `sessions` with `parent_id IS NULL` and yields `sessions`, `turns` and
  `session_seconds` (`EXTRACT(EPOCH FROM SUM(last_seen_at - started_at))`). Used by:
  - `by_ticket()`: add `turns` per row (keep the existing `sessions` count as is: it already shows distinct
    sessions incl. subagents; only the new turns column applies the top-level rule);
  - `totals()`: add `turns`;
  - `ticket_lifetime()`: add `turns`, `sessions` (top-level), `session_seconds`;
  - `ticket_breakdown()["totals"]`: add `turns`.
- `main.py`: a `duration` template filter (`3900` → `1h 05m`, `< 60 s` → `<1m`, None → `—`).
- `dashboard.html`: Turns column after Sessions, group row `colspan` 5 → 6, Turns tile after Model calls.
- `ticket.html`: turns / sessions / session time in `#summary`; Turns tile in the usage tiles.
- `docs/prd/dashboard-ux.md` C3: add Turns to the column list.
- Tests: `test_queries.py` (turns sum, subagent session ignored, session time), `test_ui.py` `DashboardPageTest`
  (column header and value), duration filter unit test.

## Task 2: trends query (M3, M8) (done)

- `queries.py`: `ticket_trends(conn, f: Filters) -> list[dict]`:
  1. `per_ticket` CTE over `usage` joined to `tickets` (`validation_status <> 'none'`), grouped by ticket:
     `finished_at = MAX(recorded_at)`, tokens, plus the session aggregate from Task 1;
  2. keep tickets with `finished_at < now() - FINISHED_DAYS` and `finished_at` in `f`'s range, `f.project_id`;
  3. group by `date_trunc('week', finished_at AT TIME ZONE 'UTC')::date`: `COUNT(*)`, and `percentile_cont(0.5)`
     / `(0.75)` of turns, tokens, sessions, session hours. Ordered by week.
- `trend_summary(conn, f)`: the same filtered ticket set, medians over the whole range plus the count (one query,
  sharing the CTE text).
- Tests (`test_queries.py`): week bucketing across a Monday boundary, a ticket used 2 days ago excluded, UNTRACKED and
  ticket-less usage excluded, project filter, subagent tokens counted but not its turns, median/p75 for a 3-ticket
  week.

## Task 3: trends page (M1, M2, M4-M7, M9) (done)

- `main.py`: `GET /trends` (`viewer`), filters via a `trend_filters` dependency calling `Filters.parse(..., days=84)`
  (422 on bad input, like `filters`). Builds the chart data in Python: a continuous list of weeks from the range
  start's Monday to the range end, with `null` for weeks without a row (gaps), and the `aria-label` summaries.
- `templates/trends.html`: heading, filter form (from/to/project, `aria-label`s), summary tiles, four `.panel`
  chart boxes, the weekly table with `<caption>`, empty state; script block like `dashboard.html` (token colours,
  `themechange` redraw, `spanGaps: false`, p75 with `borderDash`).
- `base.html`: topbar `trends` link; `trends.html` fills the `crumbs` block.
- Tests (`test_ui.py`): `/trends` renders with caption and chart `aria-label`s, empty state has no `<script src=…chart`,
  422 on a bad date, topbar link present, the existing caption/inline-style checks cover the new template.

## Task 4: docs (done)

- `CLAUDE.md` architecture bullet (one line under "Dashboard templates") for `/trends` and the session-aggregate rule.
- PRD status → shipped.

## Risks

- `percentile_cont` over a few tickets is noisy; the table shows the ticket count per week so a reader can judge.
- Sessions that switch tickets are double-counted (documented limitation in the PRD).
- `last_seen_at` only moves when a hook fires, so a session's time ends at its last activity; long idle tails are
  not counted (intended).
- The by-ticket query gets a second aggregate; keep it a CTE over the filtered usage so the range scan isn't repeated
  per row.
