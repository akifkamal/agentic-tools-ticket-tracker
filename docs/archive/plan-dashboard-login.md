# Plan: dashboard login and logout pages

Spec: `docs/prd/dashboard-login.md` (criteria L1-L7, S1-S3, A1-A4, O1-O3, D1). Earlier plans: `docs/archive/`.

Tests: server `unittest`, `cd server && python -m unittest discover -s tests -t .`. Every new test goes in
`AuthTest` (`tests/test_api.py`) or a new `LoginPageTest` (`tests/test_ui.py`) and needs no database: login, logout
and the auth redirects all happen before `db()` is used.

Server only: no client, sync API or schema change, and no new dependency (stdlib `hmac` / `hashlib` / `time`).

## Task 1: session helpers (S1, S2, S3) (done)

- `app/auth.py` (new, pure, no FastAPI): `SESSION_COOKIE = "tt_session"`, `SESSION_MAX_SECONDS = 7 * 86400`,
  `session_key(settings) -> bytes | None` (None without a password; HMAC-SHA256 over user, password and secret key),
  `make_session(key, now) -> str`, `valid_session(key, value, now) -> bool` (constant-time compare; rejects
  malformed values, a future `issued_at` beyond a small skew, and anything older than the cap), and
  `safe_next(raw) -> str` (L4).
- Tests (`tests/test_auth.py`, new): round trip, tampered signature, another password's key, expired, future,
  garbage, and `safe_next` cases.

## Task 2: dependencies (A1, A2, A3) (done)

- `main.py`: `authenticated(request, creds) -> str | None` returns `"cookie"`, `"basic"` or None, and records it on
  `request.state.auth`.
- `viewer` (HTML pages): None → `HTTPException(303, headers={"Location": "/login?next=…"})`, without
  `WWW-Authenticate`. `api_viewer` (the two JSON routes): None → today's 401 with `WWW-Authenticate: Basic`.
- `editor` builds on `authenticated`: None → 401 (no header), then the existing password and origin checks.
- Move `same_origin(request)` out of `editor` so `/login` and `/logout` can reuse it.
- Tests: update `test_dashboard_needs_login` (HTML pages → 303 to `/login?next=…`, API → 401 + header), and check
  that a page GET without auth has no `WWW-Authenticate` header. The existing `auth=("u", "p")` page tests keep
  passing unchanged, since basic auth is still accepted.

## Task 3: login and logout routes and the template (L1-L7, O1-O3) (done)

- `templates/login.html`: extends `base.html`, a `login` crumb, a form with `field` macros, and the flash or error
  shown via `flash`. `base.html`: hide the nav links on the login page (a block), and add the logout form when
  `request.state.auth == "cookie"`.
- Routes: `GET /login` (L1, L6, L7), `POST /login` (L2-L5; `form()` parses the body), `POST /logout` (O1). Add
  `"logged-out"` to `FLASH`. The `Secure` flag comes from `request.url.scheme`.
- Tests: L1-L7 and O1-O3 as written in the PRD, plus `test_ui`'s table caption and inline-style checks still pass
  for the new page (it has no data table; add it to the inline-style scan).

## Task 4: docs (D1) (done)

- README, `CLAUDE.md` (editor/settings line, plus a short "Dashboard login" bullet), `docs/prd/issue-estimates.md`
  criterion wording, and `server/docker-compose.yml` comments if any mention basic auth.

## Risks

- **Brute force.** There's no rate limiting, just as basic auth has none today. A long random `DASHBOARD_PASSWORD`
  (as the README already advises) is the mitigation. A per-IP limiter could follow later.
- **Stateless cookies can't be revoked one at a time.** Logout deletes the cookie in that browser, but a copied
  value stays valid until the 7-day cap or a password / `SECRET_KEY` change. That's accepted for one shared account.
- **Browsers that already cached basic credentials** keep sending them until restart, so logout won't seem to work in
  those browsers right after deploy (the pages accept basic auth). Once they restart, pages never ask for basic auth
  again (A1), so it doesn't come back.
- **The 7-day absolute cap (S2)** goes slightly beyond "browser session". It's there because session-restoring
  browsers can keep "session" cookies for weeks. Drop it if you'd rather not have it.
