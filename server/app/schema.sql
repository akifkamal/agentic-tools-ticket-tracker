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
