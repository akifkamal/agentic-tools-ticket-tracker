"""API tests. The database tests need a Postgres at TEST_DATABASE_URL; each run works in its own schema,
which is dropped afterwards, so a shared database is left as it was."""
import asyncio
import json
import os
import re
import shutil
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from urllib.parse import urlencode
from unittest import mock

import httpx
import psycopg
from fastapi.testclient import TestClient
from kombu.exceptions import OperationalError
from psycopg.conninfo import make_conninfo

from app import queries, views
from app.auth import SESSION_COOKIE, make_session, session_key
from app.config import Settings, key_hash, key_id
from app.main import create_app
from app.providers import Registry
from app.providers.github import GitHub
from app.secrets import decrypt, encrypt
from app.validator import validate_due
from tests import drop_app_log_handler

TEST_DB = os.environ.get("TEST_DATABASE_URL")
KEY = {"Authorization": "Bearer k1"}
SAME_ORIGIN = {"Origin": "http://testserver"}
RAW_TOKEN = "ghp_" + "S3cretTokenValue0123456789abcdWXYZ"
SETTINGS_ACTIONS = ("estimates", "token", "token/delete", "budget", "retrain")
TICKET_ACTIONS = ("effort", "budget", "budget/clear", "slices/reassign", "slices/wasted")
CREDENTIAL_WRITES = ("/settings/credentials", "/settings/credentials/0123456789abcdef/revoke")
WRITE_PATHS = (tuple(f"/projects/1/settings/{a}" for a in SETTINGS_ACTIONS) + ("/settings", "/settings/retrain")
               + tuple(f"/tickets/1/{a}" for a in TICKET_ACTIONS) + CREDENTIAL_WRITES)
PAGES = ("/", "/trends", "/projects/1/settings", "/projects/1/estimates", "/settings", "/settings/credentials",
         "/tickets/1")


def body(client_id, usage=(), sessions=()):
    return {"client": {"client_id": client_id, "user": "dev", "host": "laptop"},
            "sessions": list(sessions), "usage": list(usage)}


def session(sid, ticket, remote="https://github.com/acme/widgets.git", cwd="/work/widgets"):
    return {"session_id": sid, "agent": "claude", "ticket": ticket, "model": "claude-opus-5-5", "cwd": cwd,
            "repo_remote": remote, "parent_id": None, "started_at": "2026-11-18T10:00:00+00:00",
            "last_seen_at": "2026-11-18T10:05:00+00:00", "ended_at": None, "turns": 2}


def usage(uid, sid, ticket, cost=0.5, model="claude-opus-5-5", tokens=1000):
    return {"usage_id": uid, "session_id": sid, "agent": "claude", "ticket": ticket, "model": model,
            "input_tokens": tokens, "output_tokens": tokens, "cache_read_tokens": 0, "cache_write_tokens": 0,
            "reasoning_tokens": 0, "cost_usd": cost, "cost_source": "pricing" if cost is not None else None,
            "is_subagent": 0, "recorded_at": "2026-11-18T10:01:00+00:00"}


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(api_keys={"k1": "alice"}, dashboard_user="u", dashboard_password="p")
        self.client = TestClient(create_app(self.settings))  # no lifespan: these requests must be refused before any database use

    def test_sync_needs_a_valid_key(self):
        payload = body(str(uuid.uuid4()))
        self.assertEqual(self.client.post("/api/v1/sync", json=payload).status_code, 401)
        self.assertEqual(self.client.post("/api/v1/sync", json=payload,
                                          headers={"Authorization": "Bearer nope"}).status_code, 401)

    def test_dashboard_needs_login(self):
        # A1: pages redirect to the login form, without a basic-auth challenge.
        for path in PAGES:
            for auth in (None, ("u", "wrong")):
                resp = self.client.get(path, auth=auth, follow_redirects=False)
                self.assertEqual(resp.status_code, 303, path)
                self.assertEqual(resp.headers["location"], "/login?" + urlencode({"next": path}), path)
                self.assertNotIn("www-authenticate", resp.headers, path)
        resp = self.client.get("/trends", params={"project": "1"}, follow_redirects=False)
        self.assertEqual(resp.headers["location"], "/login?next=%2Ftrends%3Fproject%3D1")
        # A2: the JSON API keeps its 401 and challenge.
        for path, params in (("/api/v1/summary", {}), ("/api/v1/estimates", {"repo": "acme/widgets"})):
            for auth in (None, ("u", "wrong")):
                resp = self.client.get(path, params=params, auth=auth)
                self.assertEqual(resp.status_code, 401, path)
                self.assertEqual(resp.headers["www-authenticate"], 'Basic realm="ticket-tracker"')

    def test_session_cookie_logs_in(self):
        key = session_key(self.settings)
        self.client.cookies.set(SESSION_COOKIE, make_session(key, time.time()))
        # Past viewer and editor; then only the missing database stops the request.
        self.assertEqual(self.client.get("/", follow_redirects=False).status_code, 503)
        self.assertEqual(self.client.get("/api/v1/summary").status_code, 503)
        self.assertEqual(self.client.post("/tickets/1/effort", headers=SAME_ORIGIN).status_code, 503)
        self.assertEqual(self.client.post("/tickets/1/effort", headers={"Origin": "https://evil.example"}).status_code,
                         403)

    def test_malformed_basic_header_is_ignored(self):
        # FastAPI's HTTPBasic 401s on a malformed header even with auto_error=False; that must not bring back the
        # browser's dialog over a valid cookie (A1).
        bad = ({"Authorization": "Basic !!!"}, {"Authorization": "Basic dTpww6Q="}, {"Authorization": "Basic dXA="})
        for headers in bad:
            resp = self.client.get("/", headers=headers, follow_redirects=False)
            self.assertEqual(resp.status_code, 303, headers)
            self.assertEqual(self.client.get("/api/v1/summary", headers=headers).status_code, 401, headers)
        self.client.cookies.set(SESSION_COOKIE, make_session(session_key(self.settings), time.time()))
        for headers in bad:
            self.assertEqual(self.client.get("/", headers=headers, follow_redirects=False).status_code, 503, headers)

    def test_bad_session_cookies_redirect(self):
        key = session_key(self.settings)
        good = make_session(key, time.time())
        for value in (good[:-1] + ("0" if good[-1] != "0" else "1"), make_session(key, time.time() - 8 * 86400),
                      make_session(session_key(Settings(dashboard_user="u", dashboard_password="other")), time.time()),
                      "garbage"):
            self.client.cookies.set(SESSION_COOKIE, value)
            self.assertEqual(self.client.get("/", follow_redirects=False).status_code, 303, value)
            self.assertEqual(self.client.get("/api/v1/summary").status_code, 401, value)
            self.assertEqual(self.client.post("/tickets/1/effort", headers=SAME_ORIGIN).status_code, 401, value)

    def test_settings_writes_need_login(self):
        self.assertEqual(self.client.get("/settings", follow_redirects=False).status_code, 303)
        for path in WRITE_PATHS:
            for auth in (None, ("u", "wrong")):
                resp = self.client.post(path, headers=SAME_ORIGIN, auth=auth)
                self.assertEqual(resp.status_code, 401, path)
                self.assertNotIn("www-authenticate", resp.headers, path)

    def test_settings_writes_reject_other_origins(self):
        path = "/projects/1/settings/estimates"
        for write in WRITE_PATHS:
            for headers in ({}, {"Origin": "https://evil.example"}, {"Referer": "https://evil.example/x"},
                            {"Origin": "https://testserver"}, {"Origin": "null"},
                            {"Origin": "https://evil.example", "Referer": "http://testserver/projects/1/settings"}):
                resp = self.client.post(write, data={"enabled": "1"}, headers=headers, auth=("u", "p"))
                self.assertEqual(resp.status_code, 403, (write, headers))
        # Same origin gets past the editor check (and then fails only because there is no database).
        resp = self.client.post(path, data={"enabled": "1"}, auth=("u", "p"),
                                headers={"Referer": "http://testserver/projects/1/settings"})
        self.assertEqual(resp.status_code, 503)

    def test_settings_writes_need_a_password(self):
        client = TestClient(create_app(Settings(api_keys={"k1": "alice"})))
        for path in WRITE_PATHS:
            self.assertEqual(client.post(path, headers=SAME_ORIGIN).status_code, 403)


class LoginTest(unittest.TestCase):
    """The login and logout routes (docs/prd/dashboard-login.md L1-L7, O1-O3, S3); no database needed."""

    def setUp(self):
        self.settings = Settings(api_keys={"k1": "alice"}, dashboard_user="u", dashboard_password="p")
        self.client = TestClient(create_app(self.settings))

    def login(self, client=None, headers=None, **data):
        data = {"user": "u", "password": "p", **data}
        return (client or self.client).post("/login", data=data, headers=SAME_ORIGIN if headers is None else headers,
                                            follow_redirects=False)

    def test_login_page(self):
        # L1
        resp = self.client.get("/login", params={"next": "/trends"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn('name="user"', resp.text)
        self.assertIn('name="password"', resp.text)
        self.assertRegex(resp.text, r'<input type="hidden" name="next" value="/trends">')
        self.assertNotIn("set-cookie", resp.headers)

    def test_successful_login(self):
        # L2, S3: a browser-session cookie, then the redirect to `next`.
        resp = self.login(next="/trends?project=1")
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], "/trends?project=1")
        cookie = resp.headers["set-cookie"]
        self.assertTrue(cookie.startswith(f"{SESSION_COOKIE}="), cookie)
        parts = [p.strip().lower() for p in cookie.split(";")]
        for flag in ("httponly", "samesite=lax", "path=/"):
            self.assertIn(flag, parts)
        for flag in ("max-age", "expires", "secure"):
            self.assertFalse(any(p.startswith(flag) for p in parts), cookie)
        value = self.client.cookies.get(SESSION_COOKIE)
        self.assertTrue(value)
        # The cookie gets past viewer: only the missing database stops the page.
        self.assertEqual(self.client.get("/", follow_redirects=False).status_code, 503)

    def test_secure_flag_over_https(self):
        # S3
        client = TestClient(create_app(self.settings), base_url="https://testserver")
        resp = self.login(client, headers={"Origin": "https://testserver"})
        self.assertEqual(resp.status_code, 303)
        self.assertIn("secure", [p.strip().lower() for p in resp.headers["set-cookie"].split(";")])

    def test_failed_login(self):
        # L3: one generic error, the user name kept, the password emptied, no cookie.
        for user, password in (("u", "wrong"), ("nope", "p"), ("", ""), ("nope", "wrong")):
            resp = self.login(user=user, password=password, next="/trends")
            self.assertEqual(resp.status_code, 401, (user, password))
            self.assertNotIn("set-cookie", resp.headers)
            self.assertIn("wrong user or password", resp.text)
            self.assertRegex(resp.text, rf'<input name="user" value="{user}"')
            self.assertRegex(resp.text, r'<input name="password" value=""')
            self.assertNotIn('value="wrong"', resp.text)
            self.assertRegex(resp.text, r'<input type="hidden" name="next" value="/trends">')
            self.assertNotIn(SESSION_COOKIE, self.client.cookies)
        self.assertEqual(self.client.get("/", follow_redirects=False).status_code, 303)

    def test_safe_next(self):
        # L4
        for raw in ("https://evil.example", "//evil.example", "/\\evil.example", "", "trends"):
            self.assertEqual(self.login(client=TestClient(create_app(self.settings)), next=raw).headers["location"],
                             "/", raw)
        self.assertEqual(self.login(next="/trends?project=1").headers["location"], "/trends?project=1")
        self.assertEqual(self.client.get("/login", params={"next": "//evil.example"},
                                         follow_redirects=False).headers["location"], "/")

    def test_login_needs_same_origin(self):
        # L5
        for headers in ({}, {"Origin": "https://evil.example"}, {"Origin": "null"},
                        {"Referer": "https://evil.example/login"}):
            resp = self.login(headers=headers)
            self.assertEqual(resp.status_code, 403, headers)
            self.assertNotIn("set-cookie", resp.headers)
        self.assertEqual(self.login(headers={"Referer": "http://testserver/login?next=/"}).status_code, 303)

    def test_no_password_configured(self):
        # L6
        client = TestClient(create_app(Settings(api_keys={"k1": "alice"})))
        for resp in (client.get("/login", follow_redirects=False), self.login(client)):
            self.assertEqual(resp.status_code, 303)
            self.assertEqual(resp.headers["location"], "/")
            self.assertNotIn("set-cookie", resp.headers)

    def test_already_logged_in(self):
        # L7
        self.client.cookies.set(SESSION_COOKIE, make_session(session_key(self.settings), time.time()))
        for params, target in (({}, "/"), ({"next": "/trends"}, "/trends"), ({"next": "https://evil.example"}, "/")):
            resp = self.client.get("/login", params=params, follow_redirects=False)
            self.assertEqual(resp.status_code, 303)
            self.assertEqual(resp.headers["location"], target)
        # Basic auth alone doesn't skip the form: that's not a cookie login.
        fresh = TestClient(create_app(self.settings))
        self.assertEqual(fresh.get("/login", auth=("u", "p"), follow_redirects=False).status_code, 200)

    def test_logout(self):
        # O1, and the whole flow.
        self.assertEqual(self.login().status_code, 303)
        self.assertEqual(self.client.get("/login", follow_redirects=False).status_code, 303)
        resp = self.client.post("/logout", headers=SAME_ORIGIN, follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], "/login?msg=logged-out")
        cookie = resp.headers["set-cookie"].lower()
        self.assertTrue(cookie.startswith(f"{SESSION_COOKIE}="), cookie)
        self.assertIn("max-age=0", cookie)
        self.assertIn("path=/", cookie)
        self.assertNotIn(SESSION_COOKIE, self.client.cookies)
        resp = self.client.get("/", follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], "/login?next=%2F")
        page = self.client.get("/login", params={"msg": "logged-out"})
        self.assertEqual(page.status_code, 200)
        self.assertIn("Logged out.", page.text)
        main = self.client.get("/login", params={"msg": "<script>"}).text.split("<main>")[1].split("</main>")[0]
        self.assertNotIn("script", main)  # only fixed FLASH texts are shown

    def test_logout_needs_same_origin(self):
        self.login()
        for headers in ({}, {"Origin": "https://evil.example"}):
            self.assertEqual(self.client.post("/logout", headers=headers, follow_redirects=False).status_code, 403)
        self.assertIn(SESSION_COOKIE, self.client.cookies)

    def test_no_get_logout(self):
        # O3
        self.login()
        self.assertEqual(self.client.get("/logout", follow_redirects=False).status_code, 405)
        self.assertIn(SESSION_COOKIE, self.client.cookies)


