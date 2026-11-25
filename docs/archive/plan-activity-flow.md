# Plan: activity flow graph on the dashboard

Spec: `docs/prd/activity-flow.md` (D1-D3, P1-P6, A1-A5). Concept mock-up (sample data):
https://claude.ai/artifact/1BdJ1hdKc7s5AoRHonTfST, tab A.

Tests: `cd server && python -m unittest discover -s tests -t .`. DB tests need
`TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/postgres`.

Server only. No schema change, no new dependency, no client change. The page script stays inline (no static mount
exists), kept in its own template partial.

## Task 1: query and folding (D1, D2, D3) (done)

- `queries.py`: `ACTIVITY_BUCKETS = 240` and `activity(conn, f) -> list[dict]`:
  `WITH f AS (SELECT u.* FROM usage u WHERE {WHERE})`, joined to `clients` (user/host), `tickets`, `projects`;
  bucket = `LEAST(buckets - 1, floor(extract(epoch from recorded_at - start) / step))` with `step` passed in seconds;
  grouped by bucket, user_name, host, agent, model, ticket_id; returns `bucket, user_name, host, agent, model,
  ticket_id, ticket, repo, calls, tokens, cost` (`TOKENS`, `COALESCE(SUM(cost_usd), 0)`).
- New pure module `app/activity.py`: `graph(rows, start, end) -> dict` with `start`, `end`, `buckets`, `people`,
  `agents`, `models`, `tickets` (node lists, by tokens desc then label) and `events` (index arrays). No server-side
  folding: tickets and models are uncapped, people are folded to top N in the page. Labels per the PRD's
  Definitions.
- Tests: `tests/test_activity.py` (pure: every ticket/model kept, totals preserved, ordering, ties,
  `(no ticket)`, `?` labels); `tests/test_queries.py` (DB: bucketing, end-of-range bucket, project/agent filters).
- Risk: an empty range or one-day range; `step` must be > 0 (range is always >= 1 day).

## Task 2: dashboard wiring and markup (P1, P2, A1, A2, A5) (done)

- `main.py` `dashboard()`: when `rows`, `flow = activity.graph(queries.activity(conn, f), f.start, f.end)` plus
  ticket URLs (`/tickets/<id>?` + `filter_query(f)`) and the `aria-label` summary; pass `flow` to the template.
- `templates/dashboard.html`: `<h2>activity flow</h2>` + panel after the tiles: canvas (`role="img"`, label),
  controls (`#flow-play`, `#flow-speed`, `#flow-scrub` with start/end dates, clock, `#flow-top` "top N people"),
  the pinned-ticket link slot, and `<details>` with a captioned table of tokens/cost per person, agent and model
  (server-rendered from `flow`).
- `base.html` CSS: panel classes (no inline layout/colour styles); tokens `--agent-claude`, `--agent-codex`,
  `--agent-opencode` in the dark `:root`, the light media block and `[data-theme="light"]`.
- Tests (`test_ui.py`): `DashboardPageTest` checks the panel, the canvas label, the controls' labels, the table
  caption, the absence of the panel with no usage; `test_chart_and_tiles` picks the cost chart's canvas by id
  (it currently takes the first `<canvas>`); `ThemeTest` checks the agent tokens reach 3:1 on `--panel` in both
  themes.

## Task 3: the animation (P2-P6, A3) (done)

- New partial `templates/_flow.js`, included inside a `<script>` in `dashboard.html`'s `scripts` block, data via
  `<script type="application/json" id="flow-data">{{ flow | tojson }}</script>` (as `_budget.html` does).
- Port concept A from the mock-up: layout (node heights and link slots from full-period totals), ghost and
  growing bands, pulses (<= 40/s), hover/pin/Escape, tooltip, top-N re-fold (localStorage in try/catch),
  play/pause/speed/scrubber/clock, opens at the end; reduced motion = no autoplay, no pulses; colours re-read on
  `themechange`; ResizeObserver + devicePixelRatio; narrow-screen labels.
- Tests: markup-level only (`test_ui.py`: the script reads `flow-data`, checks `prefers-reduced-motion`, listens
  for `themechange`, wraps `localStorage` in try). The animation itself is checked by hand in a browser (light and
  dark, 400 px wide, reduced motion).
- Canvas height from the longest column (>= 14 px per node, >= 380 px), scrolling inside a 900 px max.
- Risk: a busy, unfiltered period embeds a large `events` list and draws many nodes; the filters are the remedy
  (PRD D3). Check by hand with ~50 tickets. Canvas text uses `--mono`.

## Task 4: docs (done)

- `CLAUDE.md`: one bullet under Architecture for the activity flow (query, `activity.py` folding, panel).
- `docs/prd/dashboard-ux.md`: mention the new panel where the dashboard's sections are listed; mark this PRD shipped.
