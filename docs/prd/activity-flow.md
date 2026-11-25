# PRD: Activity flow graph on the dashboard

Status: shipped (plan in `docs/archive/plan-activity-flow.md`, 2026-11-24). Concept A of the three shown to the user on 2026-11-24 (flow,
orbit, network).

## Problem

The dashboard says what each ticket cost, but not who spent it, with which coding agent and model. The ticket page
has a per-user and per-model breakdown for one ticket at a time; nothing shows the whole team at once, or how the
work unfolded over the period.

## Decisions (user, 2026-11-24)

- **Concept A, the layered flow graph**: four columns, people → agents → models → tickets. Each band's width is its
  token volume, drawn to one scale. Each model call is a pulse that runs the whole path in its agent's colour.
- **A panel on the dashboard** (`/`), between the tiles and "cost by ticket", using the page's existing `--from`,
  `--to`, `--project` and `--agent` filters. No new page.
- **People: top N + "other"**, with N set by the viewer (a "top N people" control on the panel). The people outside
  the top N merge into one "other" node, so the graph's totals always equal the tiles.
- **Tickets and models are not capped.** Every ticket and model in the filtered period gets its own node; the viewer
  narrows the graph with the existing `--from`, `--to`, `--project` and `--agent` filters. The canvas grows taller
  to fit.
- **Replay the range**: the filter range plays in about 60 s, with play/pause, speed and a scrubber. The panel opens
  at the end of the range, fully drawn.

## Definitions

- A **person** is a `(clients.user_name, clients.host)` pair, shown `user@host` (as on the ticket page's users
  breakdown); a missing part shows as `?`.
- A **ticket** node is a `ticket_id`, labelled `<repo> <ticket>`; usage without a ticket is one `(no ticket)` node.
  `UNTRACKED` is a ticket like any other (as in the tickets table).
- A **model** node is `usage.model`, `?` when NULL. An **agent** node is `usage.agent`.
- **Tokens** = `TOKENS`, **cost** = `cost_usd` (NULL adds nothing), subagent usage included, as everywhere else.

## Requirements and acceptance criteria

### D. Data

- **D1 Query.** `queries.activity(conn, f)` returns the filtered usage (same `WHERE` as `totals`) summed per time
  bucket, person, agent, model and ticket: `calls`, `tokens`, `cost`. The range `[start, end + 1 day)` is cut into
  `ACTIVITY_BUCKETS` (240) equal buckets; the bucket index is computed in SQL. *Test (DB):* two calls in the same
  bucket and combination sum into one row; a call at the very end of the range lands in the last bucket; the project
  and agent filters apply.
- **D2 Graph data (pure).** `activity.graph(rows, start, end)` returns compact JSON: node lists per column
  (`{id, label, tokens, cost, calls}`, by tokens desc, ties by label; tickets also carry `ticket_id`, NULL for
  `(no ticket)`, from which the dashboard adds `url` = the ticket page link), and `events` as
  `[bucket, person, agent, model, ticket, tokens, cost, calls]` index arrays. Nothing is folded on the server:
  every person, agent, model and ticket keeps its node (the people column is folded in the page, P2).
  *Test (pure):* 17 tickets → 17 ticket nodes in token order; totals over `events` equal the input totals;
  `(no ticket)` and `?` labels.