class DatabaseCase(unittest.TestCase):
    """A fresh schema and app per test; subclasses add the tests."""

    def settings(self, url):
        return Settings(database_url=url, api_keys={"k1": "alice"}, validate_interval=0, train_check_seconds=0)

    def setUp(self):
        self.schema = f"tt_test_{uuid.uuid4().hex[:10]}"
        with psycopg.connect(TEST_DB, autocommit=True) as conn:
            conn.execute(f"CREATE SCHEMA {self.schema}")
        url = make_conninfo(TEST_DB, options=f"-c search_path={self.schema}")
        self.issues = {"12": ("Fix login redirect", "open")}

        def github(request):
            if request.url.path == "/repos/acme/widgets":
                return httpx.Response(200, json={"full_name": "acme/widgets"})
            number = request.url.path.rsplit("/", 1)[-1]
            if number not in self.issues:
                return httpx.Response(404)
            title, state = self.issues[number]
            return httpx.Response(200, json={"title": title, "state": state,
                                             "html_url": f"https://github.com/acme/widgets/issues/{number}"})

        self.transport = httpx.MockTransport(github)
        self.registry = Registry([GitHub("tok")])
        self.app = create_app(self.settings(url), self.registry)
        self.addCleanup(drop_app_log_handler)
        self.client = TestClient(self.app)
        self.client.__enter__()  # runs the lifespan: opens the pool, creates the tables

    def tearDown(self):
        self.client.__exit__(None, None, None)
        with psycopg.connect(TEST_DB, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA {self.schema} CASCADE")

    def sync(self, payload):
        resp = self.client.post("/api/v1/sync", json=payload, headers=KEY)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def validate(self, secret_key=None):
        async def run():
            async with httpx.AsyncClient(transport=self.transport) as http:
                return await validate_due(self.app.state.pool, self.registry, http, secret_key=secret_key)
        return asyncio.run(run())


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class DatabaseTest(DatabaseCase):
    def test_sync_validate_and_summarise(self):
        alice, bob = str(uuid.uuid4()), str(uuid.uuid4())
        res = self.sync(body(alice, sessions=[session("s1", "12")],
                             usage=[usage("u1", "s1", "12"), usage("u2", "s1", "12", cost=0.25)]))
        self.assertEqual(res["accepted_usage"], 2)
        self.assertEqual(res["tickets"], [{"ticket": "12", "provider": "github", "repo": "acme/widgets",
                                           "validation_status": "pending", "title": None}])
        # Another client types the same ticket as "#12": one ticket, two clients.
        self.sync(body(bob, sessions=[session("s9", "#12")], usage=[usage("u1", "s9", "#12", cost=1.0)]))
        # Unknown issue, a ticket in a repo that isn't on GitHub, the opt-out and a pre-ticket row.
        self.sync(body(alice, sessions=[session("s2", "#999"),
                                        session("s3", "PROJ-7", remote="git@gitlab.com:team/app.git"),
                                        session("s4", "UNTRACKED", remote=None, cwd="C:\\scratch")],
                       usage=[usage("u3", "s2", "#999"), usage("u4", "s3", "PROJ-7"), usage("u5", "s4", "UNTRACKED"),
                              usage("u6", "s4", None, cost=None, model="claude-haiku-5-5")]))

        self.assertEqual(self.validate(), 3)  # #12, #999, PROJ-7 (UNTRACKED is never looked up)
        self.assertEqual(self.validate(), 0)  # nothing due again yet

        res = self.sync(body(alice, usage=[usage("u2", "s1", "12", cost=0.75)]))  # a row changed client-side
        self.assertEqual(res["tickets"][0]["title"], "Fix login redirect")
        self.assertEqual(res["tickets"][0]["validation_status"], "valid")

        summary = self.client.get("/api/v1/summary", params={"start": "2026-11-01", "end": "2026-11-30"}).json()
        rows = {(r["repo"], r["ticket"]): r for r in summary["tickets"]}
        widget = rows[("acme/widgets", "#12")]
        self.assertEqual((widget["title"], widget["validation_status"]), ("Fix login redirect", "valid"))
        self.assertEqual(widget["calls"], 3)
        self.assertEqual(widget["sessions"], 2)
        self.assertAlmostEqual(widget["cost"], 0.5 + 0.75 + 1.0)
        self.assertEqual(widget["tokens"], 6000)
        self.assertEqual(rows[("acme/widgets", "#999")]["validation_status"], "invalid")
        self.assertEqual(rows[("gitlab.com/team/app", "PROJ-7")]["validation_status"], "unsupported")
        self.assertEqual(rows[("local/laptop/scratch", "UNTRACKED")]["validation_status"], "none")
        no_ticket = rows[("local/laptop/scratch", None)]
        self.assertEqual((no_ticket["cost"], no_ticket["unpriced"]), (0, 1))  # the client had no price
        self.assertEqual(summary["totals"]["clients"], 2)

        page = self.client.get("/", params={"start": "2026-11-01", "end": "2026-11-30"})
        self.assertEqual(page.status_code, 200)
        self.assertIn("Fix login redirect", page.text)
        self.assertIn("acme/widgets", page.text)
        ticket_id = widget["ticket_id"]
        detail = self.client.get(f"/tickets/{ticket_id}", params={"start": "2026-11-01", "end": "2026-11-30"})
        self.assertEqual(detail.status_code, 200)
        self.assertIn("claude-opus-5-5", detail.text)
        self.assertIn("laptop", detail.text)
        self.assertEqual(self.client.get("/tickets/999999").status_code, 404)
        self.assertEqual(self.client.get("/?project=abc").status_code, 422)

    def test_summary_reports_wasted_tokens(self):
        # R3: every row (and the totals) gains wasted_tokens; the existing keys stay.
        self.sync(body(str(uuid.uuid4()), sessions=[session("s1", "12"), session("s2", "12")],
                       usage=[usage("u1", "s1", "12"), usage("u2", "s2", "12", tokens=250)]))
        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE usage SET wasted = true WHERE usage_id = 'u2'")
        summary = self.client.get("/api/v1/summary", params={"start": "2026-11-01", "end": "2026-11-30"}).json()
        [row] = summary["tickets"]
        self.assertEqual((row["tokens"], row["wasted_tokens"], row["calls"]), (2500, 500, 2))
        self.assertEqual(summary["totals"]["wasted_tokens"], 500)

    def test_client_id_is_bound_to_its_key(self):
        self.app.state.settings.api_keys["k2"] = "ci"
        cid = str(uuid.uuid4())
        self.sync(body(cid, sessions=[session("s1", "12")], usage=[usage("u1", "s1", "12")]))
        resp = self.client.post("/api/v1/sync", json=body(cid, usage=[usage("u1", "s1", "12", cost=0)]),
                                headers={"Authorization": "Bearer k2"})
        self.assertEqual(resp.status_code, 403)
        summary = self.client.get("/api/v1/summary", params={"start": "2026-11-01", "end": "2026-11-30"}).json()
        self.assertEqual(summary["totals"]["cost"], 0.5)
        # Once k1 is revoked, the client's new key takes it over.
        del self.app.state.settings.api_keys["k1"]
        resp = self.client.post("/api/v1/sync", json=body(cid, usage=[usage("u1", "s1", "12", cost=0.25)]),
                                headers={"Authorization": "Bearer k2"})
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_overlong_fields_are_truncated(self):
        cid = str(uuid.uuid4())
        s = {**session("s1", "12"), "cwd": "x" * 5000}
        res = self.sync(body(cid, sessions=[s], usage=[usage("u1", "s1", "12", model="m" * 300)]))
        self.assertEqual(res["accepted_usage"], 1)

    def test_failing_lookup_does_not_block_the_queue(self):
        cid = str(uuid.uuid4())
        self.sync(body(cid, sessions=[session("s1", "12"), session("s2", "13")],
                       usage=[usage("u1", "s1", "12"), usage("u2", "s2", "13")]))
        self.transport = httpx.MockTransport(lambda r: httpx.Response(200, text="<html>proxy</html>"))
        self.assertEqual(self.validate(), 2)
        with self.app.state.pool.connection() as conn:
            statuses = {r["validation_status"] for r in conn.execute("SELECT validation_status FROM tickets")}
        self.assertEqual(statuses, {"unverified"})

    def test_rate_limit_keeps_valid_status(self):
        cid = str(uuid.uuid4())
        self.sync(body(cid, sessions=[session("s1", "12")], usage=[usage("u1", "s1", "12")]))
        self.validate()
        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE tickets SET validated_at = now() - interval '2 days'")
        self.transport = httpx.MockTransport(lambda r: httpx.Response(403))
        self.validate()
        res = self.sync(body(cid, usage=[usage("u1", "s1", "12")]))
        self.assertEqual(res["tickets"][0]["validation_status"], "valid")

    def test_validator_uses_the_project_token(self):
        cid = str(uuid.uuid4())
        self.sync(body(cid, sessions=[session("s1", "12")], usage=[usage("u1", "s1", "12")]))
        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE projects SET token_enc = %s", (encrypt("key1", "project-tok"),))
        seen = []
        inner = self.transport

        def recording(request):
            seen.append(request.headers.get("Authorization"))
            return inner.handle_request(request)
        self.transport = httpx.MockTransport(recording)
        self.assertEqual(self.validate(secret_key="key1"), 1)
        self.assertEqual(seen, ["Bearer project-tok"])

        # A blob the key can't decrypt falls back to the global token instead of failing the pass.
        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE tickets SET validation_status = 'pending'")
        seen.clear()
        with self.assertLogs("ticket_tracker.validator", "WARNING") as logs:
            self.assertEqual(self.validate(secret_key="other-key"), 1)
        self.assertEqual(seen, ["Bearer tok"])
        self.assertNotIn("project-tok", "\n".join(logs.output))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class SyncCorrectionsTest(DatabaseCase):
    """Corrections stick across syncs (docs/prd/session-corrections.md C5)."""

    def setUp(self):
        super().setUp()
        self.cid = str(uuid.uuid4())
        self.sync(body(self.cid, sessions=[session("s1", "12")], usage=[usage("u1", "s1", "12")]))
        self.a, self.b = self.ticket("#12"), self.ticket("#20")

    def ticket(self, name):
        """The id of ticket `name` in the request's project (acme/widgets), created if needed."""
        with self.app.state.pool.connection() as conn:
            return conn.execute(
                "INSERT INTO tickets (project_id, ticket) SELECT project_id, %s FROM projects WHERE repo = "
                "'acme/widgets' ON CONFLICT (project_id, ticket) DO UPDATE SET ticket = EXCLUDED.ticket "
                "RETURNING ticket_id", (name,)).fetchone()["ticket_id"]

    def correct(self, **kw):
        with self.app.state.pool.connection() as conn:
            return queries.correct_slice(conn, self.cid, "s1", self.a, set_by="admin", **kw)

    def rows(self):
        """(ticket_id, reported_ticket_id, wasted) by usage id, without the GitLab project's u2."""
        with self.app.state.pool.connection() as conn:
            return {r["usage_id"]: (r["ticket_id"], r["reported_ticket_id"], r["wasted"]) for r in conn.execute(
                "SELECT usage_id, ticket_id, reported_ticket_id, wasted FROM usage")}

    def test_resend_and_new_rows_keep_the_reassignment(self):
        self.assertEqual(self.correct(to_ticket_id=self.b), "ok")
        self.sync(body(self.cid, sessions=[session("s1", "12")],
                       usage=[usage("u1", "s1", "12", cost=0.75), usage("u2", "s1", "12")]))
        self.assertEqual(self.rows(), {"u1": (self.b, self.a, False), "u2": (self.b, self.a, False)})
        self.sync(body(self.cid, usage=[usage("u1", "s1", "12")]))      # usage only: its session is known
        self.assertEqual(self.rows()["u1"], (self.b, self.a, False))

    def test_subagent_rows_follow_once_their_session_links_to_the_parent(self):
        self.correct(to_ticket_id=self.b)
        sub = {**session("sub", "12"), "parent_id": None}
        self.sync(body(self.cid, sessions=[sub], usage=[{**usage("u2", "sub", "12"), "is_subagent": 1}]))
        self.assertEqual(self.rows()["u2"], (self.a, self.a, False))   # no parent known yet: not in the slice
        self.sync(body(self.cid, sessions=[{**sub, "parent_id": "s1"}]))
        self.assertEqual(self.rows()["u2"], (self.b, self.a, False))
        # A new subagent whose session row and usage arrive after the correction.
        self.sync(body(self.cid, sessions=[{**session("sub2", "12"), "parent_id": "s1"}],
                       usage=[{**usage("u3", "sub2", "12"), "is_subagent": 1}]))
        self.assertEqual(self.rows()["u3"], (self.b, self.a, False))

    def test_new_row_of_a_wasted_slice_is_wasted(self):
        self.assertEqual(self.correct(wasted=True), "ok")
        self.sync(body(self.cid, usage=[usage("u1", "s1", "12"), usage("u2", "s1", "12")]))
        self.assertEqual(self.rows(), {"u1": (self.a, self.a, True), "u2": (self.a, self.a, True)})

    def test_uncorrected_session_of_a_client_with_corrections(self):
        self.correct(to_ticket_id=self.b)
        with mock.patch.object(queries, "apply_corrections", wraps=queries.apply_corrections) as apply:
            self.sync(body(self.cid, sessions=[session("s5", "12")],
                           usage=[usage("u5", "s5", "12"), usage("u6", "s5", "20")]))
        self.assertEqual({k: v for k, v in self.rows().items() if k in ("u5", "u6")},
                         {"u5": (self.a, self.a, False), "u6": (self.b, self.b, False)})
        self.assertEqual(self.rows()["u1"], (self.b, self.a, False))
        self.assertTrue(apply.call_args.kwargs.get("corrected_only"))   # only corrected trees are walked

    def test_client_without_corrections(self):
        other = str(uuid.uuid4())
        self.correct(to_ticket_id=self.b)                               # another client's correction
        self.sync(body(other, sessions=[session("s1", "12")],
                       usage=[usage("u9", "s1", "12"), usage("u8", "s1", None)]))
        rows = self.rows()
        self.assertEqual(rows["u9"], (self.a, self.a, False))
        self.assertEqual(rows["u8"], (None, None, False))


class SettingsCase(DatabaseCase):
    """A GitHub project (acme/widgets) and a GitLab one, logged in as an editor."""
    secret_key = "key1"
    password = "p"

    def settings(self, url):
        self.data_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.data_dir, True)
        return Settings(database_url=url, api_keys={"k1": "alice"}, validate_interval=0, dashboard_user="u",
                        dashboard_password=self.password, secret_key=self.secret_key, score_data_dir=self.data_dir,
                        train_check_seconds=0)

    def setUp(self):
        super().setUp()
        self.seen_auth = []
        self.readable = True
        self.app.state.http_transport = httpx.MockTransport(self.github_api)
        self.sync(body(str(uuid.uuid4()), sessions=[session("s1", "12"),
                                                    session("s2", "PROJ-7", remote="git@gitlab.com:team/app.git")],
                       usage=[usage("u1", "s1", "12"), usage("u2", "s2", "PROJ-7")]))
        with self.app.state.pool.connection() as conn:
            ids = {r["repo"]: r["project_id"] for r in conn.execute("SELECT project_id, repo FROM projects")}
        self.gh, self.other = ids["acme/widgets"], ids["gitlab.com/team/app"]

    def github_api(self, request):
        """The token reads the repo, its commits and issues, but not its pull requests."""
        self.seen_auth.append(request.headers.get("Authorization"))
        if not self.readable:
            return httpx.Response(404)
        if request.url.path.endswith("/pulls"):
            return httpx.Response(403)
        if request.url.path == "/repos/acme/widgets":
            return httpx.Response(200, json={"full_name": "acme/widgets"})
        return httpx.Response(200, json=[])

    def post(self, project_id, action, data=None):
        """(POST response, the page it redirects to or None)."""
        resp = self.client.post(f"/projects/{project_id}/settings/{action}", data=data or {}, auth=("u", "p"),
                                headers=SAME_ORIGIN, follow_redirects=False)
        if resp.status_code != 303:
            return resp, None
        self.assertTrue(resp.headers["location"].startswith(f"/projects/{project_id}/settings"))
        return resp, self.client.get(resp.headers["location"], auth=("u", "p"))

    def project(self, project_id):
        with self.app.state.pool.connection() as conn:
            return conn.execute("SELECT * FROM projects WHERE project_id = %s", (project_id,)).fetchone()


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class SettingsTest(SettingsCase):
    def test_page_shows_the_project(self):
        page = self.client.get(f"/projects/{self.gh}/settings", auth=("u", "p"))
        self.assertEqual(page.status_code, 200)
        self.assertIn("acme/widgets", page.text)
        self.assertIn(f'action="/projects/{self.gh}/settings/estimates"', page.text)
        other = self.client.get(f"/projects/{self.other}/settings", auth=("u", "p"))
        self.assertNotIn(f'action="/projects/{self.other}/settings/estimates"', other.text)
        self.assertIn("only GitHub projects", other.text)
        self.assertEqual(self.client.get("/projects/999999/settings", auth=("u", "p")).status_code, 404)
        dashboard = self.client.get("/", params={"start": "2026-11-01", "end": "2026-11-30"}, auth=("u", "p"))
        self.assertIn(f'href="/projects/{self.gh}/settings"', dashboard.text)

    def test_group_rows_link_project_settings(self):
        # C2: each project's group row links its settings; the per-project settings line is gone.
        dashboard = self.client.get("/", params={"start": "2026-11-01", "end": "2026-11-30"}, auth=("u", "p"))
        for project_id in (self.gh, self.other):
            self.assertIn(f'href="/projects/{project_id}/settings"', dashboard.text)
        dashboard = self.client.get("/", params={"start": "2020-01-01", "end": "2020-01-02"}, auth=("u", "p"))
        self.assertIn("no usage recorded", dashboard.text)
        self.assertNotIn(f'href="/projects/{self.gh}/settings"', dashboard.text)

    def test_token_check_holds_no_database_connection(self):
        in_use = []
        pool = self.app.state.pool

        def github_api(request):
            stats = pool.get_stats()
            in_use.append(stats["pool_size"] - stats["pool_available"])
            return self.github_api(request)

        self.app.state.http_transport = httpx.MockTransport(github_api)
        resp, _ = self.post(self.gh, "token", {"token": RAW_TOKEN})
        self.assertEqual(resp.status_code, 303)
        self.assertTrue(in_use)
        self.assertEqual(set(in_use), {0})
        self.assertIsNotNone(self.project(self.gh)["token_enc"])

    def test_scan_status_is_shown(self):
        with self.app.state.pool.connection() as conn:
            conn.execute("""UPDATE projects SET scan_status = '{"last_pass_at": "2026-11-20T03:00:00+00:00",
                            "scored": 7, "late": 2, "error": "decider timed out", "skipped": "repo is 812 MB"}'
                            WHERE project_id = %s""", (self.gh,))
        page = self.client.get(f"/projects/{self.gh}/settings", auth=("u", "p")).text
        for text in ("2026-11-20", "scored", "7", "decider timed out", "repo is 812 MB"):
            self.assertIn(text, page)
        # The late count sits right after "scored".
        scored, late, skipped = (page.index(f'<td class="muted">{k}</td>') for k in ("scored", "late", "skipped"))
        self.assertLess(scored, late)
        self.assertLess(late, skipped)
        self.assertIn('<td class="muted">late</td><td class="title">2</td>', page)

    def test_enable_and_disable(self):
        clone = Path(self.data_dir) / str(self.gh)
        clone.mkdir()
        (clone / "README").write_text("x")
        with self.app.state.pool.connection() as conn:
            ticket = conn.execute("SELECT ticket_id FROM tickets WHERE project_id = %s", (self.gh,)).fetchone()
            conn.execute("INSERT INTO ticket_scores (ticket_id, scorer_version) VALUES (%s, 'v1')",
                         (ticket["ticket_id"],))
        resp, page = self.post(self.gh, "estimates", {"enabled": "1"})
        self.assertEqual(resp.status_code, 303)
        self.assertTrue(self.project(self.gh)["estimates_enabled"])
        self.assertIn("Estimates enabled", page.text)
        self.assertTrue(clone.exists())

        resp, page = self.post(self.gh, "estimates", {"enabled": "0"})
        self.assertEqual(resp.status_code, 303)
        self.assertIn("Estimates disabled", page.text)
        self.assertFalse(self.project(self.gh)["estimates_enabled"])
        self.assertFalse(clone.exists())
        with self.app.state.pool.connection() as conn:
            self.assertEqual(conn.execute("SELECT count(*) AS n FROM ticket_scores").fetchone()["n"], 1)

    def test_disable_calls_remove(self):
        with mock.patch("app.main.repos.remove") as remove:
            self.post(self.gh, "estimates", {"enabled": "0"})
        remove.assert_called_once_with(self.gh, self.data_dir)

    def test_disable_in_worker_mode_queues_the_removal(self):
        # The clone lives on the worker: the API queues its removal instead of deleting it.
        self.app.state.settings.broker_url = "redis://broker:6379/0"
        from app import worker
        with mock.patch("app.main.repos.remove") as remove, mock.patch.object(worker.remove_clone, "delay") as delay:
            resp, page = self.post(self.gh, "estimates", {"enabled": "0"})
        self.assertEqual(resp.headers["location"], f"/projects/{self.gh}/settings?msg=disabled-clone-queued")
        self.assertIn("the clone will be deleted by the worker", page.text)
        delay.assert_called_once_with(self.gh)
        remove.assert_not_called()
        self.assertFalse(self.project(self.gh)["estimates_enabled"])
        # An unreachable queue doesn't fail the request: the scorer's sweep deletes the clone later.
        self.post(self.gh, "estimates", {"enabled": "1"})
        with mock.patch.object(worker.remove_clone, "delay", side_effect=OperationalError("refused")), \
                self.assertLogs("ticket_tracker", "ERROR"):
            resp, _ = self.post(self.gh, "estimates", {"enabled": "0"})
        self.assertEqual(resp.headers["location"], f"/projects/{self.gh}/settings?msg=disabled-clone-queued")
        self.assertFalse(self.project(self.gh)["estimates_enabled"])

    def test_disable_in_worker_mode_publishes_without_a_connection(self):
        # Publishing can take seconds (an unreachable broker): the change is committed first, and no pooled
        # connection is held meanwhile
        self.app.state.settings.broker_url = "redis://broker:6379/0"
        pool, seen = self.app.state.pool, []

        def dispatch(name, *args):
            stats = pool.get_stats()       # before `self.project` takes a connection of its own
            seen.append((name, args, stats["pool_size"] - stats.get("pool_available", 0),
                         self.project(self.gh)["estimates_enabled"]))

        self.app.state.dispatch = dispatch
        resp, _ = self.post(self.gh, "estimates", {"enabled": "0"})
        self.assertEqual(resp.headers["location"], f"/projects/{self.gh}/settings?msg=disabled-clone-queued")
        self.assertEqual(seen, [("remove_clone", (self.gh,), 0, False)])

    def test_non_github_project_cannot_be_enabled(self):
        resp, _ = self.post(self.other, "estimates", {"enabled": "1"})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(self.project(self.other)["estimates_enabled"])
        resp, _ = self.post(999999, "estimates", {"enabled": "1"})
        self.assertEqual(resp.status_code, 404)

    def test_save_and_remove_token(self):
        resp, page = self.post(self.gh, "token", {"token": f" {RAW_TOKEN} "})
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(self.seen_auth[0], f"Bearer {RAW_TOKEN}")
        row = self.project(self.gh)
        self.assertEqual(decrypt("key1", row["token_enc"]), RAW_TOKEN)
        self.assertEqual(row["token_hint"], "ghp_...WXYZ")
        self.assertIsNotNone(row["token_set_at"])
        self.assertIn("ghp_...WXYZ", page.text)
        self.assertIn("pull requests", page.text)  # the permission it lacks
        for r in (resp, page):
            self.assertNotIn("S3cretTokenValue", r.text + str(r.url) + str(r.headers))

        resp, page = self.post(self.gh, "token/delete")
        self.assertEqual(resp.status_code, 303)
        row = self.project(self.gh)
        self.assertEqual((row["token_enc"], row["token_hint"], row["token_set_at"]), (None, None, None))
        self.assertNotIn("ghp_...WXYZ", page.text)

    def test_unreadable_token_is_rejected(self):
        self.readable = False
        resp, _ = self.post(self.gh, "token", {"token": RAW_TOKEN})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("can&#39;t read the repo", resp.text)
        self.assertNotIn("S3cretTokenValue", resp.text + str(resp.headers))
        self.assertIsNone(self.project(self.gh)["token_enc"])

    def test_token_needs_a_value_and_a_github_project(self):
        resp, _ = self.post(self.gh, "token", {"token": "  "})
        self.assertEqual(resp.status_code, 400)
        resp, _ = self.post(self.other, "token", {"token": RAW_TOKEN})
        self.assertEqual(resp.status_code, 400)
        self.assertNotIn("S3cretTokenValue", resp.text)
        self.assertEqual(self.seen_auth, [])


