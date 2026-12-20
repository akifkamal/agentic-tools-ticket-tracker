"""Scoring job tests. Need a Postgres at TEST_DATABASE_URL (each test works in its own schema, dropped afterwards)
and git: local bare repos stand in for GitHub clones via file://, GitHub's issue list is an httpx.MockTransport,
the decider is a fake object and CodeGraph is forced unavailable (a codegraph_bin that doesn't exist)."""
import asyncio
import contextlib
import json
import os
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import httpx
import psycopg
from psycopg.conninfo import make_conninfo

from app import scorer
from app.config import Settings, parse_token_buckets
from app.db import init_schema, make_pool
from app.decider import Answers, ContextTooLong, DeciderError, DeciderUnavailable
from app.providers import Registry
from app.providers.github import GitHub
from app.repos import remove_tree
from app.secrets import encrypt
from tests import drop_app_log_handler, no_job_lock
from tests.test_repos import bare_and_work, copy_tree, git

TEST_DB = os.environ.get("TEST_DATABASE_URL")
GIT = shutil.which("git")
TOKEN = "ghp_" + "Pr0jectT0kenValue0123456789abcdWXYZ"
GLOBAL_TOKEN = "ghp_" + "Gl0balT0kenValue0123456789abcdWXYZ"
SECRET = "scorer-test-key"
CLIENT = str(uuid.uuid4())

FILES = {
    "billing.py": "def compute_invoice_total(lines):\n    return sum(line.amount for line in lines)\n",
    "mailer.py": "def send_welcome_email(user):\n    return deliver(user.address, 'welcome')\n",
    "search.py": "def rank_results(hits):\n    return sorted(hits, key=lambda h: h.relevance)\n",
}
ISSUES = {
    1: ("Invoice total ignores discounts", "compute_invoice_total in billing.py adds every invoice line."),
    2: ("Welcome email never arrives", "send_welcome_email in mailer.py should deliver to the address."),
    3: ("Ranking puts stale hits first", "rank_results in search.py sorts by relevance ascending."),
}


class FakeDecider:
    """Answers every question uniformly; `fail` / `too_long_once` / `unavailable` hold markers looked up in the
       state. `ready` False makes /health fail; `on_decide` runs before each answer."""

    def __init__(self, model="decider-a"):
        self.model = model
        self.states = []
        self.fail = set()
        self.too_long_once = set()
        self.unavailable = set()
        self.health_calls = 0
        self.ready = True
        self.on_decide = None

    async def health(self):
        self.health_calls += 1
        if not self.ready:
            raise DeciderUnavailable("decider health check failed: ConnectError('refused')")
        return {"model": self.model, "max_length": 4096}

    async def decide(self, state, questions):
        self.states.append(state)
        if self.on_decide:
            self.on_decide(state)
        for marker in self.unavailable:
            if marker in state:
                raise DeciderUnavailable("decider request failed: ConnectError('refused')")
        for marker in self.fail:
            if marker in state:
                raise DeciderError(f"decider exploded on {marker} (auth {TOKEN})")
        for marker in list(self.too_long_once):
            if marker in state:
                self.too_long_once.discard(marker)
                raise ContextTooLong("prompt of 4156 tokens (4074 state + 82 question) exceeds the context "
                                     "window of 4096 tokens")
        probs = {x.key: {o: 1 / len(x.options) for o in x.options} for x in questions}
        return Answers(probs, self.model, 321)


