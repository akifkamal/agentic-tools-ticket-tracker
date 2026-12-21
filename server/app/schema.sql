-- Applied on every start; every statement is idempotent.
CREATE TABLE IF NOT EXISTS clients (
    client_id     uuid PRIMARY KEY,
    user_name     text,
    host          text,
    api_key_name  text,
    api_key_id    text,            -- fingerprint of the key the client is bound to (config.key_id)
    first_seen    timestamptz NOT NULL DEFAULT now(),
    last_seen     timestamptz NOT NULL DEFAULT now()
);

-- One row per repo (provider + "owner/name"); sessions outside a recognised repo use provider 'unknown'.
CREATE TABLE IF NOT EXISTS projects (
    project_id  serial PRIMARY KEY,
    provider    text NOT NULL,
    repo        text NOT NULL,
    remote_url  text,
    web_url     text,
    UNIQUE (provider, repo)
);

-- validation_status: pending | valid | invalid | unverified | unsupported | none (the UNTRACKED opt-out)
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id          serial PRIMARY KEY,
    project_id         integer NOT NULL REFERENCES projects,
    ticket             text NOT NULL,
    title              text,
    url                text,
    state              text,
    validation_status  text NOT NULL DEFAULT 'pending',
    validated_at       timestamptz,
    validation_error   text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    UNIQUE (project_id, ticket)
);

CREATE TABLE IF NOT EXISTS sessions (
    client_id     uuid NOT NULL REFERENCES clients,
    session_id    text NOT NULL,
    agent         text NOT NULL,
    project_id    integer NOT NULL REFERENCES projects,
    ticket_id     integer REFERENCES tickets,
    model         text,
    cwd           text,
    repo_remote   text,
    parent_id     text,
    started_at    timestamptz NOT NULL,
    last_seen_at  timestamptz NOT NULL,
    ended_at      timestamptz,
    turns         integer NOT NULL DEFAULT 0,
    PRIMARY KEY (client_id, session_id)
);

CREATE TABLE IF NOT EXISTS usage (
    client_id           uuid NOT NULL REFERENCES clients,
    usage_id            text NOT NULL,
    session_id          text NOT NULL,
    agent               text NOT NULL,
    project_id          integer NOT NULL REFERENCES projects,
    ticket_id           integer REFERENCES tickets,
    model               text,
    input_tokens        bigint NOT NULL DEFAULT 0,
    output_tokens       bigint NOT NULL DEFAULT 0,
    cache_read_tokens   bigint NOT NULL DEFAULT 0,
    cache_write_tokens  bigint NOT NULL DEFAULT 0,
    reasoning_tokens    bigint NOT NULL DEFAULT 0,
    cost_usd            double precision,
    cost_source         text,
    is_subagent         boolean NOT NULL DEFAULT false,
    recorded_at         timestamptz NOT NULL,
    PRIMARY KEY (client_id, usage_id)
);
CREATE INDEX IF NOT EXISTS usage_ticket ON usage (ticket_id);
CREATE INDEX IF NOT EXISTS usage_project_time ON usage (project_id, recorded_at);
CREATE INDEX IF NOT EXISTS usage_time ON usage (recorded_at);

-- Issue scoring (docs/prd/issue-estimates.md). token_enc is the project's GitHub token, encrypted with SECRET_KEY;
-- token_hint is its prefix and last 4 characters. scan_status: the last scoring pass (time, counts, error, skip reason).
ALTER TABLE projects ADD COLUMN IF NOT EXISTS estimates_enabled boolean NOT NULL DEFAULT false;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS token_enc bytea;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS token_hint text;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS token_set_at timestamptz;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS scan_status jsonb;
-- What the saved token couldn't read when it was checked (contents, issues, pulls).
ALTER TABLE projects ADD COLUMN IF NOT EXISTS token_missing text[];
-- Hash of the issue's title, body and labels as the scorer last saw them.
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS issue_hash text;

-- One row per scoring of an issue; a failed scoring keeps its error and no answers.
CREATE TABLE IF NOT EXISTS ticket_scores (
    score_id        serial PRIMARY KEY,
    ticket_id       integer NOT NULL REFERENCES tickets,
    scored_at       timestamptz NOT NULL DEFAULT now(),
    scorer_version  text NOT NULL,
    decider_model   text,
    retriever       text,
    repo_commit     text,
    issue_hash      text,
    context         jsonb,           -- files (with blob shas) and symbols given to the decider
    answers         jsonb,           -- {question: {option: probability}}
    features        jsonb,
    error           text
);
CREATE INDEX IF NOT EXISTS ticket_scores_ticket_time ON ticket_scores (ticket_id, scored_at);
-- A late score was taken after the ticket's first usage (it had none before): never a baseline, never re-scored.
ALTER TABLE ticket_scores ADD COLUMN IF NOT EXISTS late boolean NOT NULL DEFAULT false;

