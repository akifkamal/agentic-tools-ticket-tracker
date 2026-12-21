# Plan: issue estimates, stage 6 (shadow classifiers per repo and agent model)

Spec: `docs/prd/issue-estimates.md`, "Stage 6" (and the updated "Token estimate precedence"). Earlier plans:
`docs/archive/plan-stage-3.md`.

Decisions (2026-12-20, from the user):
- "Model" = the coding agent's model. Scopes: repo × agent model, plus one pooled scope over everything. Stage 3's
  per-repo scope is retired.
- Open issues are predicted for the repo's main model (most tokens, last 90 days). A finished ticket counts for a
  repo × model scope only when its own agent model is that model.
- History stays between the classifiers and the decider guess. A classifier must beat the baseline estimate
  (history, else decider guess) to go live.
- Shadow check: rolling window of the last 10 finished tickets with recorded predictions; live when median log
  error is lower AND closer on >= 60 % of them; reverts when that stops holding.
- Retraining cadence unchanged: `TRAIN_MIN_TICKETS` 50, `TRAIN_EVERY` 20, per scope.

My own calls (flag any you disagree with):
- The shadow window counts predictions from **any version** of a scope (each made by the version current at the
  time). Judging per version would rarely fill a window of 10 with retraining every 20 and the 7-day finish lag.
- Every successful training becomes the scope's current version. Held-out errors (vs the baseline estimate) are
  still computed and stored, for information only.
- Decider and history predictions are recorded too, not recomputed later: history drifts as tickets finish, so
  the comparison has to use what history said at the time.
- The comparator is the baseline estimate, never another classifier, so the pooled and repo × model scopes don't
  judge each other.

Tests follow the existing style: `cd server && python -m unittest discover -s tests -t .`, DB tests gated on
`TEST_DATABASE_URL`. No client changes: clients only read `estimates` from the sync response, whose shape stays the
same (only `source` strings change).

## Task 1: agent model helpers (pure + queries) (done)

Done as `app/agent_models.py` (`normalize_model`, `sql()`; the prefix is everything up to the last `/`, and an
empty result is None) and `queries.AGENT_MODEL`, `dominant_model()`, `ticket_agent_models`, `main_model`,
`training_rows(..., agent_model)`, `model_scopes_with_finished`. Tests: `tests/test_agent_models.py`.

- `app/estimates.py` (or a small `app/agent_models.py`): `normalize_model(model)`: lowercase, drop a
  `provider/` prefix, drop a trailing `-\d{8}`; None/blank → None.
- `app/queries.py`:
  - `ticket_agent_models(conn, ticket_ids)` → {ticket_id: model}: per ticket, the normalized model with the most
    tokens (`TOKENS` expression, subagents included). Normalization in SQL (`lower`, `regexp_replace`) so it can
    group; a Python test pins the SQL and the Python helper to the same results.
  - `main_model(conn, project_id, days=90)` → the repo's top normalized model, or None.
  - `training_rows(conn, project_id, kind, version, agent_model=None)`: rows gain `agent_model`; with
    `agent_model` set, only that model's tickets (pooled: `project_id` None, no model filter).
  - `model_scopes_with_finished(conn)` → [(project_id, agent_model)] with finished tickets (replaces
    `projects_with_finished` in `train_pass`).
- Tests: normalization table (`claude-opus-4-5-20251101`, `anthropic/claude-sonnet-4-5`, `GPT-5`, None); dominant
  model picks by tokens, ties by name; usage without a model ignored; main model limited to 90 days.

## Task 2: schema (done)

Done. New index names `ticket_models_scope_version` / `ticket_models_scope_active` (the old ones are dropped
`IF EXISTS`). `queries.SCOPE_ROWS`; `active_model` / `last_model` / `models_for` take a keyword `agent_model`
(exact scope: without it, pooled or a retired per-repo scope; Task 6 needs a "all scopes of a project" listing).
`scope_lock(conn, project_id, agent_model=None)`. Tests in `test_schema.py`, `test_trainer.AgentModelScopeTest`.

