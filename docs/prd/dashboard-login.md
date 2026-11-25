# PRD: Dashboard login and logout pages

Status: L/S/A/O/D shipped (plan in `docs/archive/plan-dashboard-login.md`, 2026-11-24); R (login throttling) shipped, plan in
`docs/archive/plan-login-throttle.md`.

## Problem

The dashboard is protected by HTTP basic auth (`viewer` / `editor` in `server/app/main.py`, one account from
`DASHBOARD_USER` / `DASHBOARD_PASSWORD`). The browser shows its own credentials dialog, which doesn't look like the
rest of the dashboard. It caches the credentials until the browser closes, so there's no way to log out, and it
resends them on cross-site posts (hence the `Origin` check on settings writes).

## Decisions (user, 2026-11-24)

- **Session cookie for dashboard pages, basic auth kept for the JSON API.** A `/login` form sets a signed cookie and
  `/logout` clears it. `/api/v1/summary` and `/api/v1/estimates` keep accepting basic auth, so scripts and `curl -u`
  keep working. There's still only one account (`DASHBOARD_USER` / `DASHBOARD_PASSWORD`), so no user table.
- **Browser-session lifetime.** The cookie has no `Max-Age` / `Expires`, so it goes away when the browser closes.

## Requirements and acceptance criteria

### L. Login

- **L1 Login page.** `GET /login` renders a form in the dashboard's look (`base.html`, terminal style) with user,
  password and a hidden `next`. It uses `_macros.field` (labels, `aria-invalid` on error), has no topbar nav links,
  and the inputs carry `autocomplete="username"` / `"current-password"`. *Test:* 200, both fields and labels present.
- **L2 Successful login.** `POST /login` with the right credentials (compared with `hmac.compare_digest`, like
  today) sets the session cookie and 303-redirects to `next`. *Test:* the response has `Set-Cookie: tt_session=…;
  HttpOnly; SameSite=Lax; Path=/` and no `Max-Age` / `Expires`; following the redirect with the cookie gets 200 on `/`.
- **L3 Failed login.** Wrong user or password re-renders the form with status 401, a single generic error ("wrong
  user or password"), the user name kept and the password emptied, and no cookie. *Test:* status 401, no
  `Set-Cookie`, error text present.
- **L4 Safe `next`.** `next` is used only when it is a local path: it starts with `/`, not `//` or `/\`, and has no
  scheme or host. Anything else goes to `/`. *Test:* `next=https://evil.example`, `//evil.example` and `/\evil.example`
  all redirect to `/`; `next=/trends?project=1` is kept.
- **L5 Login CSRF.** `POST /login` needs a same-origin `Origin` (or `Referer`), checked like `editor`; otherwise 403.
- **L6 No password configured.** Without `DASHBOARD_PASSWORD`, `GET` and `POST /login` redirect to `/`, and the
  topbar shows neither login nor logout.
- **L7 Already logged in.** `GET /login` with a valid cookie redirects to `next` (default `/`).

Implementation notes: L7 is cookie-only, so `GET /login` with just basic credentials still shows the form. The user
input also has `autocapitalize="none"` and `spellcheck="false"`.

### S. Session cookie

- **S1 Signed, stateless.** The value is `<issued_at>.<HMAC-SHA256>`, signed with a key derived from
  `DASHBOARD_USER`, `DASHBOARD_PASSWORD` and `SECRET_KEY` (when set). Changing the password or the secret key
  invalidates every session. A tampered or malformed value counts as logged out. *Test:* a modified signature and a
  cookie made under another password are both rejected.
- **S2 Absolute cap.** A cookie whose `issued_at` is more than 7 days old (`SESSION_MAX_SECONDS`) is rejected, even if
  the browser kept it (session restore). *Test:* a cookie signed with an `issued_at` 8 days ago redirects to login.
- **S3 Flags.** `HttpOnly`, `SameSite=Lax`, `Path=/`, and `Secure` when the request's scheme is `https` (which
  respects `FORWARDED_ALLOW_IPS` behind a proxy).

### A. Access rules

- **A1 HTML pages.** Every page behind `viewer` (dashboard, trends, ticket, estimates, settings pages) accepts a valid
  session cookie or valid basic credentials. With neither, a GET is 303-redirected to `/login?next=<path+query>`, with
  no `WWW-Authenticate` header, so the browser never shows its own dialog or caches basic credentials.
- **A2 JSON API.** `/api/v1/summary` and `/api/v1/estimates` accept basic auth or the cookie. Without either they stay
  `401` with `WWW-Authenticate: Basic`, as today.
- **A3 Settings writes.** `editor` accepts the cookie or basic auth, and keeps the same-origin check and the
  "read-only without `DASHBOARD_PASSWORD`" 403. An unauthenticated POST is still 401 (no redirect: the form would be
  lost anyway).
- **A4 Sync.** `/api/v1/sync` (bearer API keys) is unchanged.

### O. Logout