- **D3 Payload.** The panel's data is embedded in the page (`tojson`), no extra request. Events are at most
  `ACTIVITY_BUCKETS` × the distinct person/agent/model/ticket combinations of the period. Past
  `ACTIVITY_MAX_EVENTS` (20 000) events, `graph()` merges adjacent buckets by the smallest factor that divides
  `ACTIVITY_BUCKETS` (so buckets stay equal) and brings the count under the bound, and reports the effective
  `buckets` it used (the scrubber's `max` and the replay clock read it), so the replay still spans the whole range,
  only coarser. One bucket is as far as merging goes: a period with more combinations than the bound still sends
  them all; the filters are how a viewer narrows it. *Test (pure):* totals unchanged after merging, events within
  the bound, fewer buckets, small inputs untouched.

### P. Panel

- **P1 Placement.** `<h2>activity flow</h2>` and a panel between the tiles and "cost by ticket"; present only when
  the period has usage (inside `{% if rows %}`).
- **P2 Top N people.** A labelled number input "top N people" (`id="flow-top"`, min 1, max the number of people,
  default 10) re-folds the people column in the page immediately; the choice is remembered in `localStorage`
  (wrapped in try/catch). Folded people form one `other` node; totals don't change.
- **P3 Graph.** Four labelled columns; node heights and band widths to one scale over the whole period; a faint band
  shows each link's full-period volume and a solid band grows with the replay; people and tickets show running
  tokens (tickets also cost) beside their labels. The canvas height grows with the longest column (at least
  14 px per node plus 200 px so the bands keep some volume to scale, at least 380 px; on narrow screens the bands are
  no thicker in all than the canvas is wide), so uncapped tickets and models stay legible; the panel scrolls vertically inside
  a max height of 900 px when it would be taller. The canvas backing store stays inside browser limits (16384 px
  high, 16M pixels): a very tall graph lowers its pixel ratio rather than failing to draw. Colours come from theme tokens and are re-read on `themechange`.
- **P4 Replay.** Play/pause, speed (0.5×, 1×, 3×) and a range scrubber with the period's start and end dates under
  it, plus a clock showing the replay time (UTC). At rest the panel shows the end of the period, fully drawn; play
  from the end restarts at the start. Pulses run at most 40 per second of real time; extra events in a frame still
  count in the bands. The play button's text is the action (`play` / `pause`, no `aria-pressed`). The scrubber's
  thumb follows playback except while it is being dragged.
- **P5 Interaction.** Hover a node (its bar ±4 px, and its label: the people column from the canvas's left edge
  to the bar, tickets from the bar to the right edge, agents and models over the label beside the bar): its paths
  stay lit, the rest dim (their labels stay at full opacity in `--muted`, so text keeps 4.5:1 on `--panel`), and a tooltip shows its tokens, cost, calls,
  top agent and top model. Click pins it (click again or press Escape to release; Escape does nothing else to the
  page, and only acts while a pin is set). The tooltip's top agent and top model are kept up to the playhead
  with the running totals, not recomputed from every event on each pointer move. A pinned ticket shows an
  `open ticket` link (to `/tickets/<id>?<filters>`) under the graph. Touch: tap = pin.
- **P6 Narrow screens.** At < 600 px labels shorten (user without host, model without the `claude-` prefix) and the
  canvas is at least 380 px tall; the page doesn't scroll sideways.

### A. Accessibility

- **A1** The canvas has `role="img"` and an `aria-label` summarising the period (people, agents, models, tickets,
  the biggest path). The `(no ticket)` node isn't counted as a ticket: it reads "… 2 tickets and work without a
  ticket", or "work without a ticket" alone.
- **A2 Not chart-only.** A `<details>` under the graph holds a table (with `<caption>`) of tokens and cost per person,
  agent and model, from the same folded data: the server renders the default fold (top `min(10, people)` plus
  `other (n)`) and the page script re-renders the people rows (`#flow-people-rows`) when top N changes.
- **A3 Reduced motion.** With `prefers-reduced-motion: reduce` the replay doesn't autoplay and draws no pulses; the
  scrubber still works.
- **A4 Colours.** New tokens `--agent-claude`, `--agent-codex`, `--agent-opencode` (unknown agents use `--neutral`)
  in all three palette blocks; each reaches 3:1 on `--panel` in both themes (non-text contrast). *Test:* in
  `test_ui.py`, with the light blocks still identical.
- **A5** The page still passes the existing `test_ui.py` checks (no inline `display:flex` / `color:var(` styles,
  captions, the cost chart's `aria-label`).

## Out of scope

- A JSON API for the activity data, a separate `/activity` page, live polling.
- Orbit and network concepts (B, C).
- A top-N control for tickets or models (narrow with the filters instead), and a new `--model` filter.
- Per-session paths (the graph aggregates by bucket, not by session).
