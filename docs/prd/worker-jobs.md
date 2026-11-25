# PRD: Background jobs in a Celery worker

Status: shipped (plan in docs/plan.md, 2026-11-24).

## Problem

The API process runs every background job itself. `lifespan` starts three asyncio loops (validator + PR signals,
scorer, trainer), and "retrain now" trains inside the HTTP request. As a result:

- an API restart or deploy interrupts a long scoring or training pass, and every API replica would start its own
  loops;
- the API container needs git, CodeGraph and the `repos` volume, and it shares CPU and memory with clone/index/train
  work, so the dashboard and `/api/v1/sync` slow down during passes;
- "retrain now" holds a request open for the length of a training run.

## Decisions (user, 2026-11-24)

- **Celery** runs every job, with **Redis** as broker (and result backend). Celery beat does the scheduling.
- **One task per pass**: the existing pass functions (`validate_due` + `collect_pr_signals`, `score_due`,
  `train_pass`) each become one task, keeping their locks and caps. "Retrain now" becomes one task per scope. No
  per-project fan-out.
- **"Retrain now" enqueues and returns at once**: it redirects with a "queued" flash, the worker stores the outcome
  in `retrain_outcomes`, and the settings page shows it when it's there.
- **In-process fallback**: without `CELERY_BROKER_URL`, the API runs the jobs itself as it does today. That covers
  local dev and tests without Redis. Both modes call the same job functions.

## Behaviour

### Modes

- **Worker mode** (`CELERY_BROKER_URL` set): the API starts no loops. `beat` enqueues the passes. The `worker`
  service runs them, and only the worker needs git, CodeGraph, the decider and the `repos` volume.
- **In-process mode** (unset): `lifespan` starts the loops as today. "Retrain now" runs in a background thread of
  the API; `dispatch` keeps those threads (`app.state.job_threads`), and shutdown joins them (up to
  `JOB_JOIN_SECONDS`, 30 s in all) before closing the pool. Disabling estimates deletes the clone synchronously in
  the request, as before (`msg=disabled-clone-kept` when that fails).

### Jobs (`app/jobs.py`, shared by both modes)

| Job | Schedule | Notes |
|---|---|---|
| `validate` | every `VALIDATE_INTERVAL_SECONDS` (0 = off) | `validate_due`, then `collect_pr_signals` (two passes, either may fail alone) |
| `score` | every `SCORE_INTERVAL_SECONDS`, only with `DECIDER_URL` (0 = off) | a pass that returns `retry` re-enqueues itself after `SCORE_RETRY_SECONDS`, at most one pending retry |
| `train` | every `TRAIN_CHECK_SECONDS` (0 = off), first run after `START_DELAY_SECONDS` | `train_pass` |
| `retrain(scope)` | on "retrain now" | `train_scope(force=True)`, then stores the outcome |
| `remove_clone(project)` | on disabling estimates (worker mode) | `repos.remove`; `_sweep` still catches leftovers |

- **No overlap.** Each periodic job runs under a Postgres session advisory lock named after the job, which works
  across workers and in both modes. A run that finds the lock taken logs `<job>: skipped, already running` and
  returns. The lock's connection is taken and released in a thread; a cancel (even a repeated one) waits for that
  thread, so no pooled connection keeps the lock.
  The trainer's per-scope `scope_lock` stays as it is.
- **One pending score retry.** The worker claims the retry in `job_state` (`queries.claim_retry`: `INSERT ... ON
  CONFLICT DO UPDATE SET retry_at = now() + SCORE_RETRY_SECONDS WHERE retry_at IS NULL OR retry_at <= now()
  RETURNING`) and queues it only when a row comes back, so beat ticks and overlapping runs during a long decider
  outage don't each start a retry chain. `broker_transport_options["visibility_timeout"]` is 12 h: a countdown
  message stays unacked in the worker until it runs and is redelivered after that timeout.