- **O1 Logout.** `POST /logout` (same-origin check, like `editor`) clears the cookie (`Max-Age=0`) and 303-redirects
  to `/login?msg=logged-out`, which shows "Logged out." through `FLASH`. *Test:* after logout the client has no
  cookie and `/` redirects to login.
- **O2 Topbar.** While logged in with the cookie, the topbar shows a `logout` button (a POST form styled like the
  `theme` button) after the nav links. It isn't shown for basic-auth requests or when no password is set.
- **O3 GET /logout** isn't routed (405), so a link or image on another site can't log a user out.

### D. Docs

- **D1** README (`DASHBOARD_USER` / `DASHBOARD_PASSWORD` row, the settings note, the deployment section), the
  `CLAUDE.md` editor description and `docs/prd/issue-estimates.md`'s "basic-auth login" criterion describe the cookie
  login, and say that basic auth still works for the JSON API.

### R. Slowing down failed logins (user, 2026-11-24)

Decisions: failed logins are **throttled per IP with an exponential delay** rather than blocked (option 3 of the
brute-force alternatives: a mistyping teammate, or one sharing an IP with an attacker, is slowed, never locked out
for long). Counts are kept in **Postgres**, so they survive restarts and are shared by API replicas.

- **R1 What counts.** A failed attempt is a `POST /login` with wrong credentials, or a request carrying a well-formed
  `Authorization: Basic` header with wrong credentials (any route behind `viewer`, `api_viewer` or `editor`), so the
  JSON API can't be used to get round the form. Missing credentials, malformed headers (`basic_creds()` treats them as
  absent) and bad cookies don't count.
- **R2 Delay.** After the IP's `f`-th failure, its next attempt is allowed `delay(f)` seconds later:
  0 for `f < LOGIN_FREE_FAILURES` (3), else `min(2 ** (f - 3), LOGIN_MAX_DELAY_SECONDS)` (300): 1 s, 2 s, 4 s … 256 s,
  then 300 s. Stored as `next_at = now() + delay(f)`. *Test:* `delay()` table; after 3 failures an immediate attempt
  is throttled, and one after `next_at` (shifted in SQL) is checked.
- **R3 Throttled attempts.** An attempt before `next_at` is refused **without checking the credentials**, right or
  wrong, and doesn't count as a failure or move `next_at`: `POST /login` re-renders the form with 429 and "too many
  failed logins; try again in N seconds" (minutes when ≥ 120 s), basic-auth requests get 429 with `Retry-After`
  (seconds, rounded up). *Test:* after 3 failures the right password gets 429 and the count is unchanged.
- **R4 Reset.** A successful form login or basic-auth check deletes the IP's row; so does a gap of
  `LOGIN_FORGET_SECONDS` (900) since the last failure (the next failure counts as the first). *Test:* 4 failures, a
  success → the next attempt isn't throttled; 4 failures, `last_at` shifted 16 min back, a failure → count 1.
- **R5 Cookies unaffected.** A request with a valid session cookie is never throttled, and the cookie check doesn't
  touch the table.
- **R6 Client IP.** `client_ip(request.client)`: uvicorn's `--proxy-headers` with `FORWARDED_ALLOW_IPS` already turns
  `X-Forwarded-For` into the real client behind the TLS proxy. The key is normalised: an IPv6 address counts as its
  /64 (one host controls all of it), an IPv4-mapped one as its IPv4 address, and anything that isn't an address (a
  forged header through an over-trusting `FORWARDED_ALLOW_IPS`) shares the key `invalid`, so it can't pick a fresh
  key per request. No client → `unknown`. *Test:* `test_client_ip_is_normalized`.
- **R7 Concurrency.** The guard's transaction first takes a per-IP advisory lock (`lock_login_ip`), held until the
  outcome is stored, so a parallel burst gets one credential check per allowed slot, not one per connection.
  The failure update is one atomic upsert. Forgotten rows are swept in the failure transaction with `FOR UPDATE
  SKIP LOCKED`, so two sweeps can't deadlock. *Test:* 10 parallel attempts at an IP whose wait just ended → 1 check.
- **R8 Database.** Without `DATABASE_URL` (no pool) there's no throttling. If the check or the update fails, the
  credential attempt is refused with 503 (fail closed); cookie requests are unaffected.
- **R9 Logging.** One warning on `ticket_tracker.auth` when an IP reaches the cap (`delay = 300`), with the IP only
  (never the user name or password).
- **R10 Docs.** README deployment notes (behaviour, shared-IP / `FORWARDED_ALLOW_IPS` note, clearing by hand with
  `DELETE FROM login_failures WHERE ip = '…'`), CLAUDE.md's "Dashboard login" bullet.

## Out of scope

- Several accounts, roles, per-user `set_by` attribution, password reset.
- Server-side session storage or revoking one stolen cookie (rotate `DASHBOARD_PASSWORD` or `SECRET_KEY` instead).
- Hard IP blocks, account lockout, CAPTCHAs, an admin page to list or clear throttled IPs (delete the row instead).