- `app/schema.sql`:
  - `ticket_models.agent_model text` (NULL = pooled, or a retired stage 3 per-repo row). Replace the two unique
    indexes with `(kind, coalesce(project_id, 0), coalesce(agent_model, ''), version)` and the same `WHERE active`.
    One-time: `UPDATE ticket_models SET active = false WHERE project_id IS NOT NULL AND agent_model IS NULL`
    (idempotent; retired rows stay listed).
  - `ticket_predictions (prediction_id serial, ticket_id, score_id REFERENCES ticket_scores, kind, source text
    CHECK (source IN ('decider','history','classifier')), model_id integer REFERENCES ticket_models NULL,
    value double precision NOT NULL, recorded_at timestamptz DEFAULT now())`, unique on
    `(score_id, kind, source, coalesce(model_id, 0))`; index on `(ticket_id)`.
  - `model_scopes (kind, project_id NULL, agent_model NULL, n int, error_classifier, error_baseline, win_share,
    live boolean, live_since timestamptz, checked_at)`, unique on `(kind, coalesce(project_id,0),
    coalesce(agent_model,''))`.
- `queries.SCOPE`, `active_model`, `last_model`, `save_model`, `models_for`: take `agent_model`; the
  `save_model` advisory lock key includes it (`hashtext(kind || ':' || coalesce(agent_model, ''))`).
- `trainer.scope_lock` keys on `(project_id, agent_model)` via `hashtext`. The project "retrain now" takes each
  scope's lock in turn.
- Tests (DB): schema applies twice; retired rows are deactivated; two scopes of one project can both have an
  active model.

## Task 3: training per scope (trainer) (done)

Done. Status `TRAINED` replaces `PROMOTED`/`NOT_PROMOTED`; outcome key `ScopeKey = (kind, project_id,
agent_model)`; `scope_name(project_id, agent_model)`, `outcome_line()`; `baseline_predictor()` replaces
`current_predictor`; `train_due` refuses a project without an agent model; `train_scope` covers every repo × model
scope of a project (none → one `BELOW` line per kind); `Engine.baseline_estimate(row)`; `Engine(scopes=)` removed.
Until Task 5 the views still show the pooled active model without a shadow check.

- `train_due(conn, settings, kind, project_id, agent_model=None, force=False)`: rows via the new
  `training_rows`. `_fit` trains on the train split, computes held-out errors against the **baseline estimate**
  (`Engine.baseline_estimate`, Task 5) for information, refits on all rows and saves with `promoted=True`
  (= current version). `current_source` = "history or AI estimate" / "decider".
- `train_pass`: scopes = `model_scopes_with_finished` + pooled; then runs the shadow check (Task 4) for every scope
  with a model, then records predictions (Task 4).
- `train_scope(project_id, force)` (retrain now): every repo × model scope of the project (or pooled).
  `Outcome` lines name the scope (`project 3 · claude-opus-4-5 tokens model: …`).
- Tests: a repo with 60 finished tickets split 40/20 between two models trains neither repo × model scope (each
  needs 50 of its own); pooled trains at 50 overall; TRAIN_EVERY per scope; a new
  version always becomes current; held-out errors stored.

## Task 4: recording and the shadow check (done)

Done. `app/shadow.py` (`check`; ties are not wins, the median comparison is strict); settings `shadow_window` /
`shadow_win_share`; `queries.predictable_scores` (opted-in projects), `record_prediction`, `shadow_rows`,
`model_scope`, `save_model_scope`, `scopes_with_models`; `Engine.unmodelled` / `decider_estimate`;
`trainer.shadow_check`, `check_scopes`, `record_predictions`, `record(pool, settings, logger)`; recording runs after
`train_pass` and after `score_pass` (inside the score job lock), never on "retrain now". Only positive values are
recorded; a history row only when the estimate's source is history. Tests: `tests/test_shadow.py`.

- `app/shadow.py` (pure): `check(rows, window, win_share)` → `Check(n, error_classifier, error_baseline,
  win_share, live)`: rows = (classifier, baseline, actual) newest last; uses `classifier.log_error`.
- `queries.predictable_scores(conn)`: open tickets' latest good non-late score with no usage, with project_id,
  answers, features, scorer_version.
- `trainer.record_predictions(conn, settings)`: per project, one `Engine`; for each predictable score, insert
  (ON CONFLICT DO NOTHING) the decider guess (`Estimate.tokens` with classifiers and history off), the history
  estimate (None → no row), and each current classifier version that applies (pooled; repo × main model) for
  both kinds where they apply (review: decider expected review hours + review classifiers). Called at the end of
  `train_pass` and of `jobs.score_pass` (after scoring, in its own transaction; a failure is logged, never fails
  the pass).