def rates_map(page: str) -> dict:
    """The {model: observed rate} prefill map a budgeting form carries."""
    found = re.search(r'<script type="application/json" id="budget-rates">(.*?)</script>', page, re.S)
    assert found, "no budget-rates map in the page"
    return json.loads(found.group(1))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class BudgetingTest(SettingsCase):
    def big_usage(self):
        """1.2M priced tokens of claude-sonnet-4-6 on acme/widgets, recorded now (within the 90-day window)."""
        self.sync(body(str(uuid.uuid4()), sessions=[session("s9", "12")],
                       usage=[usage("u9", "s9", "12", cost=6.0, model="claude-sonnet-4-6", tokens=600_000)]))
        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE usage SET recorded_at = now()")

    def app_settings(self):
        with self.app.state.pool.connection() as conn:
            return queries.get_app_settings(conn)

    def budgeting(self, project_id):
        with self.app.state.pool.connection() as conn:
            return dict(queries.project_budgeting(conn, project_id))

    def post_global(self, data):
        resp = self.client.post("/settings", data=data, auth=("u", "p"), headers=SAME_ORIGIN, follow_redirects=False)
        if resp.status_code != 303:
            return resp, None
        self.assertTrue(resp.headers["location"].startswith("/settings"))
        return resp, self.client.get(resp.headers["location"], auth=("u", "p"))

    def test_global_page_shows_models_and_rates(self):
        page = self.client.get("/settings", auth=("u", "p"))
        self.assertEqual(page.status_code, 200)
        self.assertIn("3.00", page.text)  # below 1M priced tokens: the default applies
        self.assertIn("default", page.text)
        self.big_usage()
        page = self.client.get("/settings", auth=("u", "p")).text
        self.assertIn('<datalist id="budget-models">', page)
        self.assertIn('list="budget-models"', page)
        for model in ("claude-sonnet-4-6", "claude-opus-5-5"):
            self.assertIn(f'<option value="{model}">', page)
        with self.app.state.pool.connection() as conn:
            observed = queries.observed_rate(conn)
        self.assertIn(f"{observed:.2f}", page)
        self.assertIn("observed (all projects)", page)
        rates = rates_map(page)
        self.assertAlmostEqual(rates["claude-sonnet-4-6"], 5.0)
        self.assertNotIn("claude-opus-5-5", rates)  # under 1M tokens: no observed rate to prefill
        self.assertIn('action="/settings"', page)

    def test_global_save_and_blank_deletes(self):
        resp, page = self.post_global({"budget_model": " claude-opus-5-5 ", "usd_per_mtok": "4.5",
                                       "hourly_rate": "90"})
        self.assertEqual(resp.status_code, 303)
        self.assertIn("Budgeting saved", page.text)
        self.assertEqual(self.app_settings(), {"budget_model": "claude-opus-5-5", "usd_per_mtok": "4.5",
                                               "hourly_rate": "90"})
        self.assertIn('value="claude-opus-5-5"', page.text)
        self.assertIn('value="90"', page.text)
        resp, _ = self.post_global({"budget_model": "claude-opus-5-5", "usd_per_mtok": " ", "hourly_rate": "90"})
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(self.app_settings(), {"budget_model": "claude-opus-5-5", "hourly_rate": "90"})
        self.post_global({})
        self.assertEqual(self.app_settings(), {})

    def test_global_invalid_values_are_rejected(self):
        self.post_global({"usd_per_mtok": "4.5"})
        bad = [{"usd_per_mtok": v} for v in ("0", "-1", "abc", "nan", "inf", "10001", "1e400")]
        bad += [{"hourly_rate": v} for v in ("0", "-5", "10001", "NaN")]
        bad += [{"budget_model": "m" * 201}]
        for data in bad:
            resp, _ = self.post_global({"usd_per_mtok": "4.5", **data})
            self.assertEqual(resp.status_code, 400, data)
            self.assertIn('class="notice err" role="alert"', resp.text)
            self.assertEqual(self.app_settings(), {"usd_per_mtok": "4.5"}, data)
        resp, _ = self.post_global({"budget_model": " " + "m" * 200 + " ", "usd_per_mtok": "10000",
                                    "hourly_rate": "10000"})
        self.assertEqual(resp.status_code, 303)  # the bounds themselves are allowed

    def test_project_budgeting_saves_and_blank_inherits(self):
        self.post_global({"budget_model": "claude-opus-5-5", "usd_per_mtok": "4.5", "hourly_rate": "90"})
        for project_id in (self.other, self.gh):  # any project, not only GitHub
            resp, page = self.post(project_id, "budget", {"budget_model": "", "usd_per_mtok": "2.5",
                                                          "hourly_rate": " "})
            self.assertEqual(resp.status_code, 303)
            self.assertIn("Budgeting saved", page.text)
            self.assertEqual(self.budgeting(project_id),
                             {"budget_model": None, "usd_per_mtok": 2.5, "hourly_rate": None})
            self.assertIn('id="budget_model-hint">blank: claude-opus-5-5', page.text)  # inherited global values
            self.assertIn('id="hourly_rate-hint">blank: 90', page.text)
        self.post(self.gh, "budget", {"budget_model": "claude-sonnet-4-6", "usd_per_mtok": "", "hourly_rate": "120"})
        self.assertEqual(self.budgeting(self.gh),
                         {"budget_model": "claude-sonnet-4-6", "usd_per_mtok": None, "hourly_rate": 120.0})
        page = self.client.get(f"/projects/{self.gh}/settings", auth=("u", "p")).text
        self.assertIn('id="usd_per_mtok-hint">blank: 4.50', page)  # the rate inherits the global setting
        self.assertIn("global setting", page)

    def test_project_invalid_values_are_rejected(self):
        self.post(self.gh, "budget", {"usd_per_mtok": "3"})
        for data in ({"usd_per_mtok": "0"}, {"usd_per_mtok": "x"}, {"hourly_rate": "20000"},
                     {"budget_model": "m" * 201}):
            resp, _ = self.post(self.gh, "budget", {"usd_per_mtok": "3", **data})
            self.assertEqual(resp.status_code, 400, data)
            self.assertIn("acme/widgets", resp.text)
            self.assertEqual(self.budgeting(self.gh),
                             {"budget_model": None, "usd_per_mtok": 3.0, "hourly_rate": None}, data)
        resp, _ = self.post(999999, "budget", {"usd_per_mtok": "3"})
        self.assertEqual(resp.status_code, 404)

    def test_project_page_offers_its_own_models(self):
        self.big_usage()
        gh = self.client.get(f"/projects/{self.gh}/settings", auth=("u", "p")).text
        other = self.client.get(f"/projects/{self.other}/settings", auth=("u", "p")).text
        self.assertIn(f'action="/projects/{self.gh}/settings/budget"', gh)
        self.assertIn(f'action="/projects/{self.other}/settings/budget"', other)
        self.assertIn('<option value="claude-sonnet-4-6">', gh)
        self.assertNotIn('<option value="claude-sonnet-4-6">', other)
        self.assertIn('<option value="claude-opus-5-5">', other)
        self.assertAlmostEqual(rates_map(gh)["claude-sonnet-4-6"], 5.0)
        self.assertEqual(rates_map(other), {})

    def test_dashboard_links_to_global_settings(self):
        dashboard = self.client.get("/", params={"start": "2020-01-01", "end": "2020-01-02"}, auth=("u", "p"))
        self.assertIn('href="/settings"', dashboard.text)