- **Beat ticks.** Each beat entry expires after one interval, so ticks queued while no worker runs don't pile up.
  Beat keeps no schedule across a recreated container (`/tmp`), so on `beat_init` it queues a first run of each
  job (`first_runs`: validate and score at once, train after `START_DELAY_SECONDS`), as the in-process loops do.
- **Publishing fails fast.** The broker connection has connect/read timeouts and a publish is retried once, so an
  unreachable Redis answers "retrain now" within seconds instead of hanging.
- **Delivery.** Tasks are acked on receipt (no `acks_late`). A worker killed mid-pass loses that run, and the next
  beat tick retries it, so a long pass is never redelivered after Redis' visibility timeout. A lost `retrain` is
  shown as queued for at most `RETRAIN_STALE` (below).
- **Messages are JSON only** (`task_serializer`, `result_serializer`, `accept_content`), never pickle.
- **Task arguments are checked.** They come from the broker: `retrain(project_id)` takes None or an int (not a bool)
  >= 1, `remove_clone(project_id)` such an int (`jobs.valid_project_id`); anything else is logged as a warning and
  dropped. `jobs.remove_clone` and `repos.remove` refuse such an id too (defence in depth: `Path(data_dir) / "/"`
  is the root).
- **Failures** are logged with the same messages as the loops and never crash the worker; the next tick retries.

### "Retrain now"

- The POST records `queued_at = now()` for the scope (`retrain_outcomes`), enqueues `retrain(scope)` (or starts it
  in a thread in in-process mode), and redirects with `msg=retrain-queued`. "Retrain now" queues in both modes.
- The task stores its outcome lines as today. When the scope is being trained elsewhere, the outcome is the error
  "Training of these models was already running; reload later to see them." (`jobs.BUSY_TEXT`), stored as the
  outcome's error, so the page shows it as one. It sets `at = now()`. An unexpected failure of the task is stored
  the same way (its exception as the error) by `jobs.retrain` itself, in both modes, so the page never says
  "queued" after a crash it saw. When the database itself fails (no pool, or saving fails too), it is only logged.
