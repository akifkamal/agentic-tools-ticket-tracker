# Plan: admin session corrections (reassign, mark wasted)

Spec: `docs/prd/session-corrections.md`. Previous plan archived as `docs/archive/plan-stage-6.md`.

## Approach

The client is the source of truth: every resend overwrites `usage.ticket_id` (`sync.ingest`). So corrections live
in their own table and are **re-applied to `usage` on every ingest**. Everything that reads `usage.ticket_id`
(dashboard, ticket page, trends, activity, history, finished tickets, estimates, budgets) then follows
corrections with no query changes. The client's value is kept in a new `usage.reported_ticket_id`, which is the
slice key. This is denormalized rather than a view, because a view would touch every query in `queries.py`.

Tests: `cd server && python -m unittest discover -s tests -t .` (DB tests need `TEST_DATABASE_URL`). No client
(`scripts/`) or OpenCode changes.

## Tasks

### 1. Schema (`server/app/schema.sql`)
- `ALTER TABLE usage ADD COLUMN IF NOT EXISTS reported_ticket_id integer REFERENCES tickets`, back-filled once
  `= ticket_id WHERE reported_ticket_id IS NULL AND ticket_id IS NOT NULL` (idempotent).
- `ALTER TABLE usage ADD COLUMN IF NOT EXISTS wasted boolean NOT NULL DEFAULT false`.
- `slice_corrections (client_id uuid, session_id text, from_ticket_id integer, to_ticket_id integer NULL,
  wasted boolean NOT NULL DEFAULT false, set_by text, set_at timestamptz, PRIMARY KEY (client_id, session_id,
  from_ticket_id))`. A row with `to_ticket_id IS NULL AND NOT wasted` is deleted rather than kept.
- `slice_correction_events (event_id bigserial, client_id, session_id, from_ticket_id, old_ticket_id,
  new_ticket_id, wasted, set_by, set_at)`.
- Index `usage_session ON usage (client_id, session_id)`: the PK `(client_id, usage_id)` doesn't cover lookups by
  session.
- Test: schema applies twice; the back-fill copies existing rows.

### 2. Apply corrections (`server/app/queries.py`)
- `ROOTS` SQL: a recursive CTE mapping `(client_id, session_id)` → root over `sessions.parent_id` (cycle-safe
  with a depth cap).
- `apply_corrections(conn, client_id, session_ids=None)`: one `UPDATE usage u SET ticket_id =
  COALESCE(c.to_ticket_id, u.reported_ticket_id), wasted = COALESCE(c.wasted, false)` over the usage rows of the
  given sessions' whole trees (root and descendants), LEFT JOINed to `slice_corrections` on
  (client, root, reported ticket). Only rows that would change are touched (`IS DISTINCT FROM`). With no
  sessions given, it applies to one slice key (used by the routes).
- `slices(conn, ticket_id)`: per slice key whose effective ticket is this one, user@host, agent, min
  `recorded_at`, `SUMS`, wasted, the reported ticket's name when moved, and `correctable` (the root session row
  exists with `COALESCE(repo_remote, '') <> ''`). `moved_away(conn, ticket_id)`: slices
  reported here and effective elsewhere.
- `correct_slice(conn, key, to_ticket_id | KEEP, wasted | KEEP, set_by)` in one transaction: checks the slice
  exists and its root session has a remote, locking that session row `FOR SHARE` so a concurrent sync can't move
  it mid-check (returns `"unknown"` / `"no-remote"` otherwise, so the routes pick the flash), upserts or deletes the correction row, writes the event, calls
  `apply_corrections` for the key.
- DB tests: subagent rows move with the parent; a nested subagent; undo; wasted on/off; correction for a
  session-switched slice only moves that slice.

### 3. Ingest (`server/app/sync.py`)
- The usage upsert writes `reported_ticket_id` = the resolved ticket. `ticket_id` is set the same way and then
  corrected. The `ON CONFLICT` sets `reported_ticket_id`, and keeps `ticket_id = EXCLUDED.ticket_id` (the
  correction pass fixes it).