def answers(agent_tier="3", human_tier="2", implement=None, review=None, tokens=None):
    """Decider answers: agent tier at 60 %, human tier at 70 %; agent_tier None drops that question (implement,
       review and tokens default to 1-4h, <1h and 200K-1M)."""
    out = {"human_tier": {human_tier: 0.7, "1": 0.3}, "implement_hours": implement or {"1-4h": 1.0},
           "review_hours": review or {"<1h": 1.0}, "agent_tokens": tokens or {"200K-1M": 1.0}}
    if agent_tier is not None:
        out["agent_tier"] = {agent_tier: 0.6, "5": 0.4}
    return out


def row_order(page: str) -> list[int]:
    return [int(m) for m in re.findall(r'<tr data-ticket="(\d+)"', page)]


class EstimatesCase(SettingsCase):
    """Helpers to add issues, scores and finished tickets to acme/widgets."""

    def setUp(self):
        super().setUp()
        with self.app.state.pool.connection() as conn:
            self.client_id = conn.execute("SELECT client_id FROM clients").fetchone()["client_id"]
        self.names = iter(range(100, 1000))

    def sql(self, query, *args):
        with self.app.state.pool.connection() as conn:
            cur = conn.execute(query, args)
            return cur.fetchone() if cur.description else None

    def issue(self, title, state="open"):
        return self.sql("INSERT INTO tickets (project_id, ticket, title, url, state) VALUES (%s, %s, %s, %s, %s) "
                        "RETURNING ticket_id", self.gh, f"#{next(self.names)}", title,
                        "https://github.com/acme/widgets/issues/1", state)["ticket_id"]

    def score(self, ticket_id, ans=None, error=None, late=False, days_ago=0):
        self.sql("INSERT INTO ticket_scores (ticket_id, scorer_version, answers, error, late, scored_at) "
                 "VALUES (%s, 'v1', %s, %s, %s, now() - make_interval(days => %s))",
                 ticket_id, None if ans is None else json.dumps(ans), error, late, days_ago)

    def finished(self, tokens, ans=None, project=None):
        """A closed ticket scored 30 days ago whose only usage (`tokens` in total) was 20 days ago."""
        project = project or self.gh
        ticket_id = self.sql("INSERT INTO tickets (project_id, ticket, title, state) VALUES (%s, %s, 'done', "
                             "'closed') RETURNING ticket_id", project, f"#{next(self.names)}")["ticket_id"]
        self.score(ticket_id, ans or answers(), days_ago=30)
        self.sql("INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, input_tokens, "
                 "cost_usd, recorded_at) VALUES (%s, %s, 'sf', 'claude', %s, %s, %s, 0.01, "
                 "now() - interval '20 days')", self.client_id, f"f{ticket_id}", project, ticket_id, tokens)
        return ticket_id

    def unpriced_call(self, ticket_id, tokens=1000):
        """One more usage row on the ticket, without a cost (20 days ago, so it stays finished)."""
        self.sql("INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, input_tokens, "
                 "recorded_at) SELECT %s, %s, 'sf', 'claude', project_id, ticket_id, %s, now() - interval '20 days' "
                 "FROM tickets WHERE ticket_id = %s", self.client_id, f"x{ticket_id}", tokens, ticket_id)

    def pr(self, ticket_id, number, hours_to_approval, rounds, comments, additions, deletions):
        self.sql("INSERT INTO ticket_prs (ticket_id, pr_number, opened_at, first_approved_at, merged_at, "
                 "review_rounds, review_comments, additions, deletions) VALUES (%s, %s, "
                 "'2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z'::timestamptz + make_interval(hours => %s), "
                 "'2026-11-02T00:00:00Z', %s, %s, %s, %s)",
                 ticket_id, number, hours_to_approval, rounds, comments, additions, deletions)

    def page(self, **params):
        resp = self.client.get(f"/projects/{self.gh}/estimates", params=params, auth=("u", "p"))
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.text

    def row(self, page, ticket_id):
        found = re.search(rf'<tr data-ticket="{ticket_id}".*?</tr>', page, re.S)
        self.assertIsNotNone(found, f"no row for ticket {ticket_id}")
        return found.group(0)

    def set_budget(self, rate=None, hourly=None):
        with self.app.state.pool.connection() as conn:
            queries.set_project_budgeting(conn, self.gh, None, rate, hourly)

    def data(self, sort="saving"):
        with self.app.state.pool.connection() as conn:
            return views.estimates_for_project(conn, self.app.state.settings, self.gh, sort)



