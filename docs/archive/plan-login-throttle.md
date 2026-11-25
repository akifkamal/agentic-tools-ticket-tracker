# Plan: slow down failed logins (exponential delay per IP)

Spec: `docs/prd/dashboard-login.md`, section R (R1-R10). The login itself: `docs/archive/plan-dashboard-login.md`.

Tests: `cd server && python -m unittest discover -s tests -t .`. DB tests need
`TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/postgres`. Throttling needs the database, so its route
tests go in a new DB-gated `LoginThrottleTest` (`tests/test_api.py`, on `DatabaseCase`). Time-based tests shift
`next_at` / `last_at` in SQL rather than sleeping.

Server only. Schema: one new table. No new dependency.

## Task 1: delay function, schema, queries (R2, R4, R7) (done)

- `auth.py` (pure):
  - constants `LOGIN_FREE_FAILURES = 3`, `LOGIN_MAX_DELAY_SECONDS = 300`, `LOGIN_FORGET_SECONDS = 900`
  - `login_delay(failures) -> int`
  - `client_ip(request_client) -> str` (R6)
  - `wait_text(seconds) -> str` ("N seconds", or minutes when >= 120)
- `schema.sql`: `login_failures (ip TEXT PRIMARY KEY, failures INT NOT NULL, last_at TIMESTAMPTZ NOT NULL,
  next_at TIMESTAMPTZ NOT NULL)`.
- `queries.py`:
  - `login_wait(conn, ip) -> int | None`: seconds until the IP may try again, or None. A row older than the forget
    window counts as none.
  - `record_login_failure(conn, ip) -> tuple[int, int]`: one upsert, which
    1. restarts at 1 when `last_at` is past the forget window,
    2. otherwise adds 1,
    3. sets `last_at = now()` and `next_at = now() + delay`, with the delay computed in SQL from the same constants
       (passed as parameters),

    then deletes forgotten rows. Returns (the new count, the delay in seconds).
  - `clear_login_failures(conn, ip)`.
- Tests:
  - `test_auth.py`: the `login_delay` table (0, 0, 1, 2, 4 … 256, 300, 300), `wait_text`, `client_ip(None)`.
  - `test_queries.py` (DB): counting and `next_at`, the forget window resets the count, clear, cleanup, and 10
    parallel failures giving a count of 10.

## Task 2: wiring into auth (R1, R3, R5, R8, R9) (done)

- `main.py`: one `login_guard` helper, shared by `authenticated()` (basic auth) and `POST /login`, run on a
  short-lived pooled connection:
  - Before checking credentials: if `login_wait` > 0, the form re-renders with 429 and `wait_text`; basic auth gets
    `HTTPException(429, headers={"Retry-After": str(seconds)})`.
  - After a wrong attempt: `record_login_failure`, plus a warning the first time the delay reaches the cap (R9).
  - After a right one: `clear_login_failures`.
  - No pool: skip all of this. A database error: 503 (R8).
  - The cookie path runs first and never calls the guard (R5).
- `authenticated()` is sync, so it runs in the threadpool and blocking DB calls there are fine. `POST /login` is
  async, so it calls the guard through `asyncio.to_thread`.
- Tests: `LoginThrottleTest` (DB):
  - form and basic failures mixed (R1)
  - the right password refused with 429 while throttled, count unchanged (R3)
  - `Retry-After` present
  - allowed again after `next_at` is shifted into the past
  - success resets the count (R4)
  - a cookie still works while the IP is throttled (R5)
  - the cap warning is logged once (R9)
  - a pool whose `connection()` raises gives 503 (R8)

  The no-DB `AuthTest` / `LoginTest` keep passing unchanged (no pool means no throttling).

## Task 3: docs (R10) (done)

- README deployment note, CLAUDE.md "Dashboard login" bullet, PRD status.

## Risks

- **Shared IPs.** An attacker behind the same NAT as the team pushes that IP's delay up to 5 minutes between form
  login attempts. That slows teammates who aren't logged in yet, but never blocks them. Existing cookie sessions
  are untouched (R5).
- **A misconfigured `FORWARDED_ALLOW_IPS`** makes every request look like it comes from the proxy, so everyone
  shares one delay. The compose default trusts the private ranges, and the README will say so.
- **Distributed guessing** from many IPs isn't stopped by a per-IP limit. A long random password stays the main
  defence (the strong-password check, option 2, could follow).
- **Bursts.** Parallel guesses that pass the check at the same moment are all evaluated (R7). Each one counts, so
  the burst only buys the attacker a few extra guesses once, while pushing the delay to the cap.