-- Budgeting (stage 2 of docs/prd/issue-estimates.md). Global values: keys budget_model, usd_per_mtok, hourly_rate.
CREATE TABLE IF NOT EXISTS app_settings (
    key         text PRIMARY KEY,
    value       text,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
-- Per-project overrides; NULL inherits the global setting.
ALTER TABLE projects ADD COLUMN IF NOT EXISTS budget_model text;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS usd_per_mtok double precision;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS hourly_rate double precision;

-- Hand-entered effort for a ticket; authoritative over PR signals. NULL hours = not entered.
CREATE TABLE IF NOT EXISTS ticket_effort (
    ticket_id      integer PRIMARY KEY REFERENCES tickets,
    review_hours   double precision,
    by_hand_hours  double precision,
    entered_at     timestamptz NOT NULL DEFAULT now()
);

-- Merged pull requests linked to a ticket's issue, with their review signals as last fetched from GitHub.
CREATE TABLE IF NOT EXISTS ticket_prs (
    ticket_id          integer NOT NULL REFERENCES tickets,
    pr_number          integer NOT NULL,
    merged_at          timestamptz,
    opened_at          timestamptz,
    first_approved_at  timestamptz,
    review_rounds      integer,
    review_comments    integer,
    additions          integer,
    deletions          integer,
    fetched_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (ticket_id, pr_number)
);
-- When the ticket's PRs were last collected (NULL = never).
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS prs_fetched_at timestamptz;

-- Classifier models (stage 3 of docs/prd/issue-estimates.md): every trained version, promoted or not, and failed
-- trainings (error set, no blob). project_id NULL = the pooled model. n_rows: finished tickets the training saw
-- (the next one is due at n_rows + TRAIN_EVERY); n_train / n_holdout: the candidate's split, a promoted model's blob
-- is refitted on all n_rows. error_*: median |log(expected / actual)| on the held-out tickets. At most one active
-- model per kind and scope; the blob is a pickle tied to sklearn_version.
CREATE TABLE IF NOT EXISTS ticket_models (
    model_id         serial PRIMARY KEY,
    kind             text NOT NULL CHECK (kind IN ('tokens', 'review')),
    project_id       integer REFERENCES projects,
    version          integer NOT NULL,
    scorer_version   text NOT NULL,
    trained_at       timestamptz NOT NULL DEFAULT now(),
    n_rows           integer NOT NULL,
    n_train          integer,
    n_holdout        integer,
    error_candidate  double precision,
    error_current    double precision,
    current_source   text,
    promoted         boolean NOT NULL DEFAULT false,
    active           boolean NOT NULL DEFAULT false,
    sklearn_version  text NOT NULL,
    blob             bytea,
    meta             jsonb,           -- edges, medians, feature names
    error            text
);
-- Stage 6: a scope is (project_id, agent_model): NULL agent_model with a project_id is a retired stage 3 per-repo
-- model (kept for the list, never active again); both NULL = pooled. The stage 3 indexes (scope = project_id only)
-- are replaced by ones that include the agent model.
ALTER TABLE ticket_models ADD COLUMN IF NOT EXISTS agent_model text;
DROP INDEX IF EXISTS ticket_models_version;
DROP INDEX IF EXISTS ticket_models_active;
CREATE UNIQUE INDEX IF NOT EXISTS ticket_models_scope_version
    ON ticket_models (kind, coalesce(project_id, 0), coalesce(agent_model, ''), version);
CREATE UNIQUE INDEX IF NOT EXISTS ticket_models_scope_active
    ON ticket_models (kind, coalesce(project_id, 0), coalesce(agent_model, '')) WHERE active;
-- Retire the stage 3 per-repo models. Runs on every start-up: it only matches rows no stage 6 scope can activate.
UPDATE ticket_models SET active = false WHERE project_id IS NOT NULL AND agent_model IS NULL AND active;

-- Recorded predictions (stage 6): what each estimate source said for an issue's score while the issue had no usage
-- yet, so the shadow check compares against what history said at the time. model_id: the classifier version
-- (source 'classifier'), NULL for the decider guess and history. value: tokens, or review hours (kind 'review').
-- Once per score, kind, source and model version.
CREATE TABLE IF NOT EXISTS ticket_predictions (
    prediction_id  bigserial PRIMARY KEY,
    ticket_id      integer NOT NULL REFERENCES tickets,
    score_id       integer NOT NULL REFERENCES ticket_scores,
    kind           text NOT NULL CHECK (kind IN ('tokens', 'review')),
    source         text NOT NULL CHECK (source IN ('decider', 'history', 'classifier')),
    model_id       integer REFERENCES ticket_models,
    value          double precision NOT NULL,
    recorded_at    timestamptz NOT NULL DEFAULT now()
);
-- Databases created with an integer id get a bigint one (and sequence), once; a no-op afterwards.
DO $$
BEGIN
    IF (SELECT atttypid = 'integer'::regtype FROM pg_attribute
        WHERE attrelid = 'ticket_predictions'::regclass AND attname = 'prediction_id') THEN
        ALTER TABLE ticket_predictions ALTER COLUMN prediction_id TYPE bigint;
    END IF;
    IF (SELECT seqtypid = 'integer'::regtype FROM pg_sequence
        WHERE seqrelid = pg_get_serial_sequence('ticket_predictions', 'prediction_id')::regclass) THEN
        EXECUTE format('ALTER SEQUENCE %s AS bigint', pg_get_serial_sequence('ticket_predictions', 'prediction_id'));
    END IF;
END $$;
CREATE UNIQUE INDEX IF NOT EXISTS ticket_predictions_once
    ON ticket_predictions (score_id, kind, source, coalesce(model_id, 0));
CREATE INDEX IF NOT EXISTS ticket_predictions_ticket ON ticket_predictions (ticket_id);

-- The latest shadow check per scope and kind (stage 6; project_id and agent_model NULL = pooled): over the last n
-- finished tickets with recorded predictions, the classifier's and the baseline estimate's median
-- |log(predicted / actual)| and the share the classifier was closer on. live: shown in estimates; live_since kept
-- while it stays live.
CREATE TABLE IF NOT EXISTS model_scopes (
    kind              text NOT NULL CHECK (kind IN ('tokens', 'review')),
    project_id        integer REFERENCES projects,
    agent_model       text,
    n                 integer NOT NULL DEFAULT 0,
    error_classifier  double precision,
    error_baseline    double precision,
    win_share         double precision,
    live              boolean NOT NULL DEFAULT false,
    live_since        timestamptz,
    checked_at        timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS model_scopes_scope
    ON model_scopes (kind, coalesce(project_id, 0), coalesce(agent_model, ''));

-- Budgets (stage 5 of docs/prd/issue-estimates.md). budget_events is the append-only history of a ticket's budgets:
-- clients' own changes (user, default, auto; keyed by client + the client's event id, so a resend is harmless) and
-- the admin's (admin, admin cleared; client_id NULL). NULL budget = no limit of that kind. set_by: the admin's login
-- or the client's user@host.
CREATE TABLE IF NOT EXISTS budget_events (
    event_id         serial PRIMARY KEY,
    ticket_id        integer NOT NULL REFERENCES tickets,
    client_id        uuid REFERENCES clients,
    client_event_id  text,
    session_id       text,
    source           text NOT NULL CHECK (source IN ('user', 'default', 'auto', 'admin', 'admin cleared')),
    budget_usd       double precision,
    budget_tokens    bigint,
    set_at           timestamptz NOT NULL DEFAULT now(),
    set_by           text,
    UNIQUE (client_id, client_event_id)
);
CREATE INDEX IF NOT EXISTS budget_events_ticket_time ON budget_events (ticket_id, set_at);

-- The admin budget in force on a ticket (locked on every client); clearing it deletes the row.
CREATE TABLE IF NOT EXISTS ticket_admin_budgets (
    ticket_id      integer PRIMARY KEY REFERENCES tickets,
    budget_usd     double precision,
    budget_tokens  bigint,
    set_at         timestamptz NOT NULL DEFAULT now(),
    set_by         text
);

-- The last "retrain now" outcome per scope (project_id, 0 = pooled): the settings page shows it after the
-- POST/redirect/GET, so a reload doesn't train again. With workers, `queued_at` is when a retrain was queued and
-- `at` when its outcome was stored (NULL until the first one): pending while `queued_at` is the later (and
-- newer than queries.RETRAIN_STALE; older, it never reported back).
CREATE TABLE IF NOT EXISTS retrain_outcomes (
    scope       integer PRIMARY KEY,
    message     text,
    error       text,
    at          timestamptz
);
ALTER TABLE retrain_outcomes ADD COLUMN IF NOT EXISTS queued_at timestamptz;
ALTER TABLE retrain_outcomes ALTER COLUMN at DROP NOT NULL;
ALTER TABLE retrain_outcomes ALTER COLUMN at DROP DEFAULT;

-- Per background job state shared by the workers (worker mode): `retry_at` is when the job's pending self-retry
-- runs (the score job, while the decider isn't ready). One retry at a time: a run claims it only once it is due
-- (queries.claim_retry), so retries queued by overlapping runs don't pile up.
CREATE TABLE IF NOT EXISTS job_state (
    name        text PRIMARY KEY,
    retry_at    timestamptz
);

-- Failed dashboard logins per client IP (docs/prd/dashboard-login.md R): the next attempt is allowed at `next_at`
-- (auth.login_delay of `failures`). A row whose `last_at` is older than auth.LOGIN_FORGET_SECONDS counts as none
-- and is deleted by the next failure (queries.record_login_failure); a successful login deletes the IP's row.
CREATE TABLE IF NOT EXISTS login_failures (
    ip          text PRIMARY KEY,
    failures    integer NOT NULL,
    last_at     timestamptz NOT NULL,
    next_at     timestamptz NOT NULL
);

-- Sync API keys created on the dashboard (docs/prd/api-credentials.md K1), next to the API_KEYS env ones. key_id is
-- config.key_id(key) (what clients.api_key_id binds to), key_hash its full SHA-256 for the lookup; the key itself is
-- never stored. revoked_at NULL = active; active names are unique ignoring case.
CREATE TABLE IF NOT EXISTS api_keys (
    key_id      text PRIMARY KEY,
    key_hash    text NOT NULL UNIQUE,
    name        text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    created_by  text,
    revoked_at  timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS api_keys_active_name ON api_keys (lower(name)) WHERE revoked_at IS NULL;

-- Session corrections (docs/prd/session-corrections.md). A slice is the usage of one root session (sessions.parent_id
-- followed up; a session whose row hasn't synced is its own root) under one reported ticket. reported_ticket_id is
-- the ticket the client sent; ticket_id, which every query reads, is the effective one: the reported ticket unless
-- a slice_corrections row reassigns the slice. queries.apply_corrections re-derives ticket_id and wasted from them.
-- Rows from before corrections keep a NULL reported_ticket_id, read as "same as ticket_id" (they were never
-- corrected; apply_corrections stores it when it moves one). No back-fill: it would rewrite all of usage here.
ALTER TABLE usage ADD COLUMN IF NOT EXISTS reported_ticket_id integer REFERENCES tickets;
ALTER TABLE usage ADD COLUMN IF NOT EXISTS wasted boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS usage_session ON usage (client_id, session_id);
CREATE INDEX IF NOT EXISTS usage_reported_ticket ON usage (reported_ticket_id);
CREATE INDEX IF NOT EXISTS sessions_parent ON sessions (client_id, parent_id) WHERE parent_id IS NOT NULL;

-- One row per corrected slice (session_id = the root session): to_ticket_id NULL = not reassigned. A row that is
-- neither reassigned nor wasted is deleted (queries.correct_slice). slice_correction_events is the audit trail:
-- one row per change, with the slice's effective ticket before and after, and the wasted flag after.
CREATE TABLE IF NOT EXISTS slice_corrections (
    client_id       uuid NOT NULL REFERENCES clients,
    session_id      text NOT NULL,
    from_ticket_id  integer NOT NULL REFERENCES tickets,
    to_ticket_id    integer REFERENCES tickets,
    wasted          boolean NOT NULL DEFAULT false,
    set_by          text,
    set_at          timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (client_id, session_id, from_ticket_id)
);

CREATE TABLE IF NOT EXISTS slice_correction_events (
    event_id        bigserial PRIMARY KEY,
    client_id       uuid NOT NULL REFERENCES clients,
    session_id      text NOT NULL,
    from_ticket_id  integer NOT NULL REFERENCES tickets,
    old_ticket_id   integer REFERENCES tickets,
    new_ticket_id   integer REFERENCES tickets,
    wasted          boolean NOT NULL,
    set_by          text,
    set_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS slice_correction_events_slice
    ON slice_correction_events (client_id, session_id, from_ticket_id, set_at);