@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class EstimatesViewTest(EstimatesCase):
    def test_open_issues_with_and_without_scores(self):
        scored = self.issue("Add dark mode")
        self.score(scored, answers())
        unscored = self.issue("Never scored")
        errored = self.issue("Broken one")
        self.score(errored, error="decider down")
        closed = self.issue("Closed already", state="closed")
        self.score(closed, answers())
        page = self.page()
        row = self.row(page, scored)
        self.assertIn(f'href="/tickets/{scored}"', row)
        self.assertIn("Add dark mode", row)
        self.assertIn("3 (60%)", row)           # agent tier
        self.assertIn("2 (70%)", row)           # human tier
        self.assertIn("2.5", row)               # implement hours
        self.assertIn("447.2K", row)            # decider guess: geometric midpoint of 200K-1M
        self.assertIn("200.0K", row)
        self.assertIn("1.00M", row)
        self.assertIn("AI estimate", row)       # the decider guess, as the page names it
        self.assertIn("$1.34", row)             # 447K tokens at the default $3 per 1M
        self.assertIn("668.7K", row)            # suggested budget: p75 of 200K-1M, 200K x 5^0.75
        self.assertIn("(p75)", row)
        self.assertIn("not yet scored", self.row(page, unscored))
        self.assertIn("decider down", self.row(page, errored))
        self.assertNotIn("Closed already", page)
        self.assertEqual(row_order(page)[-2:], [unscored, errored])  # unscored issues at the bottom
        self.assertNotIn(">late<", row)
        self.assertEqual(self.client.get("/projects/999999/estimates", auth=("u", "p")).status_code, 404)

    def test_late_badge(self):
        ticket_id = self.issue("Late one")
        self.score(ticket_id, answers(), late=True)
        self.assertIn(">late<", self.row(self.page(), ticket_id))

    def test_sort_orders_put_missing_values_last(self):
        self.set_budget(hourly=100.0)
        cheap = self.issue("cheap")
        self.score(cheap, answers(agent_tier="4", tokens={"<200K": 1.0}))
        dear = self.issue("dear")
        self.score(dear, answers(agent_tier="2", tokens={">10M": 1.0}))
        blank = self.issue("blank")
        self.score(blank, {"human_tier": {"1": 1.0}})
        unscored = self.issue("unscored")
        self.assertEqual(row_order(self.page()), [cheap, dear, blank, unscored])
        self.assertEqual(row_order(self.page(sort="saving")), [cheap, dear, blank, unscored])
        self.assertEqual(row_order(self.page(sort="cost")), [dear, cheap, blank, unscored])
        self.assertEqual(row_order(self.page(sort="tier")), [dear, cheap, blank, unscored])
        self.assertEqual(row_order(self.page(sort="bogus")), [cheap, dear, blank, unscored])
        self.assertEqual([r["ticket_id"] for r in self.data("cost")["rows"]], [dear, cheap, blank])

    def test_hourly_rate_unset_and_set(self):
        ticket_id = self.issue("Costs")
        self.score(ticket_id, answers())
        page = self.page()
        self.assertIn("set an hourly rate", page)
        self.assertIn(f'href="/projects/{self.gh}/settings"', page)
        row = self.row(page, ticket_id)
        self.assertNotIn("$250.00", row)        # human cost: 2.5 h x $100
        self.assertIn("$1.34", row)             # agent cost is still shown
        self.set_budget(hourly=100.0)
        row = self.row(self.page(), ticket_id)
        self.assertIn("$250.00", row)
        self.assertIn("$50.00", row)            # review: 0.5 h x $100
        self.assertIn("$198.66", row)           # 250 - 1.34 - 50
        self.assertNotIn("set an hourly rate", row)

    def test_rate_source(self):
        self.assertIn("default", self.page())
        self.assertEqual(self.data()["rate_source"], "default")
        self.set_budget(rate=2.0)
        data = self.data()
        self.assertEqual((data["rate"], data["rate_source"]), (2.0, "project setting"))
        self.assertIn("project setting", self.page())

    def test_token_source_switches_to_history_at_five(self):
        ticket_id = self.issue("Open")
        self.score(ticket_id, answers())
        for tokens in (100_000, 200_000, 300_000, 400_000):
            self.finished(tokens)
        self.finished(50_000, answers(agent_tier="2"))  # another tier: not part of tier 3's history
        self.assertIn("AI estimate", self.row(self.page(), ticket_id))
        self.finished(500_000)
        row = self.row(self.page(), ticket_id)
        self.assertIn("history n=5", row)
        self.assertIn("300.0K", row)            # median of 100K..500K
        self.assertIn("400.0K", row)            # suggested budget: p75 of 100K..500K

    def test_accuracy_and_effort(self):
        hit = self.finished(500_000)            # actual bucket 200K-1M = the baseline's most probable bucket
        miss = self.finished(2_000_000)         # actual bucket 1M-3M: a miss
        with self.app.state.pool.connection() as conn:
            queries.set_ticket_effort(conn, hit, 1.5, None)
            queries.set_ticket_effort(conn, self.issue("open, not finished"), 2.0, None)  # not counted
        data = self.data()
        acc = data["accuracy"]
        self.assertEqual((acc["finished"], acc["matched"]), (2, 1))
        self.assertAlmostEqual(acc["share"], 0.5)
        expected = (200_000 * 1_000_000) ** 0.5
        self.assertAlmostEqual(acc["median_ratio"], (500_000 / expected + 2_000_000 / expected) / 2)
        self.assertEqual(data["effort"], {"with_effort": 1, "finished": 2})
        page = self.page()
        self.assertIn("50%", page)
        self.assertIn("2.80", page)
        self.assertIn("1 of 2 finished tickets have hand-entered hours", page)
        with self.app.state.pool.connection() as conn:   # hours by hand alone count too
            queries.set_ticket_effort(conn, miss, None, 4.0)
        self.assertEqual(self.data()["effort"], {"with_effort": 2, "finished": 2})

    def test_no_finished_tickets(self):
        acc = self.data()["accuracy"]
        self.assertEqual(acc["finished"], 0)
        self.assertIsNone(acc["share"])
        self.assertIsNone(acc["median_ratio"])
        self.assertIn("0 of 0 finished tickets", self.page())

    def test_links(self):
        dashboard = self.client.get("/", params={"start": "2026-11-01", "end": "2026-11-30"}, auth=("u", "p"))
        self.assertIn(f'href="/projects/{self.gh}/estimates"', dashboard.text)
        self.assertNotIn(f'href="/projects/{self.other}/estimates"', dashboard.text)
        settings_page = self.client.get(f"/projects/{self.gh}/settings", auth=("u", "p")).text
        self.assertIn(f'href="/projects/{self.gh}/estimates"', settings_page)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class EstimatesApiTest(EstimatesCase):
    def api(self, status=200, **params):
        resp = self.client.get("/api/v1/estimates", params=params, auth=("u", "p"))
        self.assertEqual(resp.status_code, status, resp.text)
        return resp.json()

    def test_project_shape_and_values(self):
        self.set_budget(hourly=100.0)
        scored = self.issue("Add dark mode")
        self.score(scored, answers())
        late = self.issue("Late one")
        self.score(late, answers(), late=True)
        self.issue("Never scored")
        errored = self.issue("Broken one")
        self.score(errored, error="decider down")
        self.issue("Closed already", state="closed")
        data = self.api(repo="ACME/Widgets")
        self.assertEqual((data["repo"], data["project_id"]), ("acme/widgets", self.gh))
        self.assertEqual(data["rate"], {"usd_per_mtok": 3.0, "source": "default"})
        self.assertEqual(data["hourly"], {"rate": 100.0, "source": "project setting"})
        self.assertEqual(data["accuracy"], {"finished": 0, "matched": 0, "share": None, "median_ratio": None})
        by_ticket = {i["ticket"]: i for i in data["issues"]}
        self.assertEqual(set(by_ticket), {"#100", "#101"})
        issue = by_ticket["#100"]
        self.assertEqual(issue["title"], "Add dark mode")
        self.assertEqual(issue["url"], "https://github.com/acme/widgets/issues/1")
        self.assertFalse(issue["late"])
        self.assertTrue(issue["scored_at"])
        self.assertEqual(issue["human_tier"], {"tier": "2", "p": 0.7})
        self.assertEqual(issue["agent_tier"], {"tier": "3", "p": 0.6})
        self.assertEqual((issue["implement_hours"], issue["review_hours"]), (2.5, 0.5))
        self.assertEqual(issue["tokens"], {"expected": 447214, "low": 200000, "high": 1000000,
                                           "suggested": 668740, "suggested_pct": 75, "source": "decider guess"})
        self.assertEqual(issue["agent_cost_usd"], 1.34)
        self.assertEqual((issue["human_cost_usd"], issue["review_cost_usd"], issue["net_saving_usd"]),
                         (250.0, 50.0, 198.66))
        self.assertTrue(by_ticket["#101"]["late"])
        self.assertEqual(data["unscored"], [
            {"ticket": "#102", "title": "Never scored", "url": "https://github.com/acme/widgets/issues/1",
             "reason": "not yet scored"},
            {"ticket": "#103", "title": "Broken one", "url": "https://github.com/acme/widgets/issues/1",
             "reason": "decider down"}])

    def test_costs_are_null_without_hourly_rate(self):
        self.score(self.issue("Costs"), answers())
        data = self.api(repo="acme/widgets")
        self.assertEqual(data["hourly"], {"rate": None, "source": "not set"})
        issue = data["issues"][0]
        self.assertEqual(issue["agent_cost_usd"], 1.34)
        for key in ("human_cost_usd", "review_cost_usd", "net_saving_usd"):
            self.assertIsNone(issue[key], key)

    def test_single_ticket(self):
        ticket_id = self.issue("Add dark mode")
        self.score(ticket_id, answers())
        self.score(self.issue("Other"), answers())
        for key in ("100", "#100", " #100 "):
            data = self.api(repo="acme/widgets", ticket=key)
            self.assertEqual((data["repo"], data["project_id"], data["ticket"]), ("acme/widgets", self.gh, "#100"))
            self.assertEqual(data["tokens"]["expected"], 447214)
            self.assertEqual(data["rate"]["source"], "default")
            self.assertIsNone(data["reason"])
            self.assertIsNone(data["actual"])
            self.assertIsNone(data["review"])
        self.issue("Never scored")
        data = self.api(repo="acme/widgets", ticket="102")
        self.assertEqual((data["ticket"], data["reason"]), ("#102", "not yet scored"))
        self.assertIsNone(data["tokens"])

    def test_finished_ticket_has_actual_and_review(self):
        ticket_id = self.finished(500_000)                     # "#100", closed
        self.pr(ticket_id, 5, 6, 2, 3, 100, 20)
        data = self.api(repo="acme/widgets", ticket="#100")
        self.assertEqual(data["tokens"]["expected"], 447214)   # the closed ticket still returns its estimate
        self.assertEqual(data["actual"], {"tokens": 500000, "cost_usd": 0.01, "ratio": 1.12, "unpriced_calls": 0})
        review = data["review"]
        self.assertEqual(review["predicted_hours"], 0.5)
        self.assertEqual(review["measured"], {"source": "prs", "hours": None, "merged": 1, "review_rounds": 2,
                                              "review_comments": 3, "lines": 120, "hours_to_approval": 6.0})
        with self.app.state.pool.connection() as conn:
            queries.set_ticket_effort(conn, ticket_id, 1.5, None)
        measured = self.api(repo="acme/widgets", ticket="100")["review"]["measured"]
        self.assertEqual((measured["source"], measured["hours"]), ("hand", 1.5))
        self.unpriced_call(ticket_id)
        self.assertEqual(self.api(repo="acme/widgets", ticket="100")["actual"]["unpriced_calls"], 1)

    def test_errors(self):
        self.api(status=422)
        self.api(status=422, repo="")
        missing = self.api(status=404, repo="nobody/nothing")
        self.assertIn("repo", missing["detail"])
        self.score(self.issue("x"), answers())
        missing = self.api(status=404, repo="acme/widgets", ticket="#999")
        self.assertIn("ticket", missing["detail"])

    def test_other_providers_and_github_preferred(self):
        data = self.api(repo="gitlab.com/team/app")
        self.assertEqual((data["project_id"], data["issues"], data["unscored"]), (self.other, [], []))
        self.sql("INSERT INTO projects (provider, repo) VALUES ('unknown', 'acme/widgets')")
        self.assertEqual(self.api(repo="acme/widgets")["project_id"], self.gh)


