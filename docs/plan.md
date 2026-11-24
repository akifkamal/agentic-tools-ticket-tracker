# Plan: issue estimates, stages 3-5 (classifier, budget suggestions, admin budgets)

Spec: `docs/prd/issue-estimates.md`, "Stage 3", "Stage 4", "Stage 5". Earlier plans: `docs/archive/`.
Stage 5 (admin budgets) is the user's addition of 2026-11-23: admin budgets are locked on clients, and the server
keeps the full budget history. Also decided then: the client matches budgets and estimates by repo (matching
only; local tickets stay keyed by name), and the classifier suggests its p90 (history and decider: p75).

Tests follow the existing style. Server: `unittest`, DB tests gated on `TEST_DATABASE_URL`
(`cd server && TEST_DATABASE_URL=... .venv/Scripts/python -m unittest discover -s tests -t .`). Client:
`python -m unittest tests.test_tracker -v`, with a fake sync server like the existing `SyncTest`.

Order: stage 3 first (it changes the estimate the sync response carries), then 5 before 4 on the client, since the
budget source/lock column is what `auto_budget_from_estimate` must respect.

## Task 1: suggested budget on every estimate (server, pure) (done)

- `app/estimates.py`: `bucket_quantile(probs, edges, q)` (logarithmic inside the bucket: `lo × (hi/lo)^f`, on the
  closed edges); `Estimate.tokens_suggested` + `suggested_pct`; history → p75 of the values; decider guess →
  `bucket_quantile(..., 0.75)` (the classifier's p90 comes in Task 4).
- `views.api_issue` and the templates gain the suggested budget ("suggested budget (p75)").
- Tests: hand-computed quantiles (the PRD example: 0.10/0.40/0.30/0.15/0.05 → 1M × 3^(5/6) ≈ 2.50M; mass in one
  bucket; open ends), history p75 unchanged.

## Task 2: classifier core (server, no DB) (done)

- `requirements.txt`: `scikit-learn>=1.5` (pulls numpy/scipy).
- `app/classifier.py`: `inputs(answers, features, questions)` → fixed-order vector + names (option probabilities,
  numeric features with missing indicators); `quartile_buckets(tokens)` → edges + medians;
  `train(rows, kind)` → `Trained(model, edges, medians, feature_names)` (StandardScaler + LogisticRegression);
  `predict(trained, answers, features)` → bucket probabilities → expected, range (80 %), suggested = p90 (on the
  quartile edges, via `estimates.bucket_quantile`);
  `holdout_split(rows)` (newest 20 %, ≥ 10, by finished_at); `log_error(expected, actual)`;
  `evaluate(candidate, current_predict, holdout)`; `dump()/load()` with pickle + `sklearn.__version__` check
  (mismatch → None).
- Review kind: labels are the review-hour buckets, expected = Σ p × hour midpoint.
- Tests: deterministic synthetic data (separable tiers → candidate beats decider guess and is promoted; noise →
  not promoted), quartile edges/medians, holdout size, version mismatch → None, inputs order stable.
- As built: `inputs(answers, features, questions, names)`; `train(rows, kind, questions)` (rows: `answers`,
  `features`, `tokens`, `review_hours`, `finished_at`; raises ValueError with < 2 label classes);
  `predict()` → `Prediction(probs, expected, low, high, suggested, suggested_pct)`; `evaluate(cand, cur, holdout,
  kind)` counts only rows where both predictors and the actual are positive. The 80 % span is shared with the
  decider guess via `estimates.cover_span()`.

## Task 3: model storage and training loop (server, DB) (done)

- `schema.sql`: `ticket_models` (`model_id serial`, `kind text` tokens|review, `project_id integer NULL`
  (NULL = pooled), `version integer`, `scorer_version text`, `trained_at`, `n_train`, `n_holdout`,
  `error_candidate`, `error_current`, `current_source text`, `promoted boolean`, `active boolean`,
  `sklearn_version text`, `blob bytea`, `meta jsonb` (edges, medians, feature names), `error text`;
  unique `(kind, coalesce(project_id, 0), version)`; one active per kind+scope enforced in code within a
  transaction).
- `queries.py`: `training_rows(conn, project_id | None, kind)` (finished tickets with baseline answers + features,
  tokens, finished_at, current scorer_version only; review kind: hand-entered review hours only),
  `active_model(conn, kind, project_id)`, `save_model(...)`, `models_for(conn, project_id)`, `last_trained_n`.
- `app/trainer.py`: `train_due(conn, settings, kind, scope, force=False)` (thresholds `TRAIN_MIN_TICKETS`,
  `TRAIN_EVERY`), `run_trainer(pool, settings)` loop every `TRAIN_CHECK_SECONDS` over all projects + pooled, every
  failure logged and stored as a model row with `error`; the loop survives any exception. Training runs in a
  thread (`asyncio.to_thread`).
- `config.py`: `TRAIN_MIN_TICKETS` (50), `TRAIN_EVERY` (20), `TRAIN_CHECK_SECONDS` (3600).
- `main.py` lifespan starts `run_trainer` when `TRAIN_CHECK_SECONDS > 0`.
- Tests (DB): threshold 49 vs 50, retrain at +20 not +19, promotion stored with both errors, non-promoted version
  stored but inactive, failure row, old scorer_version rows excluded, pooled across two projects.
- As built: `ticket_models` also has `n_rows` (tickets the training saw; the next one is due at `n_rows +
  TRAIN_EVERY`, counted from the newest row of the current `scorer_version`, failed ones included so a failure
  isn't retried every check), a kind CHECK and a partial unique index on the active model per kind+scope.
  `n_train`/`n_holdout` are the candidate's split; a promoted blob is refitted on all `n_rows`. Queries:
  `training_rows(conn, project_id, kind, scorer_version)` (rows also carry `ticket_id`, `project_id`; review:
  `review_hours > 0`), `active_model`, `last_model` (replaces `last_trained_n`), `models_for` (None = pooled only),
  `save_model(conn, *, kind, project_id, scorer_version, n_rows, sklearn_version, ...)` (advisory lock per
  kind+scope, version = max + 1), `projects_with_finished`, `latest_scorer_version`; `FINISHED`'s baseline lateral
  now also selects `features` and `scorer_version`. The current `scorer_version` is computed from the question
  set when `DECIDER_MODEL` is set, else the newest successful score's (`trainer.current_scorer_version`).
  `trainer.train_due(conn, settings, kind, project_id, force=False)` → `Outcome(status, message, version)`
  (`below threshold`, `not due`, `promoted`, `not promoted`, `error`); `train_pass(pool, settings)`;
  `run_trainer(pool, settings)`. Current predictor: the scope's own active model (current `scorer_version`,
  loadable), else tokens: `views.Engine(project).baseline(row).tokens` (pooled: each row through its own
  project's engine, i.e. what the dashboard shows for that ticket), review: `estimates.expected_hours` of the
  decider's review answer. An active model that this scikit-learn can't load makes its scope due once.
  Task 4 changed this: the current predictor is now `views.Engine.baseline` for every kind (see Task 4).

## Task 4: classifier in the engine and screens (server) (done)

- `views.Engine`: loads active repo and pooled models once; `run()` precedence repo model → pooled → history →
  decider; review model replaces expected review hours when active; sources `classifier vN (project|pooled)`;
  a classifier estimate's suggested budget is its p90 (`suggested_pct = 90`).
  The current-predictor function for promotion (`Engine.baseline`-style, leaving the ticket out) is reused by the
  trainer so the comparison matches what the views show.
- Settings pages: model list (version, trained at, n, errors, promoted/active, error) and a "Retrain now" form
  (`POST /projects/{id}/settings/retrain`, `POST /settings/retrain`, `editor`), flash with the outcome.
- Tests: estimate source switches to classifier when an active model exists; pooled used when no repo model;
  retrain POST protected and below-threshold message; API source string.
- As built: `views.current_scorer_version` (moved from `trainer`, still importable there), `views.load_active(conn,
  kind, project_id, version, scopes)` → `ActiveModel(trained, version, scope)` with `label`; a model applies only
  when its `scorer_version` is current and it loads (a repo model that doesn't load falls back to the pooled one).
  `Engine(conn, settings, project_id, scopes=("project", "pooled"))` loads both kinds once; `Engine.run(score)`
  now takes the score row (answers, late, features, scorer_version; `latest_scores`/`latest_score` and
  `finished_tickets` select `features` and `scorer_version`, `training_rows` `scorer_version`); a model applies
  only to a score with the current `scorer_version`. `estimates.estimate(..., model_tokens=ModelTokens(...),
  model_review=(hours, label))`; `Estimate.review_source` ("decider" or the classifier label) is shown next to
  review hours (Estimates table only when it isn't the decider; ticket page always) and in the API as
  `review_source` (single ticket: also `review.predicted_source`). `Engine.baseline` may use a model that saw the
  ticket in training (documented; accuracy is then in-sample for those tickets). Trainer: `current_predictor(conn,
  settings, kind, project_id)` is `Engine.baseline` of each row's project for both kinds; project scope uses the
  project's model, else the pooled model, else history/decider; pooled scope uses `scopes=("pooled",)` (never repo
  models). `current_source` labels are now `classifier vN (project|pooled)`. Retrain: `POST
  /projects/{id}/settings/retrain` and `POST /settings/retrain` (`editor`) run `train_due(force=True)` for both
  kinds in a thread, then re-render the settings page (200) with the outcome lines (Jinja-escaped; an `error`
  outcome shows as the error line) instead of redirecting, since the outcome text isn't a fixed `FLASH` message.
  Changed after review: retrain now goes through `trainer.train_scope` under the scope's training lock
  (`trainer.scope_lock`, session-level `pg_try_advisory_lock`, also taken by `train_pass`, which reports a held
  scope as `already running`), stores the outcome lines in `retrain_outcomes` (one row per scope, 0 = pooled) and
  redirects (303) to the settings page with `msg=retrained` (the page shows the stored lines, Jinja-escaped) or
  `msg=retrain-running` ("Training is already running ..."). `run_trainer` waits `START_DELAY_SECONDS` (60, at most
  the interval) before its first check and, cancelled, stops the pass after its current scope and awaits it.
  Model lists: `_models.html` (kind, version, trained, train/held out, both errors, compared with, status:
  active / replaced / not promoted / failed with the error), left out on re-rendered error pages. Predictions are
  per row (no batching); tests in `tests/test_engine_models.py`.

## Task 5: budget history and admin budgets (server) (done)

- `schema.sql`: `budget_events` (`event_id serial`, `ticket_id`, `client_id uuid NULL`, `client_event_id text NULL`,
  `source text` user|default|auto|admin|admin cleared, `budget_usd`, `budget_tokens`, `set_at`, `set_by text`,
  unique `(client_id, client_event_id)`); `ticket_admin_budgets` (`ticket_id PK`, `budget_usd`, `budget_tokens`,
  `set_at`, `set_by`).
- `models.py`: `BudgetIn` (`event_id`, `session_id`, `ticket`, `budget_usd`, `budget_tokens`, `source` in
  user|default|auto, `set_at`), `SyncRequest.budgets` (≤ 5000); `AdminBudgetOut` (`ticket`, `repo`,
  `budget_usd`, `budget_tokens`, `set_at`, `set_by`); `SyncResponse.admin_budgets` + `projects` (repos covered)
  + `remotes` (`[{remote, repo}]` for every session remote in the request, resolved by the provider `Registry` the
  same way `ingest` resolves projects).
- `sync.ingest`: map each budget event to its ticket through the session's project (session in this request or
  already stored; unknown session → 422 for that row, so the client's split logic isolates it), insert with
  `ON CONFLICT DO NOTHING`; `set_by` = client user@host. Response: active admin budgets of every project touched
  by the request.
- `queries.py`: `set_admin_budget(conn, ticket_id, usd, tokens, set_by)` / `clear_admin_budget` (both write the
  current row and a history event in one transaction), `ticket_budget(conn, ticket_id)` (in force: admin, else
  latest client event; plus the latest event per client, for "overridden by admin"), `budget_history`,
  `budgets_for_project` (for the Estimates column).
- `main.py`: `POST /tickets/{id}/budget` and `POST /tickets/{id}/budget/clear` (`editor`, `set_by` =
  `DASHBOARD_USER`), validation shared with `parse_budget`-style helpers (> 0, ≤ 1e6 USD, ≤ 1e10 tokens, at least
  one field). Ticket page "Budget" panel: in force + source, "set by admin" with who/when, overridden client
  budgets, history table, form, note about taking effect at the client's next sync. Estimates view: budget column
  with "admin" marker.
- Tests (DB): budget events dedup on resend; unknown session rejected; admin set/clear write history; response
  covers projects in the request, including tickets with no usage; POSTs protected and validated; panel renders
  "overridden by admin" next to a client budget.

As built (Task 6/7 depend on these shapes):

- Request: optional `budgets` (default `[]`, at most 5000), each
  `{"event_id": str (1-512), "session_id": str (1-512), "ticket": str (1-256), "budget_usd": float >= 0 | null,
  "budget_tokens": int >= 0 | null, "source": "user" | "default" | "auto", "set_at": ISO datetime}`; null = no limit
  of that kind. The session must be in the same request's `sessions` or already stored for this client, else the
  whole request is rejected with 422 (`budget event for unknown session <id>`), which the client's halving isolates.
  Stored once per `(client_id, event_id)` (`ON CONFLICT DO NOTHING`), `set_by` = `user@host` of the request's
  `client` (whichever parts are set). The ticket is upserted with the others in key order, so it also shows up in
  `tickets`.
- Response additions (all default `[]`, old fields unchanged):
  `admin_budgets: [{"ticket": "#12" (server-normalized), "repo": "acme/widgets", "budget_usd": float | null,
  "budget_tokens": int | null, "set_at": ISO datetime, "set_by": str | null}]` (ordered by repo, ticket);
  `projects: ["acme/widgets", ...]` (sorted repos of every project the request's sessions, usage (via stored
  sessions, or the local fallback) and budgets touched; an empty request covers none);
  `remotes: [{"remote": "<sessions[].repo_remote as sent>", "repo": "acme/widgets"}]` (sorted, distinct, sessions
  with a remote only; resolved by the same `Registry.resolve` call `ingest` files the session under).
- `queries`: `set_admin_budget`, `clear_admin_budget` (returns False and records nothing when there is none),
  `ticket_budget` -> `{in_force, is_admin, clients}` (`clients`: each client's latest event, newest first),
  `budget_history` (newest first), `budgets_for_project` (ticket_id -> `budget_usd, budget_tokens, source,
  is_admin`), `admin_budgets_for_projects`. `budget_events` also keeps the client's `session_id`.
- Ticket page form: `budget_usd` (float, > 0, <= 1e6) and `budget_tokens` (whole number, optional `k`/`M` suffix,
  e.g. `500k`, `1.5M`; > 0, <= 1e10); flashes `admin-budget-saved` / `admin-budget-cleared`. Estimates view: "Budget"
  column after Title, `[admin]` marker; `estimates_for_project` returns `budgets`.

## Task 6: client budget sources, lock and sync (client) (done)

- `scripts/ticket_tracker.py`:
  - Schema/migrations: `tickets.budget_source` (`default`|`user`|`auto`|`admin`, NULL = none),
    `tickets.admin_set_by`, `tickets.admin_set_at`; `budget_events` (`event_id` uuid PK, `ticket`, `session_id`,
    `budget_usd`, `budget_tokens`, `source`, `set_at`, `synced` 0/1); `server_budgets` (`repo`, `ticket`,
    `budget_usd`, `budget_tokens`, `set_by`, `set_at`, PK `(repo, ticket)`); `remote_repos` (`remote` PK, `repo`)
    from the response's `remotes`; `folder_remotes` (`cwd` PK, `remote`) filled by `_resolve_remotes` (including
    '' = no remote).
  - `ticket_key(name)` (trim, drop leading `#`, casefold); `session_repo(conn, sess)` (its `repo_remote`, else its
    folder's cached remote → `remote_repos`; None when unknown — no git in hooks); `ticket_repos(conn, ticket)`
    (the known repos of the ticket's sessions).
  - `ensure_ticket` records a `default` event when a configured default applies; `set_budget(..., source)`
    records an event, refuses (raises `BudgetLocked`) while `budget_source = 'admin'`; `handle_prompt`'s budget
    command and `set-budget` turn that into the "set by admin" message / exit 1.
  - `status_line`, `budget_guidance`, `hard_stop_message`: "(set by admin)"; over an admin budget
    "continue anyway" is refused and the pause message says to ask the admin.
  - Sync: pending budget events (with a resolvable session) go in `budgets`, marked synced after a 2xx (the 422
    split treats them as units like usage rows). The response's `remotes` fill `remote_repos`.
    `_apply_admin_budgets(conn, tickets=None)` runs inside the sync transaction (all tickets) and in
    `assign_ticket` (that ticket, from the local copy): `server_budgets` for the covered repos are replaced at sync;
    a ticket's admin budget comes from its single known repo, else the lowest value per field over the matching
    repos (unknown repo: name match across repos); changed → set budget, source `admin`, reset `last_alert_pct`
    and the override kv, record a local `admin` event (synced = 1); no admin budget any more on a ticket whose
    source is `admin` → restore the latest local non-admin event's values (or none) with its source.
- Tests: default/user events sent once with session; event without a session waits; admin budget applied,
  `budget 99` refused, CLI refused; cleared → own budget restored; same name in two repos: the session's known repo
  picks its own budget, an unknown repo takes the lowest; folder → repo learned at sync and used by a later
  session's hook without git; admin lock applied at ticket choice from the local copy; `12` matches `#12`;
  hard stop with admin budget refuses "continue anyway"; a failing sync still never breaks the hook
  (`errors.log` absent).

As built (Task 7 can use these):

- `ticket_key(name)`, `session_repo(conn, sess)` and `ticket_repos(conn, ticket)` share one SQL join
  (`_SESSION_REPO_SQL`: the session's non-empty `repo_remote`, else `folder_remotes` for its cwd, through
  `remote_repos`). Local data only; `session_repo` is unused so far and is there for `estimate_for`.
- `ensure_ticket(conn, ticket, cfg, session_id=None)` sets `budget_source = 'default'` and records the event only
  when it creates the ticket. `set_budget(conn, ticket, usd, tokens, cfg, source='user', session_id=None)` raises
  `BudgetLocked(admin_lock_message(trow))` before writing anything; `record_budget_event(conn, ticket, usd, tokens,
  source, session_id=None, synced=False)` falls back to the ticket's latest session, else stores NULL; each sync
  pass first fills NULL sessions of unsent events from the ticket's latest session. Helpers `budget_text(trow)`,
  `is_admin_budget(trow)`.
- Sync: `budgets` is always in the request body (an old server ignores it). Units are `usage` / `budget` /
  `session`; a single rejected budget event is retried without its session, then logged to `sync.log` ("server
  rejected budget event …") and marked synced. `_send` returns `(sessions, usage skipped, budget events skipped)`;
  `run_sync` reports "Synced N usage row(s), M budget change(s) and K session(s)". The response's `remotes`,
  `projects` and `admin_budgets` are collected in the pass state and stored by `_store_server_budgets` (only rows
  of covered repos), followed by `_apply_admin_budgets(conn)` in the pass's final transaction.
  `_resolve_remotes` writes `folder_remotes` for every folder it checked, and back-fills folders whose sessions
  were resolved before the table existed.
- `_apply_admin_budgets` also clears the `budget-override:<ticket>` kv when an admin budget is cleared, and only
  refreshes `admin_set_by/at` (no event) when the limits are unchanged. `admin_set_by/at` come from the newest
  matching row. Messages: status line and report "(set by admin)"; lock "Ticket X's budget ($5.00 / 2.00M
  tokens) is set by admin (boss, 2026-11-20) and can't be changed here."; hard stop / 100% guidance say to ask the
  admin; "continue anyway" over an admin budget → "… is set by admin, so 'continue anyway' isn't available".
- `commands/budget.md` unchanged: the hook answers the refused command itself.
- Tests (`SyncTest`, fake server extended with `admin`, `old` and known-session checks): 8 new, 27 total.

## Task 7: estimates on the client (stage 4) (done)

- Server: `SyncResponse.estimates` (`EstimateOut`: ticket, repo, agent tier + p, tokens, low, high,
  suggested budget + percentile, rate, source), built with `views.Engine` for each GitHub project in the request
  with estimates enabled, at most
  `SYNC_ESTIMATES_MAX` per project; any estimate failure leaves the list empty, never fails the sync.
- Client: `estimates` table (`repo`, `ticket`, fields above, `updated_at`; replaced per covered repo);
  `estimate_for(conn, session, ticket)` (the session's repo when known; else name match across repos, several →
  None); `_choose_ticket` appends "Estimate: tier 3 (62%), ~1.20M tokens (600.0K-2.10M), $1.80-$6.30, source
  history n=12 (project). Suggested (p75): budget 1.80M tokens"; with `auto_budget_from_estimate` and no budget
  (`budget_source` NULL) it sets the suggested tokens budget as `auto` and says so. Config key + `TICKET_TRACKER_AUTO_BUDGET` env.
- OpenCode: the TUI dialog's ticket choice already goes through `_choose_ticket` via `opencode-event`; verify the
  message reaches the toast and add a test on `run_opencode_event`.
- Tests (server): response shape, cap, project without estimates → none. (client): message with and without an
  estimate, auto budget set / not over an existing budget / not over admin, same name in two repos → the session's
  repo wins, unknown repo + ambiguous name → nothing, classifier estimate says p90, Claude,
  Codex and OpenCode paths.
- As built (server): `SyncResponse.estimates: list[EstimateOut]` (default `[]`): `{"ticket": "#12" (server name),
  "repo", "agent_tier": str | null, "agent_tier_p" (2 decimals), "tokens", "tokens_low", "tokens_high",
  "tokens_suggested" (whole numbers or null), "suggested_pct" (75 / 90 | null), "rate" (USD per 1M, 4 decimals),
  "source" (`Estimate.tokens_source`)}`. `sync.ingest(..., settings=None)` builds them after its transaction has
  committed, in a transaction of their own (`sync._estimates`), for `queries.sync_estimate_projects` (covered
  projects with `provider = 'github'` and `estimates_enabled`), each through `views.sync_estimates` (one `Engine`
  per project, `queries.open_scored_issues`: open tickets with a successful score, newest ticket first, `LIMIT
  sync.SYNC_ESTIMATES_MAX` = 2000; no Engine is built for a project without any). Any exception is logged on
  `ticket_tracker.sync` and gives `estimates: null` (the field is nullable; `[]` stays the default); the request's
  data is already committed. Tests:
  `server/tests/test_sync_estimates.py`. Changed after review: `views.sync_estimates` caches each project's list
  in-process (`SYNC_CACHE_SECONDS` = 60, LRU `SYNC_CACHE_SIZE` = 256, thread-safe) while `views.FINGERPRINT` is
  unchanged (database + schema, max score_id + count of all scores, active model ids of the project and pooled
  scope, the project's budgeting columns, all `app_settings`, the project's open-ticket count + max ticket_id);
  finished tickets, history and the observed rate can lag by up to the TTL (`SyncEstimatesCacheTest`).
- As built (client): `estimates` table as planned (`updated_at` = local time of the sync). `_send` collects the
  response's `estimates` in the pass state only when the field is present and not null (an old server, or a server
  that failed to build them, leaves `state["estimates"]` None and the stored rows untouched); `_store_estimates` (same final transaction as `_store_server_budgets`) deletes the rows of every covered
  repo and inserts the covered ones. `estimate_for(conn, session_id, ticket)` (NO_TICKET → None);
  `estimate_text(est)` (parts left out when null; None without both tier and tokens); `auto_budget(conn,
  session_id, ticket, est, cfg)` sets `tokens_suggested` as `auto` only when `budget_source`, `budget_usd` and
  `budget_tokens` are all NULL. `_choose_ticket`: link + status line (after any auto budget, so it shows it),
  then the estimate, then "Budget set to 1.80M tokens from the estimate (p75).", then "Now enter your request.",
  all on one line (OpenCode's prompt rewrite replies with it verbatim; the TUI's `set-ticket` toast shows
  `result.message` unchanged, no JS change). Config `auto_budget_from_estimate` (default False), env
  `TICKET_TRACKER_AUTO_BUDGET`. Tests: 5 new in `SyncTest` (stub answers `estimates` when `SyncStub.estimates`
  is set), 32 client tests in total.
- Review fixes (client): `connect()` back-fills budgets from before sources once (kv `migration:budget-sources`,
  `BEGIN IMMEDIATE`): source `user` plus an unsent `user` event (session resolved as for any event), so clearing
  an admin budget restores them and the server learns them. Responses are kept per response
  (`_collect_response`): for each repo in a response's `projects`, its `admin_budgets` replace that repo's, and its
  `estimates` too when the field is a list (null / missing leaves the repo alone); the last response covering a
  repo wins. Malformed rows (non-string ticket/repo/text fields, unreadable limits, non-scalar tier, non-dict
  entries) are skipped; `_number` also catches `OverflowError` and rejects booleans; an unreadable estimate number
  is stored as NULL. A lone budget event rejected with and without its session: its session is sent alone; if
  that is rejected too the event stays pending (logged, counted as skipped) for the session's retry, else it is
  skipped as before. Budget events are fetched by `rowid` cursor, so events left pending can't loop a pass.
  `assign_ticket` creates the ticket without the default's event and records it only if the source is still
  `default` after `_apply_admin_budgets` (an admin-from-creation ticket that is later cleared then has no budget).
  `UNTRACKED`: no budget events, no admin budgets. A prompt turned away while `admin_paused()` (admin budget at
  100 %+: the hard stop, or the refused "continue anyway") starts a background sync via `sync_due()` (Claude/Codex
  UserPromptSubmit, OpenCode `prompt`); both messages name `python "<script>" sync` (`sync_hint()`). Tests: 9 new
  in `SyncTest` (`sync_in_batches` runs `run_sync` in-process with a small `SYNC_BATCH`; the stub gained
  `reject_sessions` and `script`).

## Task 8: docs (done)

- README (classifier, retrain, admin budgets and how they reach clients, `auto_budget_from_estimate`, new env
  vars), `CLAUDE.md` bullets (stage 3, stage 4/5 sync fields, budget sources and lock), `gotchas.md` (admin budget
  only after a sync; lowest-of-repos rule; pickled models tied to the scikit-learn version), `recipes.md` if a
  recipe changes, `commands/*.md` fallback text for the refused budget.
- As built: `commands/*.md` intentionally unchanged: the hook answers the refused budget command itself (see Task 6
  As built).

## Risks

- Most repos will never reach 50 finished tickets; the pooled model and history stay the common path.
- Pickle compatibility across scikit-learn upgrades: handled by the version check + retrain, at the cost of a
  history-based estimate until the next training check.
- A locked admin budget plus `hard_budget` can stop a developer mid-task until the admin raises it, and the raise
  only arrives at the next sync (`sync_interval_seconds`, default 60 s, after a Stop).
- Ticket names are keyed per project on the server but by name alone on the client. Repo-aware matching covers
  folders that have synced before; a brand-new folder falls back to name matching (lowest admin budget, ambiguous
  estimate → nothing) until its first sync, and spend totals for one name still mix repos locally.
- Budget events need a session to find their project; a `set-budget` run from the CLI for a ticket with no session
  stays local until one exists.
- The Codex and OpenCode TUI paths remain unverified live (see `CLAUDE.md`).
