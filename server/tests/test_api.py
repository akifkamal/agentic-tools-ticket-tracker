"""API tests. The database tests need a Postgres at TEST_DATABASE_URL; each run works in its own schema,
which is dropped afterwards, so a shared database is left as it was."""
import asyncio
import os
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import httpx
import psycopg
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from app.config import Settings
from app.main import create_app
from app.providers import Registry
from app.providers.github import GitHub
from app.secrets import decrypt, encrypt
from app.validator import validate_due

TEST_DB = os.environ.get("TEST_DATABASE_URL")
KEY = {"Authorization": "Bearer k1"}
SAME_ORIGIN = {"Origin": "http://testserver"}
RAW_TOKEN = "ghp_" + "S3cretTokenValue0123456789abcdWXYZ"
SETTINGS_ACTIONS = ("estimates", "token", "token/delete")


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
        app = create_app(Settings(api_keys={"k1": "alice"}, dashboard_user="u", dashboard_password="p"))
        self.client = TestClient(app)  # no lifespan: these requests must be refused before any database use

    def test_sync_needs_a_valid_key(self):
        payload = body(str(uuid.uuid4()))
        self.assertEqual(self.client.post("/api/v1/sync", json=payload).status_code, 401)
        self.assertEqual(self.client.post("/api/v1/sync", json=payload,
                                          headers={"Authorization": "Bearer nope"}).status_code, 401)

    def test_dashboard_needs_login(self):
        self.assertEqual(self.client.get("/").status_code, 401)
        self.assertEqual(self.client.get("/api/v1/summary", auth=("u", "wrong")).status_code, 401)
        self.assertEqual(self.client.get("/projects/1/settings").status_code, 401)

    def test_settings_writes_need_login(self):
        for action in SETTINGS_ACTIONS:
            path = f"/projects/1/settings/{action}"
            self.assertEqual(self.client.post(path, headers=SAME_ORIGIN).status_code, 401)
            self.assertEqual(self.client.post(path, headers=SAME_ORIGIN, auth=("u", "wrong")).status_code, 401)

    def test_settings_writes_reject_other_origins(self):
        path = "/projects/1/settings/estimates"
        for headers in ({}, {"Origin": "https://evil.example"}, {"Referer": "https://evil.example/x"},
                        {"Origin": "https://testserver"}, {"Origin": "null"},
                        {"Origin": "https://evil.example", "Referer": "http://testserver/projects/1/settings"}):
            resp = self.client.post(path, data={"enabled": "1"}, headers=headers, auth=("u", "p"))
            self.assertEqual(resp.status_code, 403, headers)
        # Same origin gets past the editor check (and then fails only because there is no database).
        resp = self.client.post(path, data={"enabled": "1"}, auth=("u", "p"),
                                headers={"Referer": "http://testserver/projects/1/settings"})
        self.assertEqual(resp.status_code, 503)

    def test_settings_writes_need_a_password(self):
        client = TestClient(create_app(Settings(api_keys={"k1": "alice"})))
        for action in SETTINGS_ACTIONS:
            self.assertEqual(client.post(f"/projects/1/settings/{action}", headers=SAME_ORIGIN).status_code, 403)


class DatabaseCase(unittest.TestCase):
    """A fresh schema and app per test; subclasses add the tests."""

    def settings(self, url):
        return Settings(database_url=url, api_keys={"k1": "alice"}, validate_interval=0)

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


class SettingsCase(DatabaseCase):
    """A GitHub project (acme/widgets) and a GitLab one, logged in as an editor."""
    secret_key = "key1"
    password = "p"

    def settings(self, url):
        self.data_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.data_dir, True)
        return Settings(database_url=url, api_keys={"k1": "alice"}, validate_interval=0, dashboard_user="u",
                        dashboard_password=self.password, secret_key=self.secret_key, score_data_dir=self.data_dir)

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

    def test_every_github_project_has_a_settings_link(self):
        with self.app.state.pool.connection() as conn:
            idle = conn.execute("INSERT INTO projects (provider, repo, web_url) VALUES ('github', 'acme/idle', "
                                "'https://github.com/acme/idle') RETURNING project_id").fetchone()["project_id"]
        dashboard = self.client.get("/", params={"start": "2020-01-01", "end": "2020-01-02"}, auth=("u", "p"))
        self.assertIn("no usage recorded", dashboard.text)
        for project_id in (idle, self.gh):  # with and without usage in the period
            self.assertIn(f'href="/projects/{project_id}/settings"', dashboard.text)
        self.assertNotIn(f'href="/projects/{self.other}/settings"', dashboard.text)  # not GitHub: nothing to set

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
                            "scored": 7, "error": "decider timed out", "skipped": "repo is 812 MB"}'
                            WHERE project_id = %s""", (self.gh,))
        page = self.client.get(f"/projects/{self.gh}/settings", auth=("u", "p")).text
        for text in ("2026-11-20", "scored", "7", "decider timed out", "repo is 812 MB"):
            self.assertIn(text, page)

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
        for action in SETTINGS_ACTIONS:
            resp = self.client.post(f"/projects/{self.gh}/settings/{action}", data={"enabled": "1"},
                                    headers=SAME_ORIGIN)
            self.assertEqual(resp.status_code, 403)
        self.assertFalse(self.project(self.gh)["estimates_enabled"])


if __name__ == "__main__":
    unittest.main()