def section(page: str, name: str) -> str | None:
    """The `<section id=name>` of a page. The regex stops at the first `</section>`, so it only reads sections
    without nested ones (on the ticket page: `admin-budget` and `effort`, not their wrapper `admin`)."""
    found = re.search(rf'<section id="{name}">.*?</section>', page, re.S)
    return found.group(0) if found else None


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class TicketPageTest(EstimatesCase):
    def ticket_page(self, ticket_id, status=200):
        resp = self.client.get(f"/tickets/{ticket_id}", auth=("u", "p"))
        self.assertEqual(resp.status_code, status, resp.text)
        return resp.text

    def data(self, ticket_id):
        with self.app.state.pool.connection() as conn:
            return views.ticket_estimate(conn, self.app.state.settings, ticket_id)

    def post_effort(self, ticket_id, data, auth=("u", "p"), headers=SAME_ORIGIN):
        return self.client.post(f"/tickets/{ticket_id}/effort", data=data, auth=auth, headers=headers,
                                follow_redirects=False)

    def effort(self, ticket_id):
        with self.app.state.pool.connection() as conn:
            return queries.ticket_effort(conn, ticket_id)

    def test_unworked_scored_ticket_shows_its_estimate(self):
        ticket_id = self.issue("Add dark mode")
        self.score(ticket_id, answers())
        data = self.data(ticket_id)
        self.assertEqual(data["current"]["tokens_source"], "decider guess")
        self.assertIsNone(data["finished"])
        page = self.ticket_page(ticket_id)
        panel = section(page, "estimate")
        self.assertIsNotNone(panel)
        for text in ("3 (60%)", "2 (70%)", "447.2K", "200.0K", "1.00M", "AI estimate", "$1.34", "default",
                     "Suggested budget", "668.7K", "p75"):
            self.assertIn(text, panel)
        self.assertNotIn(">late<", panel)
        self.assertIsNone(section(page, "actual"))
        self.assertIsNone(section(page, "prs"))
        self.assertIn("no usage in this period", page)     # the usage tables' empty state
        self.ticket_page(999999, status=404)
        self.assertIsNone(self.data(999999))

    def test_unscored_ticket_says_why(self):
        never = self.issue("Never scored")
        self.assertIn("not yet scored", section(self.ticket_page(never), "estimate"))
        errored = self.issue("Broken one")
        self.score(errored, error="decider down")
        data = self.data(errored)
        self.assertIsNone(data["current"])
        self.assertEqual(data["error"], "decider down")
        self.assertIn("decider down", section(self.ticket_page(errored), "estimate"))

    def test_late_score_is_marked(self):
        ticket_id = self.issue("Late one")
        self.score(ticket_id, answers(), late=True)
        self.assertTrue(self.data(ticket_id)["current"]["late"])
        self.assertIn(">late<", section(self.ticket_page(ticket_id), "estimate"))

    def test_finished_ticket_baseline_vs_actual_and_pr_signals(self):
        ticket_id = self.finished(500_000)
        self.score(ticket_id, answers(tokens={">10M": 1.0}), late=True)   # a later late score: current, not baseline
        self.pr(ticket_id, 5, 6, 2, 3, 100, 20)
        self.pr(ticket_id, 6, 4, 1, 1, 10, 5)
        data = self.data(ticket_id)
        self.assertTrue(data["current"]["late"])
        done = data["finished"]
        expected = (200_000 * 1_000_000) ** 0.5
        self.assertAlmostEqual(done["baseline"]["tokens"], expected)
        self.assertFalse(done["baseline"]["late"])
        self.assertEqual(done["tokens"], 500_000)
        self.assertAlmostEqual(done["cost"], 0.01)
        self.assertAlmostEqual(done["ratio"], 500_000 / expected)
        review = done["review"]
        self.assertAlmostEqual(review["predicted_hours"], 0.5)
        self.assertEqual(review["source"], "prs")
        self.assertIsNone(review["hours"])
        self.assertEqual(review["prs"], {"merged": 2, "review_rounds": 3, "review_comments": 4, "lines": 135,
                                         "hours_to_approval": 10.0})
        self.assertEqual([p["pr_number"] for p in data["prs"]], [5, 6])
        page = self.ticket_page(ticket_id)
        actual = section(page, "actual")
        self.assertIsNotNone(actual)
        for text in ("447.2K", "500.0K", "$0.01", "1.12×", "0.5", "2 merged PRs", "3 review rounds",
                     "4 review comments", "135 lines", "10.0 h"):
            self.assertIn(text, actual)
        prs = section(page, "prs")
        self.assertIsNotNone(prs)
        self.assertIn("#5", prs)
        self.assertIn("120", prs)               # lines changed in PR 5
        self.assertIn("6.0", prs)               # hours to first approval in PR 5
        self.assertNotIn("partly unpriced", actual)

    def test_partly_unpriced_actual_cost(self):
        ticket_id = self.finished(500_000)
        self.unpriced_call(ticket_id)
        done = self.data(ticket_id)["finished"]
        self.assertEqual(done["unpriced_calls"], 1)
        self.assertIn("partly unpriced", section(self.ticket_page(ticket_id), "actual"))

    def test_leave_one_out_when_own_tokens_are_only_in_global_history(self):
        # The ticket is its project's only finished one, so the project history is too small and the global one
        # (other projects plus the ticket itself) applies; the ticket must be left out of it.
        others = [self.sql("INSERT INTO projects (provider, repo) VALUES ('github', %s) RETURNING project_id",
                           f"acme/p{i}")["project_id"] for i in range(5)]
        for i, project in enumerate(others):
            self.finished(100_000 * (i + 1), project=project)   # 100K..500K, median 300K
        ticket_id = self.finished(9_000_000)
        done = self.data(ticket_id)["finished"]
        self.assertEqual(done["baseline"]["tokens_source"], "history n=5 (all projects)")
        self.assertEqual(done["baseline"]["tokens"], 300_000)
        self.assertAlmostEqual(done["ratio"], 30.0)

    def test_hand_entry_overrides_pr_signals(self):
        ticket_id = self.finished(500_000)
        self.pr(ticket_id, 5, 6, 2, 3, 100, 20)
        with self.app.state.pool.connection() as conn:
            queries.set_ticket_effort(conn, ticket_id, 2.25, 7.0)
        review = self.data(ticket_id)["finished"]["review"]
        self.assertEqual((review["source"], review["hours"]), ("hand", 2.25))
        actual = section(self.ticket_page(ticket_id), "actual")
        self.assertIn("2.25", actual)
        self.assertIn("authoritative", actual)
        self.assertNotIn("review rounds", actual)

    def test_ticket_without_usage_renders(self):
        ticket_id = self.issue("Nothing yet")
        page = self.ticket_page(ticket_id)
        self.assertIn("Nothing yet", page)
        self.assertEqual(page.count("no usage in this period"), 3)
        self.assertIn("$0.00", page)

    def test_effort_post_saves_clears_and_deletes(self):
        ticket_id = self.issue("Hours")
        resp = self.post_effort(ticket_id, {"review_hours": "1.5", "by_hand_hours": "3"})
        self.assertEqual(resp.status_code, 303, resp.text)
        self.assertTrue(resp.headers["location"].startswith(f"/tickets/{ticket_id}?msg=effort-saved&start="))
        stored = self.effort(ticket_id)
        self.assertEqual((stored["review_hours"], stored["by_hand_hours"]), (1.5, 3.0))
        page = self.client.get(resp.headers["location"], auth=("u", "p")).text
        effort = section(page, "effort")
        self.assertIn("Hours saved.", page)
        self.assertIn('value="1.5"', effort)
        self.assertIn('value="3"', effort)
        self.assertIn(stored["entered_at"].strftime("%Y-%m-%d"), effort)
        self.assertEqual(self.post_effort(ticket_id, {"review_hours": "", "by_hand_hours": "3"}).status_code, 303)
        stored = self.effort(ticket_id)
        self.assertEqual((stored["review_hours"], stored["by_hand_hours"]), (None, 3.0))
        self.assertEqual(self.post_effort(ticket_id, {"review_hours": " ", "by_hand_hours": ""}).status_code, 303)
        self.assertIsNone(self.effort(ticket_id))
        self.assertEqual(self.post_effort(999999, {"review_hours": "1"}).status_code, 404)

    def test_effort_post_validates(self):
        ticket_id = self.issue("Hours")
        with self.app.state.pool.connection() as conn:
            queries.set_ticket_effort(conn, ticket_id, 1.0, None)
        for bad in ("abc", "-1", "1000.5", "nan", "inf", "1_0", "\u0661", "1e2", "+1", ".5"):
            resp = self.post_effort(ticket_id, {"review_hours": "2", "by_hand_hours": bad})
            self.assertEqual(resp.status_code, 400, bad)
            self.assertIn("1,000", resp.text)
            self.assertIn("Hours", resp.text)
            self.assertEqual(self.effort(ticket_id)["review_hours"], 1.0)
        self.assertEqual(self.post_effort(ticket_id, {"review_hours": "0", "by_hand_hours": "1000"}).status_code,
                         303)
        self.assertEqual(self.post_effort(ticket_id, {"review_hours": "-0", "by_hand_hours": " 2.50 "}).status_code,
                         303)
        stored = self.effort(ticket_id)
        self.assertEqual((repr(stored["review_hours"]), stored["by_hand_hours"]), ("0.0", 2.5))

    def test_effort_post_auth(self):
        ticket_id = self.issue("Hours")
        data = {"review_hours": "1"}
        self.assertEqual(self.post_effort(ticket_id, data, auth=None).status_code, 401)
        self.assertEqual(self.post_effort(ticket_id, data, auth=("u", "wrong")).status_code, 401)
        for headers in ({}, {"Origin": "https://evil.example"}, {"Referer": "https://evil.example/x"}):
            self.assertEqual(self.post_effort(ticket_id, data, headers=headers).status_code, 403, headers)
        self.assertIsNone(self.effort(ticket_id))
        self.assertIn("<form", section(self.ticket_page(ticket_id), "effort"))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ReadOnlyTicketTest(EstimatesCase):
    password = None

    def test_effort_is_read_only_without_password(self):
        ticket_id = self.issue("Hours")
        resp = self.client.post(f"/tickets/{ticket_id}/effort", data={"review_hours": "1"}, headers=SAME_ORIGIN)
        self.assertEqual(resp.status_code, 403)
        page = self.client.get(f"/tickets/{ticket_id}")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("<form", page.text)
        self.assertIn("read-only", section(page.text, "effort"))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class SliceCorrectionPageTest(EstimatesCase):
    """The ticket page's session actions (docs/prd/session-corrections.md C1-C4, U1, U2). acme/widgets #12 has one
       slice: client `client_id`, session s1 (with a git remote), one call."""
    RANGE = {"start": "2026-10-01", "end": "2026-11-30", "agent": "claude"}

    def setUp(self):
        super().setUp()
        self.a = self.sql("SELECT ticket_id FROM tickets WHERE ticket = '#12'")["ticket_id"]

    def key(self, session_id="s1", from_ticket_id=None, current=None, client_id=None):
        return {"client_id": str(client_id or self.client_id), "session_id": session_id,
                "from_ticket_id": str(from_ticket_id or self.a), "current_ticket_id": str(current or self.a)}

    def post(self, action, data, page=None, auth=("u", "p"), headers=SAME_ORIGIN):
        return self.client.post(f"/tickets/{page or self.a}/slices/{action}", data=data, auth=auth, headers=headers,
                                follow_redirects=False)

    def page(self, ticket_id):
        resp = self.client.get(f"/tickets/{ticket_id}", auth=("u", "p"))
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.text

    def rows(self):
        """(ticket_id, reported_ticket_id, wasted) by usage id, without the GitLab project's u2."""
        with self.app.state.pool.connection() as conn:
            return {r["usage_id"]: (r["ticket_id"], r["reported_ticket_id"], r["wasted"]) for r in conn.execute(
                "SELECT usage_id, ticket_id, reported_ticket_id, wasted FROM usage WHERE usage_id <> 'u2'")}

    def ticket_id(self, name):
        found = self.sql("SELECT ticket_id FROM tickets WHERE project_id = %s AND ticket = %s", self.gh, name)
        return found and found["ticket_id"]

    def assert_done(self, resp, flash, ticket_id=None):
        """The 303 back to the ticket page with `flash` and the filters; the page it leads to."""
        self.assertEqual(resp.status_code, 303, resp.text)
        location = resp.headers["location"]
        self.assertTrue(location.startswith(f"/tickets/{ticket_id or self.a}?msg={flash}&"), location)
        for part in ("start=2026-10-01", "end=2026-11-30", "agent=claude"):
            self.assertIn(part, location)
        return self.client.get(location, auth=("u", "p")).text

    def slice_row(self, page, name="sessions"):
        found = re.search(r'<tr data-slice=.*?</tr>', section(page, name) or "", re.S)
        return found and found.group(0)

    def test_sessions_table(self):
        page = self.page(self.a)
        sessions = section(page, "sessions")
        self.assertIsNotNone(sessions)
        self.assertRegex(sessions, r'<caption class="sr-only">[^<]*Sessions[^<]*</caption>')
        row = self.slice_row(page)
        for text in ("dev@laptop", "claude", "2026-11-18 10:01 UTC", "2.0K", "$0.50"):
            self.assertIn(text, row)
        for action in ("reassign", "wasted"):
            form = re.search(rf'<form[^>]*action="/tickets/{self.a}/slices/{action}".*?</form>', row, re.S).group(0)
            self.assertNotIn("data-confirm", form)
            for name, value in self.key().items():
                self.assertIn(f'<input type="hidden" name="{name}" value="{value}">', form)
        self.assertRegex(row, r'<input[^>]*name="ticket"[^>]*aria-label="[^"]+"')
        self.assertIn(">mark wasted</button>", row)
        self.assertNotIn("moved from", row)
        self.assertIsNone(section(page, "moved-away"))

    def test_sessions_table_is_capped(self):
        self.sync(body(str(self.client_id), sessions=[session("s7", "12")], usage=[usage("u7", "s7", "12")]))
        with mock.patch.object(queries, "SLICES_SHOWN", 1):
            sessions = section(self.page(self.a), "sessions")
        self.assertEqual(len(re.findall(r'<tr data-slice=', sessions)), 1)
        self.assertIn("newest 1 of 2 sessions", sessions)
        self.assertNotIn("newest", section(self.page(self.a), "sessions"))

    def test_forms_keep_the_filters(self):
        resp = self.client.get(f"/tickets/{self.a}", params=self.RANGE, auth=("u", "p"))
        forms = re.findall(r'<form.*?</form>', section(resp.text, "sessions"), re.S)
        self.assertEqual(len(forms), 2)
        for form in forms:
            for name, value in self.RANGE.items():
                self.assertIn(f'<input type="hidden" name="{name}" value="{value}">', form)

    def test_reassign_and_undo(self):
        # C1 (subagents follow), C2 (normalized, created if missing), C3 (undo), C6 (audit), U1, U2.
        self.sync(body(str(self.client_id), sessions=[{**session("sub", "12"), "parent_id": "s1"}],
                       usage=[{**usage("u5", "sub", "12"), "is_subagent": 1}]))
        self.assertIsNone(self.ticket_id("#40"))
        page = self.assert_done(self.post("reassign", {**self.key(), "ticket": " 40 ", **self.RANGE}), "slice-moved")
        b = self.ticket_id("#40")
        self.assertIsNotNone(b)
        self.assertEqual(self.sql("SELECT validation_status FROM tickets WHERE ticket_id = %s", b)["validation_status"],
                         "pending")
        self.assertEqual(self.rows(), {"u1": (b, self.a, False), "u5": (b, self.a, False)})
        self.assertIn("ok: Session moved", page)
        self.assertIsNone(self.slice_row(page))
        moved = section(page, "moved-away")
        self.assertIsNotNone(moved)
        self.assertRegex(moved, r'<caption class="sr-only">[^<]+</caption>')
        self.assertRegex(moved, rf'moved to <a href="/tickets/{b}[^"]*">#40</a>')
        undo = re.search(rf'<form[^>]*action="/tickets/{self.a}/slices/reassign".*?</form>', moved, re.S).group(0)
        self.assertIn(">undo</button>", undo)
        self.assertIn(f'<input type="hidden" name="current_ticket_id" value="{b}">', undo)
        target = self.page(b)
        self.assertRegex(self.slice_row(target), rf'moved from <a href="/tickets/{self.a}[^"]*">#12</a>')
        self.assertIn("4.0K", self.slice_row(target))     # the subagent's tokens are in the slice
        event = self.sql("SELECT old_ticket_id, new_ticket_id, wasted, set_by FROM slice_correction_events")
        self.assertEqual(event, {"old_ticket_id": self.a, "new_ticket_id": b, "wasted": False, "set_by": "u"})
        # Undo from the reported ticket's page, with the form's own fields.
        fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', undo))
        page = self.assert_done(self.post("reassign", fields), "slice-unmoved")
        self.assertEqual(self.rows(), {"u1": (self.a, self.a, False), "u5": (self.a, self.a, False)})
        self.assertIsNone(section(page, "moved-away"))
        self.assertEqual(self.sql("SELECT COUNT(*) AS n FROM slice_corrections")["n"], 0)
        # Typing the reported ticket's own name (from the target's page) is an undo too.
        self.post("reassign", {**self.key(), "ticket": "40"})
        self.assert_done(self.post("reassign", {**self.key(current=b), "ticket": "#12", **self.RANGE}, page=b),
                         "slice-unmoved", b)
        self.assertEqual(self.rows()["u1"], (self.a, self.a, False))

    def test_untracked_is_a_valid_target(self):
        self.assert_done(self.post("reassign", {**self.key(), "ticket": "UNTRACKED", **self.RANGE}), "slice-moved")
        untracked = self.sql("SELECT ticket_id, validation_status FROM tickets WHERE project_id = %s AND "
                             "ticket = 'UNTRACKED'", self.gh)
        self.assertEqual(untracked["validation_status"], "none")
        self.assertEqual(self.rows()["u1"][0], untracked["ticket_id"])

    def test_stale_or_unknown_slice(self):
        for fields in (self.key(session_id="nope"), self.key(current=self.issue("other")),
                       self.key(client_id=uuid.uuid4()), self.key(from_ticket_id=999999)):
            self.assert_done(self.post("reassign", {**fields, "ticket": "40", **self.RANGE}), "slice-unknown")
            self.assert_done(self.post("wasted", {**fields, "wasted": "1", **self.RANGE}), "slice-unknown")
        self.assertEqual(self.rows()["u1"], (self.a, self.a, False))
        self.assertIsNone(self.ticket_id("#40"))             # nothing written, not even the target ticket

    def test_target_is_in_the_reported_tickets_project(self):
        # C2: a name another project uses still resolves in this one.
        self.assert_done(self.post("reassign", {**self.key(), "ticket": "PROJ-7", **self.RANGE}), "slice-moved")
        moved_to = self.rows()["u1"][0]
        self.assertEqual(self.sql("SELECT project_id FROM tickets WHERE ticket_id = %s", moved_to)["project_id"],
                         self.gh)

    def test_wasted_toggle(self):
        # C4
        page = self.assert_done(self.post("wasted", {**self.key(), "wasted": "1", **self.RANGE}), "slice-wasted")
        self.assertEqual(self.rows()["u1"], (self.a, self.a, True))
        row = self.slice_row(page)
        self.assertIn(">not wasted</button>", row)
        self.assertIn('<input type="hidden" name="wasted" value="0">', row)
        self.assertIn('<span class="badge', row)
        self.assert_done(self.post("wasted", {**self.key(), "wasted": "0", **self.RANGE}), "slice-unwasted")
        self.assertEqual(self.rows()["u1"], (self.a, self.a, False))
        self.assertEqual(self.sql("SELECT COUNT(*) AS n FROM slice_correction_events")["n"], 2)

    def test_blank_or_long_name_is_a_400(self):
        for name in ("", "   ", "x" * 257):
            resp = self.post("reassign", {**self.key(), "ticket": name, **self.RANGE})
            self.assertEqual(resp.status_code, 400, name)
            self.assertIn('role="alert">error: ', resp.text)
            row = self.slice_row(resp.text)
            self.assertRegex(row, r'<input[^>]*name="ticket"[^>]*aria-invalid="true"')
            self.assertIn('<input type="hidden" name="start" value="2026-10-01">', row)
        self.assertEqual(self.rows()["u1"], (self.a, self.a, False))
        self.assertNotIn("aria-invalid", self.page(self.a))

    def test_malformed_key_is_a_400(self):
        good = {**self.key(), "ticket": "40"}
        for bad in ({"client_id": "not-a-uuid"}, {"from_ticket_id": "x"}, {"current_ticket_id": "1.5"},
                    {"session_id": ""}, {"from_ticket_id": "99999999999"}, {"client_id": ""}):
            self.assertEqual(self.post("reassign", {**good, **bad}).status_code, 400, bad)
            self.assertEqual(self.post("wasted", {**good, **bad, "wasted": "1"}).status_code, 400, bad)
        for wasted in ("", "yes", "2"):
            self.assertEqual(self.post("wasted", {**good, "wasted": wasted}).status_code, 400, wasted)
        self.assertEqual(self.post("wasted", {**good, "wasted": "1"}, page=999999).status_code, 404)
        self.assertEqual(self.rows()["u1"], (self.a, self.a, False))

    def test_reassign_takes_the_client_lock_before_the_target_ticket(self):
        # C5b: a sync takes the client's corrections lock, then upserts tickets; the route must take them in the
        # same order, or the two deadlock. While the lock is held elsewhere the route waits holding no tickets lock.
        with self.app.state.pool.connection() as holder:
            queries.lock_client_corrections(holder, self.client_id)
            result = {}
            worker = threading.Thread(target=lambda: result.update(
                resp=self.post("reassign", {**self.key(), "ticket": "41", **self.RANGE})))
            worker.start()
            with self.app.state.pool.connection() as probe:
                for _ in range(100):
                    waiting = probe.execute(
                        """SELECT pid FROM pg_stat_activity
                           WHERE wait_event_type = 'Lock' AND wait_event = 'advisory' AND pid <> pg_backend_pid()""").fetchone()
                    if waiting:
                        break
                    probe.commit()  # pg_stat_activity is a snapshot per transaction
                    time.sleep(0.05)
                self.assertIsNotNone(waiting, "the route never waited for the client's lock")
                held = probe.execute("""SELECT 1 FROM pg_locks WHERE pid = %s AND relation = 'tickets'::regclass
                                          AND mode = 'RowExclusiveLock'""",
                                     (waiting["pid"],)).fetchone()
                self.assertIsNone(held, "the route locked tickets before the client's lock")
            holder.commit()
            worker.join(10)
        self.assert_done(result["resp"], "slice-moved")
        self.assertEqual(self.rows()["u1"], (self.ticket_id("#41"), self.a, False))

    def test_slice_without_a_remote(self):
        # C2b: "waiting for git remote", and both routes refuse without writing.
        cid = str(uuid.uuid4())
        self.sync(body(cid, sessions=[session("s7", "12", remote=None)], usage=[usage("u7", "s7", "12")]))
        local = self.sql("SELECT ticket_id FROM usage WHERE usage_id = 'u7'")["ticket_id"]
        row = self.slice_row(self.page(local))
        self.assertIn("waiting for git remote", row)
        self.assertNotIn("<form", row)
        key = self.key(session_id="s7", from_ticket_id=local, current=local, client_id=cid)
        shown = self.assert_done(self.post("reassign", {**key, "ticket": "40", **self.RANGE}, page=local),
                                 "slice-no-remote", local)
        self.assertIn("has no git remote yet", shown)  # the refusal is shown, as an error
        self.assert_done(self.post("wasted", {**key, "wasted": "1", **self.RANGE}, page=local), "slice-no-remote",
                         local)
        self.assertEqual(self.rows()["u7"], (local, local, False))
        self.assertIsNone(self.sql("SELECT ticket_id FROM tickets WHERE ticket = '40'"))

    def test_editor_required(self):
        data = {**self.key(), "ticket": "40", "wasted": "1"}
        for action in ("reassign", "wasted"):
            self.assertEqual(self.post(action, data, auth=None).status_code, 401)
            for headers in ({}, {"Origin": "https://evil.example"}):
                self.assertEqual(self.post(action, data, headers=headers).status_code, 403, headers)
        self.assertEqual(self.rows()["u1"], (self.a, self.a, False))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ReadOnlySliceTest(EstimatesCase):
    password = None

    def test_no_actions_without_password(self):
        ticket_id = self.sql("SELECT ticket_id FROM tickets WHERE ticket = '#12'")["ticket_id"]
        resp = self.client.post(f"/tickets/{ticket_id}/slices/wasted", headers=SAME_ORIGIN, data={"wasted": "1"})
        self.assertEqual(resp.status_code, 403)
        sessions = section(self.client.get(f"/tickets/{ticket_id}").text, "sessions")
        self.assertIn("dev@laptop", sessions)
        self.assertNotIn("<form", sessions)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class SettingsWithoutSecretKeyTest(SettingsCase):
    secret_key = None

    def test_token_needs_secret_key(self):
        page = self.client.get(f"/projects/{self.gh}/settings", auth=("u", "p"))
        self.assertIn("SECRET_KEY", page.text)
        self.assertIn("disabled", page.text)
        resp, _ = self.post(self.gh, "token", {"token": RAW_TOKEN})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("SECRET_KEY", resp.text)
        self.assertNotIn("S3cretTokenValue", resp.text)
        self.assertIsNone(self.project(self.gh)["token_enc"])
        self.assertEqual(self.seen_auth, [])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ReadOnlySettingsTest(SettingsCase):
    password = None

    def test_read_only_without_password(self):
        page = self.client.get(f"/projects/{self.gh}/settings")
        self.assertEqual(page.status_code, 200)
        self.assertIn("read-only", page.text)
        self.assertNotIn("<form", page.text)
        page = self.client.get("/settings")
        self.assertEqual(page.status_code, 200)
        self.assertIn("read-only", page.text)
        self.assertNotIn("<form", page.text)
        self.assertEqual(self.client.post("/settings", data={"hourly_rate": "5"}, headers=SAME_ORIGIN).status_code,
                         403)
        for action in SETTINGS_ACTIONS:
            resp = self.client.post(f"/projects/{self.gh}/settings/{action}", data={"enabled": "1"},
                                    headers=SAME_ORIGIN)
            self.assertEqual(resp.status_code, 403)
        self.assertFalse(self.project(self.gh)["estimates_enabled"])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class LoginThrottleTest(DatabaseCase):
    """Failed logins slow down per IP (docs/prd/dashboard-login.md R1, R3-R5, R9); requests come from IP."""
    IP = "203.0.113.9"

    def setUp(self):
        super().setUp()
        self.lifespan_client, self.client = self.client, TestClient(self.app, client=(self.IP, 50000))

    def tearDown(self):
        self.client = self.lifespan_client
        super().tearDown()

    def settings(self, url):
        return Settings(database_url=url, api_keys={"k1": "alice"}, validate_interval=0, train_check_seconds=0,
                        dashboard_user="u", dashboard_password="p")

    def form(self, password, user="u"):
        return self.client.post("/login", data={"user": user, "password": password}, headers=SAME_ORIGIN,
                                follow_redirects=False)

    def basic(self, password, user="u"):
        return self.client.get("/api/v1/summary", auth=(user, password))

    def sql(self, query, params=()):
        with self.app.state.pool.connection() as conn:
            cur = conn.execute(query, params)
            return cur.fetchall() if query.lstrip().startswith("SELECT") else cur

    def failures(self):
        rows = self.sql("SELECT failures FROM login_failures WHERE ip = %s", (self.IP,))
        return rows[0]["failures"] if rows else None

    def allow_now(self):
        self.sql("UPDATE login_failures SET next_at = now() - interval '1 second'")

    def throttle(self):
        """Three failures, form and basic mixed (R1): the next attempt waits."""
        self.assertEqual(self.form("wrong").status_code, 401)
        self.assertEqual(self.form("wrong", user="nope").status_code, 401)
        self.assertEqual(self.basic("wrong").status_code, 401)
        self.assertEqual(self.failures(), 3)

    def test_what_counts(self):
        # R1: missing credentials, a malformed header and a bad cookie don't count.
        self.assertEqual(self.client.get("/api/v1/summary").status_code, 401)
        self.assertEqual(self.client.get("/api/v1/summary", headers={"Authorization": "Basic !!!"}).status_code, 401)
        self.assertEqual(self.client.get("/api/v1/summary", headers={"Authorization": "Basic"}).status_code, 401)
        self.client.cookies.set(SESSION_COOKIE, "1.bad")
        self.assertEqual(self.client.get("/api/v1/summary").status_code, 401)
        self.client.cookies.clear()
        self.assertIsNone(self.failures())
        self.throttle()
        self.assertEqual(self.form("wrong").status_code, 429)
        self.assertEqual(self.basic("wrong").status_code, 429)
        self.assertEqual(self.failures(), 3)  # throttled attempts don't count either

    def test_right_password_refused_while_throttled(self):
        # R3: refused without checking the credentials, count unchanged.
        self.throttle()
        resp = self.form("p")
        self.assertEqual(resp.status_code, 429)
        self.assertIn("too many failed logins; try again in", resp.text)
        self.assertIn('value="u"', resp.text)
        self.assertNotIn("set-cookie", resp.headers)
        resp = self.basic("p")
        self.assertEqual(resp.status_code, 429)
        self.assertRegex(resp.headers["retry-after"], r"^\d+$")
        self.assertGreaterEqual(int(resp.headers["retry-after"]), 1)
        self.assertEqual(self.failures(), 3)

    def test_allowed_after_next_at_and_success_resets(self):
        # R2, R4
        self.throttle()
        self.allow_now()
        resp = self.form("p")
        self.assertEqual(resp.status_code, 303)
        self.assertIsNone(self.failures())
        self.client.cookies.clear()
        self.throttle()
        self.allow_now()
        self.assertEqual(self.basic("p").status_code, 200)
        self.assertIsNone(self.failures())

    def test_cookie_works_while_throttled(self):
        # R5
        self.throttle()
        self.client.cookies.set(SESSION_COOKIE, make_session(session_key(self.settings(TEST_DB)), time.time()))
        self.assertEqual(self.client.get("/api/v1/summary").status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.failures(), 3)

    def test_cap_warning_logged_once(self):
        # R9: one warning when the delay first reaches the cap, with the IP only.
        self.sql("INSERT INTO login_failures (ip, failures, last_at, next_at) VALUES (%s, 10, now(), now())", (self.IP,))
        with self.assertLogs("ticket_tracker.auth", "WARNING") as logs:
            for _ in range(3):  # failures 11 (256 s), 12 (300 s: the cap), 13 (300 s)
                self.assertEqual(self.form("s3cret-guess", user="intruder").status_code, 401)
                self.allow_now()
        self.assertEqual(self.failures(), 13)
        self.assertEqual(len(logs.records), 1, logs.output)
        self.assertIn(self.IP, logs.output[0])
        self.assertNotIn("s3cret-guess", logs.output[0])
        self.assertNotIn("intruder", logs.output[0])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class CredentialsTest(DatabaseCase):
    """Dashboard API keys (docs/prd/api-credentials.md)."""

    def create_key(self, name, key):
        with self.app.state.pool.connection() as conn:
            return queries.create_api_key(conn, name, key, "u")

    def revoke(self, key_id):
        with self.app.state.pool.connection() as conn:
            self.assertTrue(queries.revoke_api_key(conn, key_id))

    def post_sync(self, cid, key, cost=0.5):
        return self.client.post("/api/v1/sync", json=body(cid, sessions=[session("s1", "12")],
                                                          usage=[usage("u1", "s1", "12", cost=cost)]),
                                headers={"Authorization": f"Bearer {key}"})

    def client_row(self, cid):
        with self.app.state.pool.connection() as conn:
            return conn.execute("SELECT api_key_id, api_key_name FROM clients WHERE client_id = %s",
                                (cid,)).fetchone()

    def test_dashboard_key_syncs_until_revoked(self):  # K5
        row = self.create_key("laptop", "tt_dash")
        cid = str(uuid.uuid4())
        resp = self.post_sync(cid, "tt_dash")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(tuple(self.client_row(cid).values()), (row["key_id"], "laptop"))
        self.revoke(row["key_id"])
        resp = self.post_sync(cid, "tt_dash")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.headers["www-authenticate"], "Bearer")
        self.assertEqual(self.post_sync(str(uuid.uuid4()), "k1").status_code, 200)  # the env key still works
        self.assertEqual(self.post_sync(str(uuid.uuid4()), "unknown").status_code, 401)

    def test_key_revoked_after_the_check_writes_nothing(self):  # K5: the key is re-checked in ingest's transaction
        row = self.create_key("laptop", "tt_dash")
        self.revoke(row["key_id"])
        cid = str(uuid.uuid4())
        with mock.patch.object(queries, "api_key_by_hash", return_value=("laptop", row["key_id"])):  # checked before
            resp = self.post_sync(cid, "tt_dash")
        self.assertEqual(resp.status_code, 401, resp.text)
        self.assertIsNone(self.client_row(cid))
        with self.app.state.pool.connection() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM usage WHERE usage_id = 'u1'").fetchone())

    def test_sync_commits_before_the_estimates(self):  # K6: reading the active keys mustn't defer ingest's commit
        from app import sync
        states = []

        def spy(conn, settings, project_ids):
            states.append(conn.info.transaction_status)
            return []

        with mock.patch.object(sync, "_estimates", spy):
            self.assertEqual(self.post_sync(str(uuid.uuid4()), "k1").status_code, 200)
        self.assertEqual(states, [psycopg.pq.TransactionStatus.IDLE])

    def test_only_dashboard_shaped_keys_reach_the_database(self):
        with mock.patch.object(queries, "api_key_by_hash", wraps=queries.api_key_by_hash) as lookup:
            self.assertEqual(self.post_sync(str(uuid.uuid4()), "unknown").status_code, 401)
            self.assertEqual(self.post_sync(str(uuid.uuid4()), "tt_" + "x" * 200).status_code, 401)
            lookup.assert_not_called()
            self.assertEqual(self.post_sync(str(uuid.uuid4()), "tt_unknown").status_code, 401)
            lookup.assert_called_once()

    def test_revoking_a_dashboard_key_frees_its_clients(self):  # K6
        a, b = self.create_key("a", "tt_a"), self.create_key("b", "tt_b")
        cid = str(uuid.uuid4())
        self.assertEqual(self.post_sync(cid, "tt_a").status_code, 200)
        self.assertEqual(self.post_sync(cid, "tt_b", cost=0).status_code, 403)
        self.assertEqual(self.post_sync(cid, "k1", cost=0).status_code, 403)  # an env key can't take it either
        self.revoke(a["key_id"])
        resp = self.post_sync(cid, "tt_b", cost=0.25)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(tuple(self.client_row(cid).values()), (b["key_id"], "b"))

    def test_env_bound_client_is_kept_from_dashboard_keys(self):  # K6, the other way round
        self.create_key("b", "tt_b")
        cid = str(uuid.uuid4())
        self.assertEqual(self.post_sync(cid, "k1").status_code, 200)
        self.assertEqual(self.post_sync(cid, "tt_b").status_code, 403)