@unittest.skipUnless(TEST_DB and GIT, "set TEST_DATABASE_URL and put git on PATH to run the scorer tests")
class ScorerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Every project starts as the same bare repo + work tree with FILES committed; built once, copied per
        # project.
        cls.template = Path(tempfile.mkdtemp())
        cls.addClassCleanup(remove_tree, cls.template)
        bare_and_work(cls.template, FILES)

    def setUp(self):
        self.schema = f"tt_test_{uuid.uuid4().hex[:10]}"
        with psycopg.connect(TEST_DB, autocommit=True) as conn:
            conn.execute(f"CREATE SCHEMA {self.schema}")
        self.addCleanup(self.drop_schema)
        self.pool = make_pool(make_conninfo(TEST_DB, options=f"-c search_path={self.schema}"))
        self.pool.open(True, 30)
        self.addCleanup(self.pool.close)
        init_schema(self.pool)

        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(remove_tree, self.tmp)
        self.settings = Settings(decider_url="http://decider", secret_key=SECRET, score_data_dir=str(self.tmp / "data"),
                                 codegraph_bin=str(self.tmp / "no-such-codegraph"), score_max_issues=100)
        self.decider = FakeDecider()
        self.registry = Registry([GitHub(GLOBAL_TOKEN)])
        self.remotes, self.works, self.issues, self.seen_auth = {}, {}, {}, []
        self.broken = set()
        self.sizes = {}  # repo -> size in KB as the GitHub API reports it
        self.project = self.add_project("acme/widgets", ISSUES, token=TOKEN)
        patcher = mock.patch("app.scorer.clone_url", lambda project: self.remotes[project["repo"]])
        patcher.start()
        self.addCleanup(patcher.stop)

    def drop_schema(self):
        with psycopg.connect(TEST_DB, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA {self.schema} CASCADE")

    # --- fixtures --------------------------------------------------------------------------------------------

    def add_project(self, repo, issues, enabled=True, token=None):
        name = repo.replace("/", "_")
        remote = copy_tree(self.template / "remote.git", self.tmp / f"{name}.git")
        work = copy_tree(self.template / "work", self.tmp / f"{name}-work")
        self.remotes[repo], self.works[repo] = remote.as_uri(), work
        self.issues[repo] = {n: (title, body, []) for n, (title, body) in issues.items()}
        with self.pool.connection() as conn:
            return conn.execute(
                "INSERT INTO projects (provider, repo, web_url, estimates_enabled, token_enc) "
                "VALUES ('github', %s, %s, %s, %s) RETURNING project_id",
                (repo, f"https://github.com/{repo}", enabled, encrypt(SECRET, token) if token else None)
            ).fetchone()["project_id"]

    def push(self, repo, msg="change"):
        work = self.works[repo]
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", msg)
        git(work, "push", "-q", str(Path(self.tmp / (repo.replace("/", "_") + ".git"))), "HEAD:main")

    def github(self, request):
        self.seen_auth.append(request.headers.get("Authorization"))
        path = request.url.path.removeprefix("/repos/")
        repo = path.removesuffix("/issues")
        if repo in self.broken:
            return httpx.Response(403, json={"message": "API rate limit exceeded"})
        if path == repo:  # GET /repos/{repo}
            return httpx.Response(200, json={"full_name": repo, "size": self.sizes.get(repo, 0)})
        issues = [{"number": n, "title": title, "body": body, "labels": [{"name": label} for label in labels],
                   "state": "open", "html_url": f"https://github.com/{repo}/issues/{n}"}
                  for n, (title, body, labels) in sorted(self.issues.get(repo, {}).items())]
        issues.append({"number": 99, "title": "A pull request", "pull_request": {}, "state": "open"})
        return httpx.Response(200, json=issues)

    def run_pass(self):
        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(self.github)) as http:
                return await scorer.score_due(self.pool, self.registry, self.decider, self.settings, http)
        return asyncio.run(go())

    def query(self, sql, *args):
        with self.pool.connection() as conn:
            return conn.execute(sql, args).fetchall()

    def scores(self, project=None, ok_only=False):
        """[(ticket, error)] of every score row, in insert order."""
        return [(r["ticket"], r["error"]) for r in self.query(
            "SELECT t.ticket, s.error FROM ticket_scores s JOIN tickets t USING (ticket_id) "
            "WHERE t.project_id = %s ORDER BY s.score_id", project or self.project)
            if not ok_only or r["error"] is None]

    def ticket_id(self, ticket, project=None):
        return self.query("SELECT ticket_id FROM tickets WHERE project_id = %s AND ticket = %s",
                          project or self.project, ticket)[0]["ticket_id"]

    def scan(self, project=None):
        return self.query("SELECT scan_status FROM projects WHERE project_id = %s", project or self.project)[0][
            "scan_status"]

    def new_scores(self, before):
        return sorted(t for t, _e in self.scores()[before:])

    # --- tests -----------------------------------------------------------------------------------------------

    def test_new_issues_get_tickets_and_scores(self):
        summary = self.run_pass()
        self.assertEqual(summary["scored"], 3)
        tickets = {r["ticket"]: r for r in self.query("SELECT * FROM tickets WHERE project_id = %s", self.project)}
        self.assertEqual(sorted(tickets), ["#1", "#2", "#3"])  # the pull request is not a ticket
        one = tickets["#1"]
        self.assertEqual((one["title"], one["state"], one["validation_status"]),
                         ("Invoice total ignores discounts", "open", "valid"))
        self.assertEqual(one["url"], "https://github.com/acme/widgets/issues/1")
        self.assertIsNotNone(one["validated_at"])
        self.assertTrue(one["issue_hash"])

        row = self.query("SELECT * FROM ticket_scores WHERE ticket_id = %s", one["ticket_id"])[0]
        self.assertIsNone(row["error"])
        self.assertEqual(row["decider_model"], "decider-a")
        self.assertTrue(row["retriever"].startswith("bm25-code v1"))
        self.assertEqual(row["issue_hash"], one["issue_hash"])
        self.assertEqual(row["repo_commit"], git(self.works["acme/widgets"], "rev-parse", "HEAD"))
        self.assertEqual(len(row["answers"]), 11)
        self.assertAlmostEqual(sum(row["answers"]["human_tier"].values()), 1)
        self.assertEqual(row["features"]["codegraph"], "unavailable")
        self.assertEqual([f["path"] for f in row["context"]["files"]], ["billing.py"])
        self.assertTrue(row["context"]["files"][0]["blob"])
        self.assertIn("compute_invoice_total", row["context"]["symbols"])
        self.assertEqual(len(row["scorer_version"]), 12)
        self.assertTrue(any("Invoice total ignores discounts" in s for s in self.decider.states))

    def test_second_pass_scores_nothing(self):
        self.run_pass()
        summary = self.run_pass()
        self.assertEqual(summary["scored"], 0)
        self.assertEqual(len(self.scores()), 3)
        self.assertEqual(self.scan()["issues_listed"], 3)

    def test_body_edit_rescores_only_that_issue(self):
        self.run_pass()
        self.issues["acme/widgets"][2] = (ISSUES[2][0], ISSUES[2][1] + " It bounces.", [])
        self.run_pass()
        self.assertEqual(self.new_scores(3), ["#2"])
        # Labels count too.
        self.issues["acme/widgets"][3] = (*ISSUES[3], ["bug"])
        self.run_pass()
        self.assertEqual(self.new_scores(4), ["#3"])

    def test_changed_context_file_rescores_only_that_issue(self):
        self.run_pass()
        work = self.works["acme/widgets"]
        (work / "mailer.py").write_text(FILES["mailer.py"] + "\n\ndef retry_later():\n    pass\n", encoding="utf-8")
        (work / "unrelated.txt").write_text("not in any context\n", encoding="utf-8")
        self.push("acme/widgets")
        self.run_pass()
        self.assertEqual(self.new_scores(3), ["#2"])

    def test_deleted_context_file_rescores(self):
        self.run_pass()
        (self.works["acme/widgets"] / "search.py").unlink()
        self.push("acme/widgets")
        self.run_pass()
        self.assertEqual(self.new_scores(3), ["#3"])

    def test_model_or_question_change_rescores_everything(self):
        self.run_pass()
        self.decider.model = "decider-b"
        self.run_pass()
        self.assertEqual(self.new_scores(3), ["#1", "#2", "#3"])
        self.assertEqual(self.run_pass()["scored"], 0)
        self.settings.agent_token_buckets = parse_token_buckets("100K,1M")
        self.run_pass()
        self.assertEqual(self.new_scores(6), ["#1", "#2", "#3"])
        versions = {r["scorer_version"] for r in self.query("SELECT scorer_version FROM ticket_scores")}
        self.assertEqual(len(versions), 3)

    def test_configured_model_wins_over_health(self):
        self.settings.decider_model = "pinned-model"
        self.run_pass()
        self.assertEqual(self.decider.health_calls, 1)  # still asked whether it is ready
        self.decider.model = "decider-b"  # what the server reports no longer matters
        self.assertEqual(self.run_pass()["scored"], 0)

    def test_old_scores_are_redone(self):
        self.run_pass()
        with self.pool.connection() as conn:
            conn.execute("UPDATE ticket_scores SET scored_at = now() - interval '31 days' WHERE ticket_id = %s",
                         (self.ticket_id("#1"),))
            conn.execute("UPDATE ticket_scores SET scored_at = now() - interval '29 days' WHERE ticket_id = %s",
                         (self.ticket_id("#2"),))
        self.run_pass()
        self.assertEqual(self.new_scores(3), ["#1"])

    def test_ticket_with_usage_is_never_rescored(self):
        self.run_pass()
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO clients (client_id) VALUES (%s)", (CLIENT,))
            conn.execute("INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, "
                         "recorded_at) VALUES (%s, 'u1', 's1', 'claude', %s, %s, now())",
                         (CLIENT, self.project, self.ticket_id("#1")))
        self.issues["acme/widgets"][1] = (ISSUES[1][0], "Rewritten body for billing.py.", [])
        self.decider.model = "decider-b"
        self.run_pass()
        self.assertEqual(self.new_scores(3), ["#2", "#3"])

    def use(self, ticket, state=None, uid=None):
        """Records usage on `ticket`, creating its row (as a client sync would) when it doesn't exist yet."""
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO clients (client_id) VALUES (%s) ON CONFLICT DO NOTHING", (CLIENT,))
            ticket_id = conn.execute(
                "INSERT INTO tickets (project_id, ticket, state) VALUES (%s, %s, %s) ON CONFLICT (project_id, ticket) "
                "DO UPDATE SET state = COALESCE(EXCLUDED.state, tickets.state) RETURNING ticket_id",
                (self.project, ticket, state)).fetchone()["ticket_id"]
            conn.execute("INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, "
                         "recorded_at) VALUES (%s, %s, 's1', 'claude', %s, %s, now())",
                         (CLIENT, uid or f"u-{ticket}", self.project, ticket_id))
        return ticket_id

    def late(self):
        """{ticket: late} of every score row."""
        return {r["ticket"]: r["late"] for r in self.query(
            "SELECT t.ticket, s.late FROM ticket_scores s JOIN tickets t USING (ticket_id) WHERE t.project_id = %s",
            self.project)}

    def test_unscored_open_ticket_with_usage_gets_one_late_score(self):
        ticket = self.use("#2")
        summary = self.run_pass()
        self.assertEqual(sorted(t for t, _ in self.scores()), ["#1", "#2", "#3"])
        self.assertEqual(self.late(), {"#1": False, "#2": True, "#3": False})
        self.assertEqual((summary["scored"], summary["late"]), (3, 1))
        self.assertEqual((self.scan()["scored"], self.scan()["late"]), (3, 1))
        # The client's row was filled in, not replaced or upgraded.
        row = self.query("SELECT * FROM tickets WHERE ticket_id = %s", ticket)[0]
        self.assertEqual((row["title"], row["state"], row["validation_status"]),
                         ("Welcome email never arrives", "open", "pending"))
        # Never again, whatever changes.
        self.issues["acme/widgets"][2] = (ISSUES[2][0], "Rewritten body for mailer.py.", [])
        self.decider.model = "decider-b"
        self.run_pass()
        self.assertEqual(self.new_scores(3), ["#1", "#3"])
        self.assertEqual(self.scan()["late"], 0)

    def test_late_scores_come_after_untouched_issues_and_before_rescores(self):
        self.use("#1")
        self.settings.score_max_issues = 2
        self.run_pass()
        self.assertEqual(self.new_scores(0), ["#2", "#3"])
        with self.pool.connection() as conn:
            conn.execute("UPDATE ticket_scores SET scored_at = now() - interval '40 days'")
        self.settings.score_max_issues = 1
        self.run_pass()
        self.assertEqual(self.new_scores(2), ["#1"])
        self.assertTrue(self.late()["#1"])

    def test_closed_ticket_with_usage_is_not_scored(self):
        self.use("#5", state="closed")
        self.run_pass()
        self.assertEqual(sorted(t for t, _ in self.scores()), ["#1", "#2", "#3"])

    def test_failed_late_score_is_retried_once_per_pass(self):
        self.use("#2")
        self.decider.fail.add("Welcome email")
        self.run_pass()
        rows = dict(self.scores())
        self.assertEqual((sorted(rows), rows["#1"], rows["#3"]), (["#1", "#2", "#3"], None, None))
        self.assertIn("decider exploded", rows["#2"])
        self.run_pass()
        self.assertEqual(self.new_scores(3), ["#2"])
        self.decider.fail.clear()
        summary = self.run_pass()
        self.assertEqual(self.new_scores(4), ["#2"])
        self.assertEqual((summary["scored"], summary["late"], summary["errors"]), (1, 1, 0))
        self.assertIsNone(self.scores()[-1][1])
        self.assertEqual(self.run_pass()["scored"], 0)

    def test_cap_and_never_scored_first(self):
        self.settings.score_max_issues = 2
        self.run_pass()
        self.assertEqual(self.new_scores(0), ["#1", "#2"])
        self.run_pass()  # #3 was never scored, so it goes before re-scoring anything
        self.assertEqual(self.new_scores(2), ["#3"])
        with self.pool.connection() as conn:
            conn.execute("UPDATE ticket_scores SET scored_at = now() - interval '40 days'")
            conn.execute("UPDATE ticket_scores SET scored_at = now() - interval '50 days' WHERE ticket_id = %s",
                         (self.ticket_id("#2"),))
        self.issues["acme/widgets"][4] = ("Brand new issue about rank_results", "search.py again.", [])
        self.settings.score_max_issues = 2
        self.run_pass()  # the new issue first, then the oldest score
        self.assertEqual(self.new_scores(3), ["#2", "#4"])
        self.assertEqual(self.scores()[3][0], "#4")

    def test_cap_spans_projects(self):
        other = self.add_project("acme/gadgets", {7: ISSUES[1]})
        self.settings.score_max_issues = 3
        self.run_pass()
        self.assertEqual(len(self.scores()) + len(self.scores(other)), 3)
        self.run_pass()
        self.assertEqual(len(self.scores()) + len(self.scores(other)), 4)

    def test_failing_issue_gets_error_row_and_others_score(self):
        self.decider.fail.add("Welcome email")
        summary = self.run_pass()
        self.assertEqual((summary["scored"], summary["errors"]), (2, 1))
        rows = dict(self.scores())
        self.assertIsNone(rows["#1"])
        self.assertIn("decider exploded", rows["#2"])
        self.assertNotIn(TOKEN, rows["#2"])
        error_row = self.query("SELECT * FROM ticket_scores WHERE error IS NOT NULL")[0]
        self.assertIsNone(error_row["answers"])
        status = self.scan()
        self.assertEqual((status["scored"], status["errors"]), (2, 1))
        self.assertIn("decider exploded", status["last_error"])
        self.assertNotIn(TOKEN, json.dumps(status))
        # Only errors so far: still never scored, so retried next pass (once), and ignored as a baseline.
        self.run_pass()
        self.assertEqual(self.new_scores(3), ["#2"])
        self.decider.fail.clear()
        self.run_pass()
        self.assertEqual(self.new_scores(4), ["#2"])
        self.assertIsNone(self.scores()[-1][1])
        self.assertEqual(self.run_pass()["scored"], 0)

    def test_context_too_long_retries_with_a_smaller_state(self):
        self.decider.too_long_once.add("Invoice total")
        self.run_pass()
        self.assertEqual(dict(self.scores())["#1"], None)
        firsts = [s for s in self.decider.states if "Invoice total" in s]
        self.assertEqual(len(firsts), 2)
        self.assertLess(len(firsts[1]), len(firsts[0]))

    def test_context_too_long_twice_is_an_error(self):
        with mock.patch.object(FakeDecider, "decide", side_effect=ContextTooLong("too long")):
            summary = self.run_pass()
        self.assertEqual(summary["errors"], 3)
        self.assertTrue(all("context window" in e for _t, e in self.scores()))

    def test_disabled_projects_are_untouched(self):
        other = self.add_project("acme/gadgets", {7: ISSUES[1]}, enabled=False)
        self.run_pass()
        self.assertEqual(self.query("SELECT ticket FROM tickets WHERE project_id = %s", other), [])
        self.assertIsNone(self.scan(other))
        self.assertFalse((Path(self.settings.score_data_dir) / str(other)).exists())
        self.assertFalse(any("acme/gadgets" in str(s) for s in self.decider.states))

    def clone(self, project=None):
        return Path(self.settings.score_data_dir) / str(project or self.project)

    def test_oversized_clone_is_skipped_and_removed(self):
        self.settings.score_max_repo_mb = 0  # the API says 0 KB, so it is cloned, then measured
        summary = self.run_pass()
        self.assertEqual(summary["scored"], 0)
        status = self.scan()
        self.assertIn("MB", status["skipped"])
        self.assertFalse(self.clone().exists())
        self.assertEqual(self.query("SELECT * FROM ticket_scores"), [])

    def test_repo_over_the_limit_per_api_is_not_cloned(self):
        self.sizes["acme/widgets"] = 600 * 1024
        self.settings.score_max_repo_mb = 500
        with mock.patch("app.scorer.repos.sync") as sync:
            self.assertEqual(self.run_pass()["scored"], 0)
        sync.assert_not_called()
        self.assertIn("600 MB", self.scan()["skipped"])
        self.assertFalse(self.clone().exists())

    def test_existing_clone_over_the_limit_per_api_is_removed(self):
        self.run_pass()
        self.assertTrue(self.clone().is_dir())
        cache = self.clone().with_name(f"{self.project}.retriever.json")
        self.assertTrue(cache.exists())
        self.sizes["acme/widgets"] = 600 * 1024
        self.settings.score_max_repo_mb = 500
        self.run_pass()
        self.assertFalse(self.clone().exists())
        self.assertFalse(cache.exists())
        self.assertIn("600 MB", self.scan()["skipped"])

    def test_decider_not_ready_skips_the_pass_before_any_clone(self):
        self.decider.ready = False
        self.settings.decider_model = "pinned-model"  # checked even when the model is configured
        with mock.patch("app.scorer.repos.sync") as sync:
            summary = self.run_pass()
        sync.assert_not_called()
        self.assertTrue(summary["retry"])
        self.assertEqual(self.decider.states, [])
        self.assertIn("decider not ready", self.scan()["note"])
        self.assertEqual(self.query("SELECT * FROM tickets"), [])
        self.decider.ready = True  # the next pass clears the note and scores
        summary = self.run_pass()
        self.assertFalse(summary["retry"])
        self.assertEqual(summary["scored"], 3)
        self.assertNotIn("note", self.scan())

    def test_unreachable_decider_mid_pass_stops_the_pass(self):
        self.decider.unavailable.add("Welcome email")  # #2: #1 is scored before it, #3 after it
        summary = self.run_pass()
        self.assertTrue(summary["retry"])
        self.assertEqual(self.scores(), [("#1", None)])  # no error rows for #2 or #3
        self.assertFalse(any("Ranking" in s for s in self.decider.states))
        self.assertIn("decider not ready", self.scan()["note"])
        self.decider.unavailable.clear()
        self.run_pass()
        self.assertEqual(self.new_scores(1), ["#2", "#3"])

    def test_project_disabled_mid_pass_gets_no_scores_and_loses_its_clone(self):
        def disable(_state):
            with self.pool.connection() as conn:
                conn.execute("UPDATE projects SET estimates_enabled = false WHERE project_id = %s", (self.project,))
        self.decider.on_decide = disable
        self.run_pass()
        self.assertEqual(self.scores(), [])
        self.assertEqual(len(self.decider.states), 1)  # its other issues are skipped
        self.assertFalse(self.clone().exists())
        self.assertFalse(self.clone().with_name(f"{self.project}.retriever.json").exists())

    def test_orphaned_clones_of_disabled_projects_are_swept(self):
        other = self.add_project("acme/gadgets", {7: ISSUES[1]}, enabled=False)
        self.clone(other).mkdir(parents=True)
        (self.clone(other) / "README").write_text("left over")
        cache = self.clone(other).with_name(f"{other}.retriever.json")
        cache.write_text("{}")
        gone = self.clone(999999)  # a project that no longer exists
        gone.mkdir()
        unrelated = Path(self.settings.score_data_dir) / "notes"
        unrelated.mkdir()
        self.run_pass()
        self.assertFalse(self.clone(other).exists())
        self.assertFalse(cache.exists())
        self.assertFalse(gone.exists())
        self.assertTrue(unrelated.exists())  # only <project id> entries are touched
        self.assertTrue(self.clone().is_dir())

    def test_scan_status_saved_after_prepare(self):
        seen = []
        self.decider.on_decide = lambda _state: seen.append(self.scan())
        self.run_pass()
        self.assertEqual((seen[0]["issues_listed"], seen[0]["due"]), (3, 3))

    def test_failed_score_insert_is_isolated(self):
        real, calls = scorer._insert_score, []

        def flaky(pool, values):
            calls.append(values["ticket"])
            if len(calls) == 1:
                raise psycopg.errors.DataException("value too long")
            return real(pool, values)

        with mock.patch("app.scorer._insert_score", flaky):
            summary = self.run_pass()
        self.assertEqual((summary["scored"], summary["errors"]), (2, 1))
        self.assertIn("value too long", self.scan()["last_error"])
        self.assertEqual(sorted(t for t, _ in self.scores()), ["#2", "#3"])

    def test_provider_error_on_one_project_does_not_stop_another(self):
        broken = self.add_project("acme/broken", {5: ISSUES[1]})
        self.broken.add("acme/broken")
        summary = self.run_pass()
        self.assertEqual(summary["scored"], 3)
        status = self.scan(broken)
        self.assertIn("403", status["last_error"])
        self.assertEqual(status["scored"], 0)
        self.assertEqual(self.scores(broken), [])

    def test_clone_error_is_recorded(self):
        broken = self.add_project("acme/gone", {5: ISSUES[1]})
        self.remotes["acme/gone"] = (self.tmp / "missing.git").as_uri()
        self.run_pass()
        self.assertIn("git clone failed", self.scan(broken)["last_error"])
        self.assertEqual(len(self.scores()), 3)

    def test_scan_status_and_project_token(self):
        self.run_pass()
        status = self.scan()
        self.assertEqual({k: status[k] for k in ("issues_listed", "scored", "errors", "last_error", "skipped")},
                         {"issues_listed": 3, "scored": 3, "errors": 0, "last_error": None, "skipped": None})
        self.assertIn("T", status["last_pass_at"])
        self.assertEqual(set(self.seen_auth), {f"Bearer {TOKEN}"})

    def test_undecryptable_token_falls_back_to_global(self):
        self.settings.secret_key = "another-key"
        with self.assertLogs("ticket_tracker.validator", "WARNING") as logs:
            self.run_pass()
        self.assertEqual(set(self.seen_auth), {f"Bearer {GLOBAL_TOKEN}"})
        self.assertNotIn(TOKEN, "\n".join(logs.output))
        self.assertEqual(len(self.scores()), 3)

    def test_each_project_outcome_is_logged(self):
        self.add_project("acme/broken", {5: ISSUES[1]})
        self.broken.add("acme/broken")
        self.sizes["acme/huge"] = 900 * 1024
        self.add_project("acme/huge", {6: ISSUES[2]})
        self.decider.fail.add("Ranking")
        with self.assertLogs("ticket_tracker.scorer", "INFO") as logs:
            self.run_pass()
        text = "\n".join(logs.output)
        self.assertIn("INFO:ticket_tracker.scorer:acme/widgets: 3 open issues, 3 due", text)
        self.assertIn("acme/huge: 0 open issues, 0 due; skipped: repo is 900 MB", text)
        self.assertRegex(text, r"WARNING:ticket_tracker.scorer:acme/broken: 0 open issues, 0 due; error: .*403")
        for secret in (TOKEN, GLOBAL_TOKEN):
            self.assertNotIn(secret, text)

    def test_no_token_in_any_text(self):
        self.decider.fail.add("Ranking")
        self.broken.add("acme/widgets")
        self.run_pass()
        self.broken.clear()
        self.run_pass()
        texts = [json.dumps(r["scan_status"]) for r in self.query("SELECT scan_status FROM projects")]
        texts += [r["error"] or "" for r in self.query("SELECT error FROM ticket_scores")]
        self.assertTrue(any("decider exploded" in t for t in texts))
        for text in texts:
            self.assertNotIn(TOKEN, text)
            self.assertNotIn(GLOBAL_TOKEN, text)


