# Plan: background jobs in a Celery worker

Spec: `docs/prd/worker-jobs.md` (criteria W1-W13). Earlier plans: `docs/archive/`.

Tests: server `unittest`. DB tests need a throwaway Postgres:
`docker run -d --rm --name tt-test-db -p 55432:5432 -e POSTGRES_PASSWORD=test postgres:16`, then
`cd server && TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/postgres .venv/Scripts/python -m unittest discover -s tests -t .`
Celery tests run eagerly (`task_always_eager`) or mock `apply_async`/`delay`; no Redis is needed.

Server only: no client or sync API change. Schema: one added column (`retrain_outcomes.queued_at`).

## Task 1: config + dependencies (done)

- `requirements.txt`: `celery[redis]>=5.4`.
- `config.py`: `broker_url: str | None` (`CELERY_BROKER_URL`), `worker_concurrency: int = 3` (only read by compose,
  so it's documented and not stored), and a `worker_mode` property (`bool(broker_url)`).
- Tests (`test_config.py`): parsed from the env, default None.

## Task 2: shared job functions (`app/jobs.py`) (W4, W8) (done)

- `job_lock(conn, name) -> Iterator[bool]`: a session `pg_try_advisory_lock(JOB_LOCK, crc32(name))`, released on
  exit (same shape as `trainer.scope_lock`; consider moving both onto one helper).
- `validate(pool, registry, settings)`: one `validate_due` + `collect_pr_signals` (bodies taken from
  `run_validator`'s loop, each in its own try/log), with its own `httpx.AsyncClient` (sync callers use
  `asyncio.run`).
- `score(pool, registry, settings) -> dict`: `score_due` with the clients `run_scorer` builds; returns the summary.
- `train(pool, settings, stop=None)`: `train_pass` + the counts log line from `run_trainer`.
- `retrain(pool, settings, project_id)`: moved from `main.retrain`; busy → `save_retrain_outcome(..., error=BUSY_TEXT)`.
- `remove_clone(settings, project_id)`.
- Each periodic job returns `None` (logged "<job>: skipped, already running") when `job_lock` isn't taken.
- `run_validator`, `run_scorer`, `run_trainer` loops call these (in-process mode keeps its behavior and tests).
- Tests (`test_jobs.py`, DB): lock held by a second connection → skipped; retrain stores outcome; busy scope →
  error outcome. Existing loop tests stay green.

## Task 3: schema + queries (W9, W11) (done)

- `schema.sql`: `ALTER TABLE retrain_outcomes ADD COLUMN IF NOT EXISTS queued_at timestamptz`, and allow
  `at` to be NULL. A queued row with no outcome yet has `at` NULL; use `DROP NOT NULL`, which is idempotent.
- `queries.py`: `queue_retrain(conn, project_id)` (upsert `queued_at = now()`), `retrain_outcome` also returns
  `queued_at` and a `pending` flag (`queued_at IS NOT NULL AND (at IS NULL OR queued_at > at)`).
- `db.init_schema`: run `SCHEMA` in a transaction after `SELECT pg_advisory_xact_lock(<SCHEMA_LOCK>)`.
- Tests: `test_schema.py` (idempotent re-run, two concurrent `init_schema` calls both succeed), queries.

## Task 4: Celery app (`app/worker.py`) (W2, W3, W5, W11) (done)

- `make_celery(settings) -> Celery`: broker and backend = `broker_url`, `task_acks_late=False`,
  `worker_prefetch_multiplier=1`, `task_ignore_result=True` on the passes, and `beat_schedule=beat_schedule(settings)`.
- `beat_schedule(settings)`: pure; entries per the PRD table. `train` runs with `START_DELAY_SECONDS` handled by a
  one-off `apply_async(countdown=...)` at `worker_ready`, or by simply relying on the first interval tick. Pick the
  latter unless the test shows a gap.
- Per-process state: a `_state()` that lazily builds `Settings.from_env()`, `make_pool` (opened), and
  `default_registry`. `worker_process_init` resets it after fork. `worker_init` runs `configure_logging` +
  `init_schema`.
- Tasks: `validate`, `score` (on `summary["retry"]`, `score.apply_async(countdown=settings.score_retry)`), `train`,
  `retrain(project_id)`, `remove_clone(project_id)`. Each is a thin wrapper over `jobs.*`.
- `celery = make_celery(Settings.from_env())` at module level for `celery -A app.worker`.
- Tests (`test_worker.py`): schedule entries / off switches; eager tasks call `jobs.*` with mocks; retry enqueues
  with countdown; module import without `CELERY_BROKER_URL` doesn't fail.

## Task 5: API side (W1, W6, W7, W9, W10) (done)

- `main.lifespan`: start loops only when `not settings.worker_mode`.
- A small `dispatch` seam in `create_app`: `dispatch(name, *args)` runs `worker.<task>.delay(*args)` in worker mode,
  otherwise `jobs.<name>` in a daemon thread (pool from the app). Tests patch it.
- Retrain routes: `queue_retrain` + commit, then dispatch. On a broker error (`kombu.exceptions.OperationalError`),
  delete or roll back `queued_at` and redirect `msg=retrain-failed`. Otherwise redirect `msg=retrain-queued`.
  Drop `msg=retrained`/`retrain-running` flashes. `FLASH` gains the two new texts.
- `_models.html`: the last outcome line with its time, or "retrain queued at …; reload to see the outcome" while
  pending (pass `retrain_outcome` into both settings views).
- `set_estimates` disable: worker mode → dispatch `remove_clone`, `done(project_id, "disabled-clone-queued")`. In-process mode
  keeps the synchronous delete and `disabled-clone-kept`.
- Tests: update `test_engine_models.py` retrain tests (queued redirect, pending text, outcome shown, failure path,
  in-process run stores outcome); lifespan with `broker_url` starts no loop; disable enqueues `remove_clone`.
  `test_ui.py` contrast/caption checks still pass.

## Task 6: deployment + docs (W12, W13) (done)

- `docker-compose.yml`: `x-app-env` anchor for the shared env, the `redis` service with a healthcheck, `worker` and
  `beat` services (same build, `depends_on` db + redis healthy), the `repos` volume on `worker` only,
  `CELERY_BROKER_URL` on all three, and `WORKER_CONCURRENCY`. The GPU override is unchanged (the decider is
  separate). The header comment explains the services.
- `Dockerfile`: unchanged image; the `CMD` stays uvicorn, and the compose `command` overrides it for worker/beat.
- `CLAUDE.md`: a "Background jobs" bullet (modes, `app/jobs.py`, `app/worker.py`, the job locks, retrain queued
  flow). Update the stage 1/3 bullets that say "loop starts when…" / "retrain now … redirects with msg=retrained".
- `README.md` server section: the new services and env vars. Check `gotchas.md` / `recipes.md` for server-run
  instructions that change.
- Mark the PRD shipped.

## Task 7: review fixes (W14-W17) (done)

- `jobs.retrain` stores an unexpected failure itself (both modes); the worker task logs a `_state()` failure.
- `queries.RETRAIN_STALE` / `retrain_outcome()`'s `stale`; `_models.html` shows it and keeps the last outcome
  while queued; in-process job threads are joined at shutdown (`JOB_JOIN_SECONDS`).
- `job_state` + `queries.claim_retry()`: one pending score retry; `visibility_timeout` 12 h.
- Task argument checks (`jobs.valid_project_id`, `repos.remove`); JSON-only serializers; `first_runs` with
  `ignore_result=True` and beat logging (`setup_logging`).
- `_pass_lock_async` via `_settle()` (survives repeated cancels); `set_estimates` without the `db` dependency.
- Compose: `decider` network (decider + worker only), `x-app-env` / `x-app-secrets` (beat: no secrets).

## Risks

- **Long passes vs. Redis visibility timeout**: avoided by acking on receipt. A killed worker loses the pass, and
  the next tick redoes it. Accepted.
- **Prefork + psycopg pool**: the pool must be built after fork (`worker_process_init`), never at import.
- **Async code in sync tasks**: `asyncio.run` per task. `httpx` clients are created inside it, never shared across
  runs.
- **Schema race** between API and worker start: handled by the advisory lock in `init_schema`.
- **Two execution paths** (worker vs. in-process): kept thin by both calling `jobs.*`. Tests cover both dispatch
  branches.
- **Windows dev**: Celery's prefork pool doesn't work on Windows. Local runs use in-process mode, or
  `celery worker --pool solo`. Documented.