NEW_KEY = re.compile(r"tt_[A-Za-z0-9_-]{43}")


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class CredentialsPageTest(SettingsCase):
    """The credentials tab (docs/prd/api-credentials.md K2-K4, T2-T4), logged in as the editor `u`."""

    def create(self, name):
        return self.client.post("/settings/credentials", data={"name": name}, auth=("u", "p"), headers=SAME_ORIGIN)

    def revoke(self, key_id):
        return self.client.post(f"/settings/credentials/{key_id}/revoke", auth=("u", "p"), headers=SAME_ORIGIN,
                                follow_redirects=False)

    def rows(self):
        with self.app.state.pool.connection() as conn:
            return conn.execute("SELECT * FROM api_keys ORDER BY created_at").fetchall()

    def name_input(self, page):
        found = re.search(r'<input[^>]*\bname="name"[^>]*>', page)
        self.assertIsNotNone(found, "no name input")
        return found.group(0)

    def test_create_shows_the_key_once(self):  # K1, K2
        resp = self.create("laptop")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.headers["cache-control"], "no-store")
        keys = set(NEW_KEY.findall(resp.text))
        self.assertEqual(len(keys), 1, keys)
        key = keys.pop()
        self.assertIn("TICKET_TRACKER_SYNC_URL=http://testserver\n", resp.text)
        self.assertIn(f"TICKET_TRACKER_SYNC_KEY={key}", resp.text)
        self.assertIn('"sync_url": "http://testserver"', resp.text)
        self.assertIn(f'"sync_api_key": "{key}"', resp.text)
        self.assertIn("won't be shown again", resp.text)
        [row] = self.rows()
        self.assertEqual((row["name"], row["created_by"], row["revoked_at"]), ("laptop", "u", None))
        self.assertEqual(row["key_hash"], key_hash(key))
        self.assertEqual(row["key_id"], key_id(key))
        self.assertFalse(any(key in str(v) for v in row.values()), row)  # only its hash and fingerprint
        # A copy button per block (key, env lines, config.json), each naming a <pre> on the page, plus a live status.
        targets = re.findall(r'<button type="button" data-copy="([\w-]+)"[^>]*>copy</button>', resp.text)
        self.assertEqual(targets, ["new-key", "new-key-env", "new-key-json"])
        for target in targets:
            self.assertRegex(resp.text, rf'<pre id="{target}">')
        self.assertIn('id="copy-status" role="status"', resp.text)
        # The acknowledgement leaves the page by a GET, which never shows the key again.
        ack = re.search(r'<form method="get" action="/settings/credentials"[^>]*>(.*?)</form>', resp.text, re.S)
        self.assertIsNotNone(ack, "no acknowledgement form")
        self.assertIn('name="msg" value="key-copied"', ack.group(1))
        self.assertIn("I've copied it", ack.group(1))
        page = self.client.get("/settings/credentials?msg=key-copied", auth=("u", "p"))
        self.assertEqual(page.status_code, 200)
        self.assertIn("is no longer shown", page.text)
        self.assertIn("laptop", page.text)
        self.assertNotIn(key, page.text)
        self.assertEqual(NEW_KEY.findall(page.text), [])
        self.assertNotIn("no-store", page.headers.get("cache-control", ""))
        sync = self.client.post("/api/v1/sync", json=body(str(uuid.uuid4())),
                                headers={"Authorization": f"Bearer {key}"})
        self.assertEqual(sync.status_code, 200, sync.text)

    def test_plain_http_sync_url_is_flagged(self):
        # testserver over http: clients would send the key unencrypted. Localhost and https are fine.
        self.assertIn("opened over plain http", self.create("remote").text)
        for base in ("http://localhost", "https://tracker.example"):
            resp = self.client.post(f"{base}/settings/credentials", data={"name": base.split("/")[2]},
                                    auth=("u", "p"), headers={"Origin": base})
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertIn(f"TICKET_TRACKER_SYNC_URL={base}\n", resp.text)
            self.assertNotIn("opened over plain http", resp.text, base)

    def test_create_trims_the_name(self):
        self.assertEqual(self.create("  ci-runner.01@home  ").status_code, 200)
        self.assertEqual([r["name"] for r in self.rows()], ["ci-runner.01@home"])

    def test_invalid_names_are_400(self):  # K3
        self.assertEqual(self.create("Laptop").status_code, 200)
        for name in ("", "   ", "x" * 65, "bad name", "a/b", "café", "laptop", "LAPTOP", "ALICE", "alice"):
            resp = self.create(name)
            self.assertEqual(resp.status_code, 400, name)
            self.assertIn('role="alert">error: ', resp.text, name)
            self.assertIn('aria-invalid="true"', self.name_input(resp.text), name)
            self.assertNotIn("no-store", resp.headers.get("cache-control", ""), name)
            self.assertEqual(NEW_KEY.findall(resp.text), [], name)
            self.assertEqual(len(self.rows()), 1, name)
        self.assertEqual(self.create("x" * 64).status_code, 200)
        page = self.client.get("/settings/credentials", auth=("u", "p")).text
        self.assertNotIn("aria-invalid", self.name_input(page))

    def test_duplicate_name_race_is_400(self):  # K3: the unique index catches what the check missed
        self.assertEqual(self.create("laptop").status_code, 200)
        with mock.patch("app.main.queries.active_api_key_names", return_value=[]),                 mock.patch("app.main.queries.create_api_key", wraps=queries.create_api_key) as insert:
            resp = self.create("laptop")
        insert.assert_called_once()  # past the name check: the index is what refused it
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertIn('aria-invalid="true"', self.name_input(resp.text))
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.create("desktop").status_code, 200)  # the pooled connection is still usable

    def test_a_revoked_name_can_be_reused(self):
        self.create("laptop")
        self.assertEqual(self.revoke(self.rows()[0]["key_id"]).status_code, 303)
        self.assertEqual(self.create("laptop").status_code, 200)

    def test_revoke(self):  # K4
        self.create("laptop")
        kid = self.rows()[0]["key_id"]
        resp = self.revoke(kid)
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], "/settings/credentials?msg=key-revoked")
        self.assertIsNotNone(self.rows()[0]["revoked_at"])
        page = self.client.get(resp.headers["location"], auth=("u", "p")).text
        self.assertIn('role="status">ok: Key revoked;', page)
        self.assertNotIn(f'action="/settings/credentials/{kid}/revoke"', page)
        for other in (kid, key_id("k1"), "nope"):  # again, the env key, an unknown id
            resp = self.revoke(other)
            self.assertEqual(resp.status_code, 303, other)
            self.assertEqual(resp.headers["location"], "/settings/credentials?msg=key-unknown", other)
        page = self.client.get("/settings/credentials?msg=key-unknown", auth=("u", "p")).text
        self.assertIn('role="alert">error: ', page)

    def test_writes_need_the_editor(self):  # T4
        for path in ("/settings/credentials", "/settings/credentials/x/revoke"):
            self.assertEqual(self.client.post(path, data={"name": "a"}, headers=SAME_ORIGIN).status_code, 401, path)
            resp = self.client.post(path, data={"name": "a"}, auth=("u", "p"),
                                    headers={"Origin": "https://evil.example"})
            self.assertEqual(resp.status_code, 403, path)
        self.assertEqual(self.rows(), [])

    def test_viewer_redirects_to_login(self):  # T4
        resp = self.client.get("/settings/credentials", follow_redirects=False)
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], "/login?next=%2Fsettings%2Fcredentials")

    def table(self, page, caption):
        found = re.search(rf"<table[^>]*>\s*<caption[^>]*>{caption}</caption>(.*?)</table>", page, re.S)
        self.assertIsNotNone(found, caption)
        return found.group(1)

    def row(self, table, text):
        found = [r for r in re.findall(r"<tr[^>]*>.*?</tr>", table, re.S) if text in r]
        self.assertEqual(len(found), 1, (text, table))
        return found[0]

    def test_keys_table(self):  # T2
        self.create("old")
        old = self.rows()[0]["key_id"]
        self.revoke(old)
        with self.app.state.pool.connection() as conn:  # a client still bound to the revoked key
            conn.execute("INSERT INTO clients (client_id, api_key_name, api_key_id, last_seen) "
                         "VALUES (%s, 'old', %s, '2026-03-04 05:06+00')", (str(uuid.uuid4()), old))
        self.create("laptop")
        new = self.rows()[1]["key_id"]
        keys = self.table(self.client.get("/settings/credentials", auth=("u", "p")).text, "API keys")
        # Client counts and last use come from one place for both sources.
        self.assertIn("<td>1</td>", self.row(keys, ">old<"))
        self.assertIn("2026-03-04 05:06 UTC", self.row(keys, ">old<"))
        self.assertIn("<td>0</td>", self.row(keys, "laptop"))
        env = self.row(keys, "alice")
        self.assertIn("API_KEYS", env)
        self.assertNotIn(key_id("k1"), keys)  # an env key's fingerprint is an unsalted hash of a hand-picked key
        self.assertIn("<td>1</td>", env)  # the client synced in setUp
        self.assertNotIn("<form", env)
        laptop = self.row(keys, "laptop")
        self.assertIn("dashboard", laptop)
        self.assertIn("by u", laptop)
        self.assertIn(">active<", laptop)
        self.assertIn(f'action="/settings/credentials/{new}/revoke"', laptop)
        self.assertIn("data-confirm=", laptop)
        revoked = self.row(keys, ">old<")
        self.assertIn('class="muted"', revoked)
        self.assertIn("revoked 20", revoked)
        self.assertNotIn("<form", revoked)
        self.assertLess(keys.index("laptop"), keys.index(">old<"))  # active first

    def test_clients_table(self):  # T3
        self.create("laptop")
        dash = self.rows()[0]
        with self.app.state.pool.connection() as conn:
            [env_client] = [r["client_id"] for r in conn.execute("SELECT client_id FROM clients")]
            revoked, removed, unbound = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            conn.execute("""INSERT INTO clients (client_id, user_name, host, api_key_name, api_key_id) VALUES
                            (%s, 'bob', 'box', 'laptop', %s), (%s, 'carol', 'pc', 'gone', 'deadbeefdeadbeef'),
                            (%s, 'dan', 'old', NULL, NULL)""", (revoked, dash["key_id"], removed, unbound))
        self.revoke(dash["key_id"])
        clients = self.table(self.client.get("/settings/credentials", auth=("u", "p")).text, "Clients")
        row = self.row(clients, str(env_client)[:8])
        self.assertIn("dev@laptop", row)
        self.assertIn("alice", row)
        self.assertIn(">active<", row)
        self.assertNotIn(str(env_client), row)  # only the first 8 characters
        self.assertIn(">revoked<", self.row(clients, "bob@box"))
        self.assertIn(">removed<", self.row(clients, "carol@pc"))
        self.assertNotIn("removed", self.row(clients, "dan@old"))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ReadOnlyCredentialsTest(SettingsCase):
    password = None

    def test_read_only_without_password(self):  # T4
        with self.app.state.pool.connection() as conn:
            row = queries.create_api_key(conn, "laptop", "tt_dash", "u")
        page = self.client.get("/settings/credentials")
        self.assertEqual(page.status_code, 200)
        self.assertIn("read-only: set DASHBOARD_PASSWORD", page.text)
        self.assertIn("laptop", page.text)
        self.assertNotIn("<form", page.text)
        resp = self.client.post("/settings/credentials", data={"name": "x"}, headers=SAME_ORIGIN)
        self.assertEqual(resp.status_code, 403)
        resp = self.client.post(f"/settings/credentials/{row['key_id']}/revoke", headers=SAME_ORIGIN)
        self.assertEqual(resp.status_code, 403)
        with self.app.state.pool.connection() as conn:
            self.assertEqual(conn.execute("SELECT count(*) AS n FROM api_keys WHERE revoked_at IS NULL")
                             .fetchone()["n"], 1)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ApiKeyWarningTest(DatabaseCase):
    """K7: the startup warning only when neither API_KEYS nor an active dashboard key exists."""
    REJECTED = "API_KEYS is empty and there is no active dashboard key: every sync request will be rejected"

    def settings(self, url):
        return Settings(database_url=url, api_keys={}, validate_interval=0, train_check_seconds=0)

    def warned(self, api_keys=None) -> bool:
        """Start a fresh app on the same schema; did its startup log the warning?"""
        self.client.__exit__(None, None, None)
        settings = self.settings(self.app.state.settings.database_url)
        settings.api_keys.update(api_keys or {})
        self.app = create_app(settings, self.registry)
        self.client = TestClient(self.app)
        with mock.patch("app.main.log.warning") as warning:
            self.client.__enter__()
        return any(c.args[0] == self.REJECTED for c in warning.call_args_list)

    def test_warns_only_without_any_key(self):
        self.assertTrue(self.warned())
        with self.app.state.pool.connection() as conn:
            row = queries.create_api_key(conn, "laptop", "tt_dash", "u")
        self.assertFalse(self.warned())
        with self.app.state.pool.connection() as conn:
            queries.revoke_api_key(conn, row["key_id"])
        self.assertTrue(self.warned())
        self.assertFalse(self.warned({"k1": "alice"}))