- `queries.shadow_rows(conn, kind, project_id, agent_model, window)`: finished tickets (the `FINISHED` query) of
  the scope (repo × model: that project and agent model), joined to their baseline score's predictions recorded
  before `first_used`: the latest classifier row from any version of the scope and the latest history row, else
  decider row; actual = tokens / review hours; newest `window` by `last_used`.
- `trainer.shadow_check(conn, settings, kind, project_id, agent_model)` → upserts `model_scopes`; logs
  `… went live` / `… back to shadow` on a change; keeps `live_since` while live.
- Settings: `SHADOW_WINDOW` (10), `SHADOW_WIN_SHARE` (0.6) in `config.py` + README env table.
- Tests: pure check (window not full → not live; lower median but 50 % wins → not live; both → live; reverts);
  recording is idempotent and skips scores with usage and late scores; predictions recorded after first usage
  don't count; a repo × model scope ignores tickets done by another model.

## Task 5: engine precedence (views) (done)

Done. `views.loaded()` (the one "usable model" rule), `load_current()` (a scope's active model, live or not; used by
recording), `load_live()` (repo × main model if live, else pooled if live); `load_active` / `MODEL_SCOPES` removed;
`ActiveModel.agent_model` / `model_id`; `Engine.main_model`; `FINGERPRINT` includes `model_scopes`;
`source_label` shows "(this repo · m)"; the `active` badge reads `current`. Retired per-repo models are never shown.

- `views.load_active` → `load_live(conn, kind, project_id, main_model, version)`: the repo × main-model scope's
  current model if `model_scopes.live`, else the pooled one if live; `ActiveModel` gains `agent_model`, label
  `classifier vN (project · <model>)` / `classifier vN (pooled)`.
- `Engine.__init__` computes `main_model` once; `Engine.baseline_estimate(row)` = the estimate with classifiers
  off (history without the ticket, else decider), used by the trainer and recording. `Engine.current(kind, scope)`
  → the current (not necessarily live) model of a scope, for recording.
- `trainer.current_predictor` is replaced by `baseline_estimate`; `scopes=` argument removed.
- `main.source_label`: "(project · m)" shown as "(this repo · m)"; JSON keeps raw strings.
- Tests: precedence table (repo × model live > pooled live > history > decider; a shadow-only model is never
  shown); Estimates view, ticket page, API and `sync_estimates` give the same source for one issue (extend
  `test_sync_estimates.py`); `views.FINGERPRINT` includes `model_scopes` so the sync cache refreshes on going live.

## Task 6: UI and docs (done)

Done. `queries.project_models` / `project_model_scopes`; `main.model_groups` and `main.shadow_status` (pure);
`_models.html` renders one `.scope` block per scope (main model first) with a status line per kind that has a
current version, then its versions; retired rows in `<details class="retired">` with a "retired" badge. Docs:
`CLAUDE.md` stage 3 paragraph → stages 3 and 6, PRD stage 6 criteria ticked, stage 3 ones marked superseded, README.

- `_models.html`: grouped by scope (repo × model on the project settings page, pooled on `/settings`); per scope
  the shadow status line from the PRD, then its versions (holdout errors labelled "held-out vs baseline, info");
  retired stage 3 rows under a collapsed "earlier per-repo models".
- `tests/test_ui.py`: captions on the new tables, contrast unchanged.
- Update `CLAUDE.md` (stage 3 paragraph → stage 6 rules), `docs/prd/issue-estimates.md` criteria ticks, README
  settings.

## Order and risks

Order: 1 → 2 → 3 → 4 → 5 → 6. `Engine.baseline_estimate` (described in Task 5) is added in Task 3, where the
trainer first needs it; Task 5 needs `model_scopes` from Task 4.

Risks:
- Going live takes weeks (prediction before work + 7-day finish lag). Until then estimates are history/decider,
  same as now for repos below 50, but **repos that today show a promoted stage 3 per-repo model lose it** until a
  scope goes live. Alternative: keep showing the retired model until a stage 6 scope goes live; say if you want it.
- Model-id drift splits scopes; normalization only drops dates and provider prefixes.
- `record_predictions` cost: one row per open predictable issue × (2 + applicable classifiers) × kind per new
  score/version; bounded by `SYNC_ESTIMATES_MAX`-sized issue lists in practice. Indexed by score_id.
- The dominant-model and shadow queries run over `usage`; covered by `usage_ticket`.