- After the session and usage upserts, `queries.apply_corrections(conn, client_id, sids)` for every session id in
  the request (sessions plus usage rows' sessions), inside the same transaction. It is skipped when the client has
  no `slice_corrections` rows (a cheap `EXISTS` first, so normal syncs pay one indexed lookup).
- Tests (C5): resend after reassign; a subagent session row arriving after its usage; a new row of a wasted slice
  comes in wasted.

### 4. Training (`server/app/queries.py`)
- `FINISHED`'s usage subquery gains `useful_tokens` (`SUM(TOKENS) FILTER (WHERE NOT u.wasted)`).
  `training_rows()` selects `u.useful_tokens AS tokens` and adds `AND u.useful_tokens > 0`. Held-out errors follow,
  since they use the rows' labels.
- `shadow_rows()`: the tokens `actual` becomes `f.useful_tokens` (its `actual > 0` filter already drops fully
  wasted tickets). `trainer.baseline_predictor()` keeps predicting from history built on total tokens.
- Tests (M1, M3) in `test_trainer.py` next to `test_row_shape`, and in the shadow tests.

### 5. Sums and report (`queries.py`, `main.py`, templates)
- `SUMS` += `wasted_tokens`, `wasted_cost`. Check every `SUMS` consumer still renders (they select named
  columns or `*`).
- `dashboard.html`: Useful tokens column, Wasted tile, colspans. `ticket.html`: summary lines (U3).
- `/api/v1/summary`: `wasted_tokens` per row (R3).
- Page tests in `test_ui.py`: caption present, colspan lines up, the wasted tile only when > 0.

### 6. Ticket page actions (`main.py`, `ticket.html`, `_macros.html` if a new macro helps)
- `ticket_context` adds `slices` and `moved_away`.
- Routes `POST /tickets/{id}/slices/reassign` and `/slices/wasted` (`editor`, `form()`, `form_filters()`,
  `ticket_done()`). The target is resolved with the project's provider `normalize` and upserted like
  `_Resolver.ticket` (factor out a `queries.ensure_ticket(conn, project_id, name)`, shared with `sync.py`).
  Invalid key fields (a non-uuid `client_id`, a non-int `from_ticket_id`) → 400. Flashes in `FLASH`.
- Template: Sessions table with a caption, per-row forms (labelled inputs, `aria-label`s). Undo and the wasted
  toggle are plain forms, not `danger_form`: both can be reversed.
- Tests: editor required (403/401), same-origin, reassign → 303 with the flash and filters kept, page renders
  "moved from", 400 for a blank name with `aria-invalid`.

### 7. Docs
- `CLAUDE.md`: one "Session corrections" bullet (re-applied on ingest, `reported_ticket_id`, training uses useful
  tokens). Update the PRD's status. `server/README` if it lists routes.

## Risks
- **Ingest cost**: the recursive root lookup runs per sync. It is gated by the `EXISTS` on the client's
  corrections, and the sessions in one request are few.
- **Back-fill on a large `usage` table**: one `UPDATE` at startup, under the schema lock. It is idempotent and only
  touches NULL rows, so it runs once.
- **Session that changes project**: prevented for late-resolved remotes (C2b). An `origin` edited after a
  correction still leaves it unmatched (accepted, documented). No cleanup.
- **Estimate cache**: `views.FINGERPRINT` doesn't see usage moves. The sync estimates may lag by
  `SYNC_CACHE_SECONDS` (60 s), as they already do for usage. Accepted.
- **History vs classifiers**: classifiers learn and are judged on useful tokens, while history estimates are
  totals. So the shadow check compares the classifier on its own terms with a history baseline that includes
  waste, which makes the classifier slightly easier to promote. This follows from the decision to keep history on
  totals.