- The settings pages' model section always shows the scope's last outcome with its time, also while a new retrain
  is queued. While `queued_at > at` (or there is no `at` yet) and `queued_at` is newer than `RETRAIN_STALE`
  (30 minutes, `queries.retrain_outcome`'s `pending`), it also shows "retrain queued at <time>; reload to see the
  outcome". Older (`stale`: lost with the broker, a killed worker, a shutdown that gave up on its thread), it shows
  "the queued retrain never reported back; try again".
- The broker is unreachable when enqueueing → `queued_at` is not kept, and the redirect uses `msg=retrain-failed`,
  shown as an error: "Couldn't queue the retrain: the job queue is unreachable." `queued_at` is committed before
  publishing (the publish can take seconds), so the failure is undone by `queries.unqueue_retrain`: it restores the
  previous `queued_at` (a row the queue created is dropped), unless another retrain was queued or an outcome saved
  meanwhile. `queue_retrain` can race a concurrent click on the same scope (with no row yet, there is
  nothing to lock), so a failed publish may restore the wrong `queued_at`; that is cosmetic (the stale rule ends
  it) and accepted.

### Deployment (`server/docker-compose.yml`)

- New `redis` service (`redis:7-alpine`, no published port, a healthcheck, no persistence: a lost queue is
  refilled by beat's next tick).
- The `decider` service is only on a network of its own, `decider`, which `worker` also joins (`worker` is on
  `default` too). `api` doesn't reach the decider: it only reads `DECIDER_MODEL` (`views.current_scorer_version`)
  and starts the scorer loop in in-process mode, which compose never uses. `docker-compose.gpu.yml` only overrides
  the decider's build, environment and GPU reservation, so it merges with the networks unchanged.
- New `worker` (`celery -A app.worker worker`, concurrency `WORKER_CONCURRENCY`, default 3, so a long scoring pass
  doesn't hold up validation or training) and `beat` (`celery -A app.worker beat`, schedule file in `/tmp`) services,
  both on the API image.
- The job settings move to a shared, non-secret env block (`x-app-env`: broker, intervals, buckets, log level,
  `DECIDER_URL`/`DECIDER_MODEL`, ...) and the secrets to another (`x-app-secrets`: `DATABASE_URL`, `GITHUB_TOKEN`,
  `SECRET_KEY`), used by `api` and `worker` only. `beat` gets only the non-secret one: importing `app.worker` (and
  so `app.main`'s `create_app()`) needs no `DATABASE_URL`. The `repos` volume moves from `api` to `worker`. `api`, `worker` and
  `beat` get `CELERY_BROKER_URL=redis://redis:6379/0`.
- `init_schema()` takes a transaction-level advisory lock, and the worker also runs it at start-up, so whichever
  process starts first creates the schema and two concurrent runs can't collide.
- The worker and beat configure the `ticket_tracker` logger like `create_app` does (`LOG_LEVEL`), without
  propagation to Celery's root handler (`worker.setup_logging`). Beat's `first_runs` are sent with
  `ignore_result=True`.

## Acceptance criteria

- **W1** With `CELERY_BROKER_URL` set, `lifespan` starts no background loop. Without it, it starts the same loops as
  before (existing lifespan tests still pass).
- **W2** `beat_schedule(settings)` has `validate`, `score` and `train` at their intervals. A 0 interval leaves the
  entry out, and `score` is left out without `DECIDER_URL`.
- **W3** Each task calls its job function with the worker's pool and settings (eager-mode tests, no Redis).
- **W4** A periodic job whose advisory lock is held elsewhere returns without running the pass.
- **W5** A `score` run whose summary has `retry` enqueues `score` again with `countdown = SCORE_RETRY_SECONDS`.
- **W6** "Retrain now" in worker mode enqueues `retrain(scope)`, stores `queued_at`, and redirects with
  `msg=retrain-queued`. With the broker unreachable, it redirects with `msg=retrain-failed` and stores nothing.
- **W7** In in-process mode, "retrain now" returns before training finishes, and the outcome is stored afterwards.
- **W8** The `retrain` job stores the outcome lines. For a busy scope it stores the "already running" error.
- **W9** The settings pages show the last outcome with its time, and "queued" while `queued_at` is newer than `at`.
- **W10** Disabling estimates in worker mode enqueues `remove_clone(project)` instead of deleting in the API, and
  redirects with `msg=disabled-clone-queued` ("Estimates disabled; the clone will be deleted by the worker, scores
  are kept."). A broker error is logged only; the scorer's sweep deletes the clone later.
- **W11** `init_schema` runs under `pg_advisory_xact_lock`, and the worker runs it on start-up.
- **W12** Compose starts `redis`, `worker` and `beat`. The `repos` volume and git/CodeGraph work are in `worker`
  only. `CELERY_BROKER_URL` and `WORKER_CONCURRENCY` are documented (compose comments, README, CLAUDE.md).
- **W13** The full server test suite passes without Redis.
- **W14** A queued retrain older than `RETRAIN_STALE` with no outcome is `stale`, not `pending`, and the page says
  it never reported back. In-process shutdown joins the job threads before closing the pool.
- **W15** At most one score retry is pending: two retry runs back to back queue one; once `retry_at` has passed,
  another can be queued.
- **W16** A task with an invalid project id logs a warning and touches nothing; JSON is the only serializer.
- **W17** Compose: the decider is reachable only from `worker`; `beat` has no secrets.

## Out of scope

- Per-project fan-out or parallel scoring across workers.
- Running the dashboard's sync-estimates cache in the worker (it stays in the request path).
- A jobs dashboard (Flower etc.); `celery inspect` is enough for now.