class ApiKeyDatabaseDownTest(unittest.TestCase):
    """A database error while looking up a dashboard key refuses the request with 503 and no details."""

    def setUp(self):
        broken = mock.Mock()
        broken.connection.side_effect = psycopg.OperationalError("database is down at secret-host")
        with mock.patch("app.main.make_pool", return_value=broken):
            self.app = create_app(Settings(database_url="postgresql://nowhere/db", api_keys={"k1": "alice"}))
        self.addCleanup(drop_app_log_handler)
        self.client = TestClient(self.app, raise_server_exceptions=False)  # no lifespan

    def test_fails_closed(self):
        with self.assertLogs("ticket_tracker.auth", "ERROR"):
            resp = self.client.post("/api/v1/sync", json=body(str(uuid.uuid4())),
                                    headers={"Authorization": "Bearer tt_other"})
        self.assertEqual(resp.status_code, 503)
        self.assertNotIn("secret-host", resp.text)
        self.assertEqual(self.client.post("/api/v1/sync", json=body(str(uuid.uuid4()))).status_code, 401)


class LoginThrottleDatabaseDownTest(unittest.TestCase):
    """R8: a database error during the check refuses the credential attempt (503); cookies are unaffected."""

    def setUp(self):
        self.settings = Settings(database_url="postgresql://nowhere/db", api_keys={"k1": "alice"},
                                 dashboard_user="u", dashboard_password="p")
        broken = mock.Mock()
        broken.connection.side_effect = psycopg.OperationalError("database is down")
        with mock.patch("app.main.make_pool", return_value=broken):
            self.app = create_app(self.settings)
        self.addCleanup(drop_app_log_handler)
        self.client = TestClient(self.app, raise_server_exceptions=False)  # no lifespan

    def test_fails_closed(self):
        with self.assertLogs("ticket_tracker.auth", "ERROR"):
            resp = self.client.post("/login", data={"user": "u", "password": "p"}, headers=SAME_ORIGIN,
                                    follow_redirects=False)
        self.assertEqual(resp.status_code, 503)
        self.assertNotIn("set-cookie", resp.headers)
        with self.assertLogs("ticket_tracker.auth", "ERROR"):
            self.assertEqual(self.client.get("/api/v1/summary", auth=("u", "p")).status_code, 503)
        with self.assertLogs("ticket_tracker.auth", "ERROR"):
            self.assertEqual(self.client.get("/", auth=("u", "wrong"), follow_redirects=False).status_code, 503)
        # A cookie skips the guard: the request gets past auth (and then fails on the page's own query).
        self.client.cookies.set(SESSION_COOKIE, make_session(session_key(self.settings), time.time()))
        resp = self.client.get("/api/v1/summary")
        self.assertNotIn(resp.status_code, (401, 429, 503))


if __name__ == "__main__":
    unittest.main()
