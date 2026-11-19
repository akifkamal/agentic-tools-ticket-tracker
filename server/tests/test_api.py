"""API tests. The database tests need a Postgres at TEST_DATABASE_URL; each run works in its own schema,
which is dropped afterwards, so a shared database is left as it was."""
import asyncio
import os
import unittest
import uuid

import httpx
import psycopg
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from app.config import Settings
from app.main import create_app
from app.providers import Registry
from app.providers.github import GitHub
from app.validator import validate_due

TEST_DB = os.environ.get("TEST_DATABASE_URL")
KEY = {"Authorization": "Bearer k1"}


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


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class DatabaseTest(unittest.TestCase):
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
        self.app = create_app(Settings(database_url=url, api_keys={"k1": "alice"}, validate_interval=0),
                              self.registry)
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

    def validate(self):
        async def run():
            async with httpx.AsyncClient(transport=self.transport) as http:
                return await validate_due(self.app.state.pool, self.registry, http)
        return asyncio.run(run())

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


if __name__ == "__main__":
    unittest.main()