class FakeConn:
    def __init__(self):
        self.tickets = []

    def execute(self, sql, params):
        self.tickets.append(params["ticket"])
        return mock.Mock(fetchone=lambda: {"ticket_id": int(params["ticket"].lstrip("#")) * 100})


class FakePool:
    def __init__(self):
        self.conn = FakeConn()

    @contextlib.contextmanager
    def connection(self):
        yield self.conn


class UpsertOrderTest(unittest.TestCase):
    def test_tickets_upserted_in_sync_ingest_order(self):
        pool = FakePool()
        rows = [{"ticket": t, "title": "", "url": None, "state": "open", "hash": "h"} for t in ("#2", "#10", "#1")]
        ids = scorer._upsert(pool, 1, rows)
        self.assertEqual(pool.conn.tickets, ["#1", "#10", "#2"])  # sorted by the normalized key, as ingest does
        self.assertEqual(ids, [200, 1000, 100])  # still in the caller's order


class RunScorerTest(unittest.TestCase):
    def test_short_retry_when_the_decider_is_not_ready(self):
        results = [{"retry": True}, {"retry": False}]
        sleeps = []

        async def fake_score_due(*args, **kwargs):
            if not results:
                raise asyncio.CancelledError
            return results.pop(0)

        async def fake_sleep(seconds):
            sleeps.append(seconds)

        async def go():
            with mock.patch("app.scorer.score_due", fake_score_due), \
                    mock.patch("app.scorer.asyncio.sleep", fake_sleep), no_job_lock():
                await scorer.run_scorer(None, Registry([]), Settings(decider_url="http://decider", score_interval=86400,
                                                                     score_retry=300))

        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(go())
        self.assertEqual(sleeps, [300, 86400])

    def test_loop_survives_a_failing_pass(self):
        calls = []

        async def failing(*args, **kwargs):
            calls.append(1)
            if len(calls) >= 2:
                raise asyncio.CancelledError
            raise RuntimeError("boom")

        async def go():
            with mock.patch("app.scorer.score_due", failing), \
                    mock.patch("app.scorer.asyncio.sleep", return_value=None), no_job_lock():
                await scorer.run_scorer(None, Registry([]), Settings(decider_url="http://decider", score_interval=1))

        with self.assertLogs("ticket_tracker.scorer", "ERROR"):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(go())
        self.assertEqual(len(calls), 2)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class LifespanTest(unittest.TestCase):
    def test_scorer_runs_only_with_a_decider_and_an_interval(self):
        from fastapi.testclient import TestClient

        from app.main import create_app

        for decider_url, interval, expected in (("http://decider", 60, True), (None, 60, False),
                                                ("http://decider", 0, False)):
            state = {"started": False, "cancelled": False}

            async def fake(pool, registry, settings):
                state["started"] = True
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    state["cancelled"] = True
                    raise

            # The env key skips the startup api_keys lookup (init_schema is mocked, so there is no table).
            settings = Settings(database_url=TEST_DB, api_keys={"k1": "alice"}, validate_interval=0,
                                decider_url=decider_url, score_interval=interval, train_check_seconds=0)
            self.addCleanup(drop_app_log_handler)
            with mock.patch("app.main.run_scorer", fake), mock.patch("app.main.init_schema"):
                with TestClient(create_app(settings, Registry([]))):
                    pass
            self.assertEqual((state["started"], state["cancelled"]), (expected, expected))


if __name__ == "__main__":
    unittest.main()
