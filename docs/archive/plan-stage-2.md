# Plan: issue estimates, stage 2 (portal and API)

Spec: `docs/prd/issue-estimates.md`, "Stage 2" (definitions and criteria). Stage 1's plan is archived in
`docs/archive/plan-stage-1.md`. All changes are in `server/` plus docs; the client is untouched.

Tests follow the existing style: `unittest`, `httpx.MockTransport` for GitHub, DB tests gated on
`TEST_DATABASE_URL`. Run with `cd server && TEST_DATABASE_URL=... .venv/Scripts/python -m unittest discover -s tests -t .`.

## Task 1: schema and settings (done)

- `app/schema.sql` (idempotent):
  - `app_settings` (`key text PRIMARY KEY`, `value text`, `updated_at`), for the global `budget_model`,
    `usd_per_mtok`, `hourly_rate`.
  - `projects`: `budget_model text`, `usd_per_mtok double precision`, `hourly_rate double precision` (NULL =
    inherit).
  - `ticket_effort` (`ticket_id PRIMARY KEY REFERENCES tickets`, `review_hours`, `by_hand_hours`, `entered_at`).
  - `ticket_prs` (`ticket_id`, `pr_number`, `merged_at`, `opened_at`, `first_approved_at`, `review_rounds`,
    `review_comments`, `additions`, `deletions`, `fetched_at`; PK `(ticket_id, pr_number)`), plus
    `tickets.prs_fetched_at`.
- `app/config.py`: `default_usd_per_mtok` (env `DEFAULT_USD_PER_MTOK`, default 3.0).
- Tests: schema twice is a no-op with the new objects; env parsing.

## Task 2: estimate engine (pure functions) (done)

- `app/estimates.py`, no DB access: `expected_hours(probs)`, `most_probable(probs)`, `decider_tokens(probs, buckets)`
  (weighted geometric midpoints; open ends at half the first bound and twice the last; 80 % contiguous range),
  `history_tokens(values)` (median, p25, p75, n), `pick_rate(...)` and `pick_hourly(...)` returning value + source
  label, `estimate(score, history, rate, hourly) -> Estimate` with all PRD fields, sources and the late flag.
- Tests: bucket maths on hand-computed cases, precedence of every rate source, history threshold (4 vs 5), hourly
  unset → costs None, net saving formula.

## Task 3: queries (done)

- `queries.py`: `latest_scores(conn, project_id)` (latest successful score per open ticket, plus last error for
  tickets without one), `finished_tickets(conn, project_id=None)` (PRD definition, with baseline answers, actual
  tokens and cost), `history_by_tier(conn, project_id)` (project and global token lists per most-probable agent
  tier), `observed_rate(conn, project_id=None, model=None)`, `models_seen(conn, project_id=None)`,
  `app_settings` get/set, project budgeting get/set, `ticket_effort` get/set, `ticket_prs` get.
- Tests (DB): finished definition (closed + 7 quiet days + baseline + 10K; reopened excluded; late-only excluded),
  observed rate ignores NULL costs and needs 1M tokens, history grouping, latest score skips error rows.

## Task 4: budgeting screens (done)

- `GET/POST /settings` (global) and a "Budgeting" form on `/projects/{id}/settings`; both behind `editor` for POST.
  Model `<input list>` with a `<datalist>` of `models_seen`; a small inline script prefills the rate from a
  `{model: rate}` map rendered into the page when a listed model is picked (no rate overwrite if the user already
  typed one). Blank project fields store NULL. Validation: rates > 0, sane upper bounds, model ≤ 200 chars.
- Dashboard header link to `/settings`.
- Tests: GET renders models and observed rates; POST requires login + same origin; blank project field inherits;
  invalid numbers rejected with 400; values used by the estimate engine (via Task 5 test).

## Task 5: Estimates view (done)

- `GET /projects/{id}/estimates?sort=saving|cost|tier`: open issues (scored and unscored) with the PRD columns,
  token and rate source labels, late marker, why-unscored text, and a header with the rate in use, per-repo accuracy
  and "N of M finished tickets have recorded review time". Link from the dashboard settings line and project
  settings page. Issue rows link to their ticket page.
- Tests (DB): unworked issue listed; late marker; sort orders; hourly unset message; history vs decider source
  switch at 5 finished tickets; accuracy numbers on a small fixture.

## Task 6: ticket page panels and hand-entered hours (done)

- Ticket page: "estimate" panel (current estimate as in Task 5), "estimate vs actual" for finished tickets
  (baseline vs actual tokens/cost, predicted vs measured review: hand entry if present, else PR signals), PR list.
- `POST /tickets/{id}/effort` (editor): review hours, by-hand hours (blank clears), stores `entered_at`.
- Tests: panels render for unworked/finished tickets; effort POST protected, validated, shown as authoritative.

## Task 7: estimates API (done)

- `GET /api/v1/estimates?repo=owner/name[&ticket=#N]` (viewer auth), JSON from the same engine: per issue
  ticket, title, url, late, tiers, hours, tokens + range + source, rate + source, costs, saving; 404 unknown
  repo/ticket.
- Tests: shape, single-ticket filter, auth, unknown repo.

## Task 8: PR signals collector (done)

- `GitHub.linked_prs(repo, number, http, token)`: issue timeline (`/issues/{n}/timeline`, cross-referenced events
  whose source is a merged PR in the same repo), then per PR `/pulls/{n}` (additions, deletions, created_at,
  merged_at) and `/pulls/{n}/reviews` (rounds = CHANGES_REQUESTED + APPROVED/COMMENTED reviews grouped by
  submission, first APPROVED time, comment count via review comments). 403/404 on pulls → `pulls_unreadable`.
- In the validator loop (it already has the GitHub client and project tokens, and doesn't depend on the decider):
  each pass, up to N finished tickets with `prs_fetched_at` NULL or older than 7 days get their PRs refreshed.
  `pulls_unreadable` is written to the project's `token_missing`/`scan_status` and shown on settings.
- Tests (MockTransport): timeline parsing, merged-only, other-repo PRs ignored, review counting, permission error
  reported and non-fatal, rate limit stops the pass.

## Task 9: docs (done)

- README (estimates view, settings screens, rate precedence, `DEFAULT_USD_PER_MTOK`, Pull requests read), `CLAUDE.md`
  bullet, `gotchas.md` (late scores never in accuracy/history; blended rate assumption; hour midpoints).

## Order

1 → 2 → 3 → 4 → 5 → 6 → 7 → 8 → 9. Tasks 2 and 8 are independent of 3-7 once Task 1 is in.

## Risks

- Bucket midpoints and blended rates are assumptions; labelling every figure with its source is the mitigation.
- History needs ≥ 5 finished tickets per tier, so most estimates start as decider guesses with wide ranges.
- GitHub's timeline API is the only reliable link from issue to closing PR without GraphQL; squash merges that only
  mention the issue in the commit message (no PR reference) won't be found.
- The validator loop runs every 60 s; PR collection must stay capped so it doesn't eat the API rate limit.

## Review fixes (done)

GitHub rate-limit check shared (timeline 403/404 = per-ticket failure, Retry-After = rate limit); ordered most-probable ties; one-query effort count (review or by hand); finished-ticket aggregation limited to closed tickets, lean global history, lazy observed rates; `pulls` flag only for an unchanged own token, cleared on success; git fixtures built once per test class; `views.rates_for` and `_macros.html`; prefill limits documented; nits (vocabulary hand/prs, dead params, strict `parse_hours`, partly-unpriced cost, UTC sessions, cross-referenced note, global form numbers, leave-one-out test).
