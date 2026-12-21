"""Query tests. Need a Postgres at TEST_DATABASE_URL; each test works in its own schema, dropped afterwards."""
import os
import unittest
import uuid
from unittest import mock
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app import queries
from app.config import key_hash, key_id
from app.db import SCHEMA

TEST_DB = os.environ.get("TEST_DATABASE_URL")
CLIENT = str(uuid.uuid4())


def at(day, hour=10):
    return datetime(2026, 11, day, hour, tzinfo=timezone.utc)


def ago(days):
    return datetime.now(timezone.utc) - timedelta(days=days)


class DbCase(unittest.TestCase):
    def setUp(self):
        self.schema = f"tt_test_{uuid.uuid4().hex[:10]}"
        with psycopg.connect(TEST_DB, autocommit=True) as conn:
            conn.execute(f"CREATE SCHEMA {self.schema}")
        url = make_conninfo(TEST_DB, options=f"-c search_path={self.schema}")
        self.conn = psycopg.connect(url, autocommit=True, row_factory=dict_row)
        self.conn.execute(SCHEMA)
        self.conn.execute("INSERT INTO clients (client_id) VALUES (%s)", (CLIENT,))
        self.project = self.conn.execute(
            "INSERT INTO projects (provider, repo) VALUES ('github', 'acme/widgets') RETURNING project_id"
        ).fetchone()["project_id"]
        self.ticket = self.new_ticket("12")
        self.other = self.new_ticket("13")

    def tearDown(self):
        self.conn.close()
        with psycopg.connect(TEST_DB, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA {self.schema} CASCADE")

    def new_ticket(self, name):
        return self.conn.execute("INSERT INTO tickets (project_id, ticket) VALUES (%s, %s) RETURNING ticket_id",
                                 (self.project, name)).fetchone()["ticket_id"]

    def score(self, when, ticket=None, error=None, late=False, answers=None):
        return self.conn.execute(
            "INSERT INTO ticket_scores (ticket_id, scored_at, scorer_version, error, late, answers) "
            "VALUES (%s, %s, 'v1', %s, %s, %s) RETURNING score_id",
            (ticket or self.ticket, when, error, late, answers and Jsonb(answers))).fetchone()["score_id"]

    def use(self, uid, when, session="s1", ticket=None, tokens=0, cost=None, model=None, project=None,
            subagent=False, agent="claude", client=CLIENT):
        self.conn.execute(
            "INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, recorded_at, "
            "input_tokens, cost_usd, model, is_subagent) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (client, uid, session, agent, project or self.project, ticket or self.ticket, when, tokens, cost, model,
             subagent))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class BaselineScoreTest(DbCase):

    def baseline(self):
        row = queries.baseline_score(self.conn, self.ticket)
        return row and row["score_id"]

    def test_no_scores(self):
        self.score(at(1), ticket=self.other)
        self.assertIsNone(queries.baseline_score(self.conn, self.ticket))

    def test_no_usage_takes_the_latest_score(self):
        self.score(at(1))
        latest = self.score(at(3))
        self.score(at(2))
        self.score(at(4), error="decider down")
        self.score(at(5), ticket=self.other)
        self.use("o1", at(1, 0), ticket=self.other)
        self.assertEqual(self.baseline(), latest)

    def test_last_score_before_first_usage(self):
        self.score(at(1))
        before = self.score(at(2))
        self.use("u1", at(3))
        self.score(at(4))
        self.assertEqual(self.baseline(), before)
        row = queries.baseline_score(self.conn, self.ticket)
        self.assertEqual((row["ticket_id"], row["scorer_version"]), (self.ticket, "v1"))

    def test_error_rows_are_skipped(self):
        good = self.score(at(1))
        self.score(at(2), error="codegraph crashed")
        self.use("u1", at(3))
        self.assertEqual(self.baseline(), good)

    def test_only_scores_after_usage(self):
        self.use("u1", at(1))
        self.score(at(2))
        self.assertIsNone(queries.baseline_score(self.conn, self.ticket))

    def test_late_scores_are_never_baselines(self):
        good = self.score(at(1))
        self.score(at(2), late=True)  # timed before the usage only artificially: a late score comes after it
        self.use("u1", at(3))
        self.assertEqual(self.baseline(), good)
        self.conn.execute("DELETE FROM usage")
        self.assertEqual(self.baseline(), good)  # without usage too

    def test_earliest_usage_across_sessions_counts(self):
        early = self.score(at(1))
        self.use("u2", at(2), session="s1")
        self.score(at(3))
        self.use("u1", at(5), session="s2")
        self.assertEqual(self.baseline(), early)


def tier(name, p=0.7):
    return {"agent_tier": {name: p, "other": round(1 - p, 2)}}


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class FinishedTicketsTest(DbCase):
    def setUp(self):
        super().setUp()
        self.n = 0

    def finished(self, name, state="closed", tokens=20000, last_used=10, answers=None, late=False, project=None,
                 cost=1.5):
        """A ticket scored 30 days ago and used in two calls (20 days ago, and `last_used` days ago by a subagent)."""
        project = project or self.project
        tid = self.conn.execute("INSERT INTO tickets (project_id, ticket, state) VALUES (%s, %s, %s) "
                                "RETURNING ticket_id", (project, name, state)).fetchone()["ticket_id"]
        self.score(ago(30), ticket=tid, late=late, answers=answers or tier("easy"))
        for i, (when, share) in enumerate(((20, tokens // 2), (last_used, tokens - tokens // 2))):
            self.n += 1
            self.use(f"f{self.n}", ago(when), ticket=tid, tokens=share, cost=cost / 2, project=project,
                     subagent=bool(i))
        return tid

    def ids(self, project_id=None):
        return {r["ticket_id"] for r in queries.finished_tickets(self.conn, project_id)}

    def test_definition(self):
        good = self.finished("20")
        self.finished("21", state="open")
        self.finished("22", last_used=3)
        self.finished("23", tokens=9000)
        self.finished("24", late=True)
        bare = self.conn.execute("INSERT INTO tickets (project_id, ticket, state) VALUES (%s, '25', 'closed') "
                                 "RETURNING ticket_id", (self.project,)).fetchone()["ticket_id"]
        self.use("bare", ago(20), ticket=bare, tokens=50000)  # no score at all
        self.assertEqual(self.ids(), {good})
        row = queries.finished_tickets(self.conn)[0]
        self.assertEqual((row["project_id"], row["tokens"], row["cost"], row["unpriced"]),
                         (self.project, 20000, 1.5, 0))
        self.assertEqual(row["answers"], tier("easy"))
        self.assertNotIn("token_enc", row)  # only the PR signals collector needs the token
        self.assertIn("token_enc", queries.finished_tickets(self.conn, prs_due_limit=5)[0])
        self.use("free", ago(20), ticket=good, tokens=10)  # an unpriced call
        row = queries.finished_tickets(self.conn)[0]
        self.assertEqual((row["tokens"], row["cost"], row["unpriced"]), (20010, 1.5, 1))

    def test_baseline_is_the_score_before_first_usage(self):
        tid = self.finished("20", answers=tier("easy"))
        self.score(ago(19), ticket=tid, answers=tier("hard"))  # after the first usage: not the baseline
        self.score(ago(25), ticket=tid, error="down")
        self.assertEqual(queries.finished_tickets(self.conn)[0]["answers"], tier("easy"))

    def test_reopened_ticket_drops_out(self):
        tid = self.finished("20")
        self.conn.execute("UPDATE tickets SET state = 'open' WHERE ticket_id = %s", (tid,))
        self.assertEqual(self.ids(), set())

    def test_project_filter_and_history(self):
        other = self.conn.execute("INSERT INTO projects (provider, repo) VALUES ('github', 'acme/other') "
                                  "RETURNING project_id").fetchone()["project_id"]
        self.finished("20", tokens=20000, answers=tier("easy"))
        self.finished("21", tokens=30000, answers=tier("hard"))
        self.finished("22", tokens=40000, answers=tier("easy", 0.4))  # "other" wins at 0.6
        o = self.finished("30", tokens=50000, answers=tier("easy"), project=other)
        self.assertEqual(self.ids(other), {o})
        proj, glob = queries.history_by_tier(self.conn, self.project)
        self.assertEqual({k: sorted(v) for k, v in proj.items()},
                         {"easy": [20000], "hard": [30000], "other": [40000]})
        self.assertEqual({k: sorted(v) for k, v in glob.items()},
                         {"easy": [20000, 50000], "hard": [30000], "other": [40000]})


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class RateTest(DbCase):
    def test_observed_rate(self):
        self.assertIsNone(queries.observed_rate(self.conn))
        self.use("a", ago(1), tokens=1_000_000, cost=3.0, model="opus")
        self.use("b", ago(2), tokens=5_000_000, cost=None, model="opus")  # unpriced: ignored
        self.assertAlmostEqual(queries.observed_rate(self.conn), 3.0)
        self.use("c", ago(3), tokens=1_000_000, cost=1.0, model="haiku")
        self.assertAlmostEqual(queries.observed_rate(self.conn, self.project), 2.0)
        self.assertIsNone(queries.observed_rate(self.conn, project_id=self.project + 1))
        self.use("old", ago(100), tokens=1_000_000, cost=100.0, model="haiku")  # outside 90 days
        self.assertAlmostEqual(queries.observed_rate(self.conn), 2.0)
        self.assertAlmostEqual(queries.observed_rate(self.conn, days=120), 104 / 3)

    def test_observed_rates_by_model(self):
        self.assertEqual(queries.observed_rates_by_model(self.conn), {})
        self.use("a", ago(1), tokens=1_000_000, cost=3.0, model="opus")
        self.use("b", ago(1), tokens=999_999, cost=1.0, model="haiku")  # under 1M priced tokens: left out
        self.use("c", ago(1), tokens=5_000_000, cost=None, model="haiku")  # unpriced: ignored
        self.use("old", ago(100), tokens=1_000_000, cost=9.0, model="sonnet")  # outside 90 days
        rates = queries.observed_rates_by_model(self.conn)
        self.assertEqual(set(rates), {"opus"})
        self.assertAlmostEqual(rates["opus"], 3.0)
        self.assertEqual(queries.observed_rates_by_model(self.conn, self.project + 1), {})

    def test_below_threshold(self):
        self.use("a", ago(1), tokens=999_999, cost=3.0)
        self.assertIsNone(queries.observed_rate(self.conn))

    def test_models_seen(self):
        self.use("a", ago(1), tokens=10, model="haiku")
        self.use("b", ago(1), tokens=10, model="opus")
        self.use("c", ago(1), tokens=10, model="opus")
        self.use("d", ago(1), tokens=10)
        self.assertEqual(queries.models_seen(self.conn), ["opus", "haiku"])
        self.assertEqual(queries.models_seen(self.conn, self.project + 1), [])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class SessionSumsTest(DbCase):
    """Turns, top-level sessions and session time per ticket (docs/prd/delivery-trends.md, Definitions)."""
    NOVEMBER = queries.Filters.parse("2026-11-01", "2026-11-30")

    def session(self, sid, turns, minutes, parent=None, start=None):
        start = start or at(18)
        self.conn.execute(
            "INSERT INTO sessions (client_id, session_id, agent, project_id, parent_id, started_at, last_seen_at, "
            "turns) VALUES (%s, %s, 'claude', %s, %s, %s, %s, %s)",
            (CLIENT, sid, self.project, parent, start, start + timedelta(minutes=minutes), turns))

    def setUp(self):
        super().setUp()
        self.session("s1", 3, 60)
        self.session("s2", 4, 5)
        self.session("sub", 9, 30, parent="s1")  # a subagent: its tokens count, not its turns or time
        self.use("u1", at(18), session="s1", tokens=10)
        self.use("u2", at(18, 11), session="s1", tokens=10)  # two calls in one session: its turns count once
        self.use("u3", at(18), session="s2", tokens=10)
        self.use("u4", at(18), session="sub", tokens=10, subagent=True)
        self.session("o1", 5, 10)
        self.use("o1", at(18), session="o1", ticket=self.other)

    def test_by_ticket_turns(self):
        rows = {r["ticket_id"]: r for r in queries.by_ticket(self.conn, self.NOVEMBER)}
        self.assertEqual(rows[self.ticket]["turns"], 7)
        self.assertEqual(rows[self.ticket]["sessions"], 3)  # the column keeps counting subagent sessions
        self.assertEqual(rows[self.ticket]["tokens"], 40)
        self.assertEqual(rows[self.other]["turns"], 5)

    def test_by_ticket_without_ticket_or_session_row(self):
        self.use("n1", at(18), session="s2", ticket=None)
        self.conn.execute("UPDATE usage SET ticket_id = NULL WHERE usage_id = 'n1'")
        self.use("m1", at(18), session="missing", ticket=self.other)  # usage whose session never synced
        rows = {r["ticket_id"]: r for r in queries.by_ticket(self.conn, self.NOVEMBER)}
        self.assertEqual(rows[None]["turns"], 4)
        self.assertEqual(rows[self.other]["turns"], 5)

    def test_inverted_session_counts_no_time(self):
        # A client clock that sends last_seen_at before started_at adds 0 seconds, not a negative time.
        self.session("skew", 1, -30)
        self.use("k1", at(18), session="skew", ticket=self.other)
        lifetime = queries.ticket_lifetime(self.conn, self.other)
        self.assertEqual(lifetime["session_seconds"], 600)

    def test_totals_turns(self):
        self.assertEqual(queries.totals(self.conn, self.NOVEMBER)["turns"], 12)
        october = queries.Filters.parse("2026-10-01", "2026-10-31")
        self.assertEqual(queries.totals(self.conn, october)["turns"], 0)

    def test_range_decides_which_sessions_count(self):
        self.session("s3", 6, 5, start=at(2))
        self.use("u5", at(2), session="s3")
        late = queries.Filters.parse("2026-11-10", "2026-11-30")
        rows = {r["ticket_id"]: r for r in queries.by_ticket(self.conn, late)}
        self.assertEqual(rows[self.ticket]["turns"], 7)
        self.assertEqual(queries.ticket_breakdown(self.conn, self.ticket, late)["totals"]["turns"], 7)
        self.assertEqual(queries.ticket_breakdown(self.conn, self.ticket, self.NOVEMBER)["totals"]["turns"], 13)

    def test_ticket_lifetime(self):
        life = queries.ticket_lifetime(self.conn, self.ticket)
        self.assertEqual((life["turns"], life["sessions"], life["tokens"]), (7, 2, 40))
        self.assertEqual(life["session_seconds"], 65 * 60)

    def test_wasted_sums(self):
        # R2: SUMS carries the wasted tokens and cost (0 when nothing is wasted), in every breakdown.
        self.conn.execute("UPDATE usage SET cost_usd = 0.5 WHERE usage_id IN ('u1', 'u4')")
        self.conn.execute("UPDATE usage SET wasted = true WHERE usage_id IN ('u1', 'u4')")  # one slice, its subagent
        rows = {r["ticket_id"]: r for r in queries.by_ticket(self.conn, self.NOVEMBER)}
        self.assertEqual((rows[self.ticket]["tokens"], rows[self.ticket]["wasted_tokens"]), (40, 20))
        self.assertEqual(rows[self.ticket]["wasted_cost"], 1.0)
        self.assertEqual((rows[self.other]["wasted_tokens"], rows[self.other]["wasted_cost"]), (0, 0.0))
        totals = queries.totals(self.conn, self.NOVEMBER)
        self.assertEqual((totals["wasted_tokens"], totals["wasted_cost"]), (20, 1.0))
        life = queries.ticket_lifetime(self.conn, self.ticket)
        self.assertEqual((life["wasted_tokens"], life["wasted_cost"]), (20, 1.0))
        self.assertEqual(queries.ticket_breakdown(self.conn, self.ticket, self.NOVEMBER)["totals"]["wasted_tokens"],
                         20)
        empty = queries.ticket_lifetime(self.conn, self.new_ticket("14"))
        self.assertEqual((empty["wasted_tokens"], empty["wasted_cost"]), (0, 0.0))

    def test_ticket_without_usage(self):
        third = self.new_ticket("14")
        life = queries.ticket_lifetime(self.conn, third)
        self.assertEqual((life["turns"], life["sessions"], life["session_seconds"]), (0, 0, None))
        october = queries.Filters.parse("2026-10-01", "2026-10-31")
        self.assertEqual(queries.ticket_breakdown(self.conn, self.ticket, october)["totals"]["turns"], 0)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class TrendsTest(DbCase):
    """Per-ticket effort by finish week (docs/prd/delivery-trends.md, M3 and M8)."""
    AUTUMN = queries.Filters.parse("2026-10-01", "2026-11-30")

    def done(self, name, when, turns=1, minutes=60, tokens=100, project=None, sid=None):
        """A ticket with one top-level session of `turns` turns and `minutes` long, and one usage row at `when`."""
        ticket = self.conn.execute(
            "INSERT INTO tickets (project_id, ticket) VALUES (%s, %s) RETURNING ticket_id",
            (project or self.project, name)).fetchone()["ticket_id"]
        self.session(sid or f"s-{name}", turns, minutes, project=project)
        self.use(f"u-{name}", when, session=sid or f"s-{name}", ticket=ticket, tokens=tokens, project=project)
        return ticket

    def session(self, sid, turns, minutes, parent=None, project=None):
        start = datetime(2026, 10, 1, tzinfo=timezone.utc)
        self.conn.execute(
            "INSERT INTO sessions (client_id, session_id, agent, project_id, parent_id, started_at, last_seen_at, "
            "turns) VALUES (%s, %s, 'claude', %s, %s, %s, %s, %s)",
            (CLIENT, sid, project or self.project, parent, start, start + timedelta(minutes=minutes), turns))

    def weeks(self, f=AUTUMN):
        return {r["week"].isoformat(): r for r in queries.ticket_trends(self.conn, f)}

    def test_weeks_start_on_monday(self):
        self.done("a", datetime(2026, 11, 1, 23, tzinfo=timezone.utc))   # a Sunday
        self.done("b", datetime(2026, 11, 2, 1, tzinfo=timezone.utc))    # the Monday after
        rows = queries.ticket_trends(self.conn, self.AUTUMN)
        self.assertEqual([(r["week"].isoformat(), r["tickets"]) for r in rows],
                         [("2026-10-26", 1), ("2026-11-02", 1)])

    def test_recently_used_ticket_is_not_finished(self):
        self.done("a", at(2))
        recent = self.done("b", at(3))
        self.use("u-b2", ago(2), session="s-b", ticket=recent)
        self.assertEqual({w: r["tickets"] for w, r in self.weeks().items()}, {"2026-11-02": 1})
        self.assertEqual(queries.trend_summary(self.conn, self.AUTUMN)["tickets"], 1)

    def test_untracked_and_ticketless_usage_excluded(self):
        self.done("a", at(2))
        untracked = self.done("UNTRACKED", at(3))
        self.conn.execute("UPDATE tickets SET validation_status = 'none' WHERE ticket_id = %s", (untracked,))
        self.use("n1", at(4), session="s-a")
        self.conn.execute("UPDATE usage SET ticket_id = NULL WHERE usage_id = 'n1'")
        week = self.weeks()["2026-11-02"]
        self.assertEqual((week["tickets"], week["tokens_p50"]), (1, 100))

    def test_project_filter(self):
        other = self.conn.execute(
            "INSERT INTO projects (provider, repo) VALUES ('github', 'acme/other') RETURNING project_id"
        ).fetchone()["project_id"]
        self.done("a", at(2))
        self.done("b", at(3), project=other)
        mine = queries.Filters.parse("2026-10-01", "2026-11-30", str(self.project))
        self.assertEqual(self.weeks(mine)["2026-11-02"]["tickets"], 1)
        self.assertEqual(self.weeks()["2026-11-02"]["tickets"], 2)
        self.assertEqual(queries.trend_summary(self.conn, mine)["tickets"], 1)

    def test_subagent_tokens_count_but_not_its_turns(self):
        ticket = self.done("a", at(2), turns=3, minutes=90, tokens=100)
        self.session("sub", 9, 30, parent="s-a")
        self.use("u-sub", at(2), session="sub", ticket=ticket, tokens=50, subagent=True)
        week = self.weeks()["2026-11-02"]
        self.assertEqual((week["turns_p50"], week["sessions_p50"], week["hours_p50"], week["tokens_p50"]),
                         (3, 1, 1.5, 150))

    def test_whole_ticket_counts_when_it_finished_in_range(self):
        ticket = self.done("a", at(3), turns=3, tokens=100)
        self.session("early", 2, 30)
        self.use("u-early", datetime(2026, 10, 20, tzinfo=timezone.utc), session="early", ticket=ticket, tokens=40)
        november = queries.Filters.parse("2026-11-01", "2026-11-30")
        week = self.weeks(november)["2026-11-02"]
        self.assertEqual((week["turns_p50"], week["sessions_p50"], week["tokens_p50"], week["hours_p50"]),
                         (5, 2, 140, 1.5))
        october = queries.Filters.parse("2026-10-01", "2026-10-31")
        self.assertEqual(queries.ticket_trends(self.conn, october), [])  # finished in November, not October

    def test_ticket_without_session_rows(self):
        ticket = self.new_ticket("a")
        self.use("u-a", at(2), session="never-synced", ticket=ticket, tokens=70)
        week = self.weeks()["2026-11-02"]
        self.assertEqual((week["turns_p50"], week["sessions_p50"], week["hours_p50"], week["tokens_p50"]),
                         (0, 0, 0, 70))

    def test_median_and_p75(self):
        self.done("a", at(2), turns=1, minutes=60, tokens=100)
        self.done("b", at(3), turns=2, minutes=120, tokens=200)
        self.done("c", at(4), turns=10, minutes=360, tokens=400)
        week = self.weeks()["2026-11-02"]
        self.assertEqual(week["tickets"], 3)
        self.assertEqual((week["turns_p50"], week["turns_p75"]), (2, 6))
        self.assertEqual((week["tokens_p50"], week["tokens_p75"]), (200, 300))
        self.assertEqual((week["sessions_p50"], week["sessions_p75"]), (1, 1))
        self.assertEqual((week["hours_p50"], week["hours_p75"]), (2, 4))
        self.assertIsInstance(week["turns_p50"], float)
        summary = queries.trend_summary(self.conn, self.AUTUMN)
        self.assertEqual((summary["tickets"], summary["turns_p50"], summary["tokens_p50"], summary["sessions_p50"],
                          summary["hours_p50"]), (3, 2, 200, 1, 2))

    def test_summary_over_weeks_and_empty(self):
        self.done("a", at(2), turns=1)
        self.done("b", at(9), turns=3)
        self.assertEqual(queries.trend_summary(self.conn, self.AUTUMN)["turns_p50"], 2)
        empty = queries.trend_summary(self.conn, queries.Filters.parse("2026-09-01", "2026-09-30"))
        self.assertEqual(empty, {"tickets": 0, "turns_p50": None, "tokens_p50": None, "sessions_p50": None,
                                 "hours_p50": None})
        self.assertEqual(queries.ticket_trends(self.conn, queries.Filters.parse("2026-09-01", "2026-09-30")), [])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ActivityTest(DbCase):
    """The activity flow's buckets (docs/prd/activity-flow.md, D1)."""
    NOVEMBER = queries.Filters.parse("2026-11-01", "2026-11-30")  # 30 days: 3-hour buckets

    def rows(self, f=None):
        return queries.activity(self.conn, f or self.NOVEMBER)

    def test_same_bucket_and_combination_sum(self):
        self.conn.execute("UPDATE clients SET user_name = 'ana', host = 'lap'")
        self.use("u1", at(2, 9), tokens=10, cost=0.25, model="m")
        self.use("u2", at(2, 11), tokens=5, model="m")  # same 3-hour bucket; NULL cost adds nothing
        self.use("u3", at(2, 12), tokens=1, model="m")  # the next bucket
        rows = self.rows()
        self.assertEqual([(r["bucket"], r["calls"], r["tokens"], r["cost"]) for r in rows],
                         [(11, 2, 15, 0.25), (12, 1, 1, 0.0)])
        self.assertEqual({k: rows[0][k] for k in ("user_name", "host", "agent", "model", "ticket_id", "ticket",
                                                   "repo")},
                         {"user_name": "ana", "host": "lap", "agent": "claude", "model": "m",
                          "ticket_id": self.ticket, "ticket": "12", "repo": "acme/widgets"})

    def test_range_edges(self):
        self.use("first", datetime(2026, 11, 1, tzinfo=timezone.utc))
        self.use("last", datetime(2026, 12, 1, tzinfo=timezone.utc) - timedelta(microseconds=1), session="s2")
        self.use("after", datetime(2026, 12, 1, tzinfo=timezone.utc), session="s3")
        self.use("before", datetime(2026, 10, 31, 23, 59, tzinfo=timezone.utc), session="s4")
        self.assertEqual([(r["bucket"], r["calls"]) for r in self.rows()],
                         [(0, 1), (queries.ACTIVITY_BUCKETS - 1, 1)])
        day = self.rows(queries.Filters.parse("2026-11-30", "2026-11-30"))  # one day: 6-minute buckets
        self.assertEqual([r["bucket"] for r in day], [239])

    def test_groups_and_filters(self):
        gadgets = self.conn.execute(
            "INSERT INTO projects (provider, repo) VALUES ('github', 'acme/gadgets') RETURNING project_id"
        ).fetchone()["project_id"]
        twelve = self.conn.execute("INSERT INTO tickets (project_id, ticket) VALUES (%s, '12') RETURNING ticket_id",
                                   (gadgets,)).fetchone()["ticket_id"]
        self.use("u1", at(2), tokens=1)
        self.use("u2", at(2), tokens=2, project=gadgets, ticket=twelve)  # same ticket name, another project
        self.use("u3", at(2), tokens=4, agent="codex")
        self.conn.execute(
            "INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, recorded_at, input_tokens) "
            "VALUES (%s, 'u4', 's1', 'claude', %s, %s, 8)", (CLIENT, gadgets, at(2)))
        rows = self.rows()
        self.assertEqual(sorted((r["repo"], r["ticket_id"] or 0, r["agent"], r["tokens"]) for r in rows),
                         [("acme/gadgets", 0, "claude", 8), ("acme/gadgets", twelve, "claude", 2),
                          ("acme/widgets", self.ticket, "claude", 1), ("acme/widgets", self.ticket, "codex", 4)])
        self.assertIsNone(next(r for r in rows if r["ticket_id"] is None)["ticket"])
        f = queries.Filters.parse("2026-11-01", "2026-11-30", project=str(gadgets))
        self.assertEqual(sorted(r["tokens"] for r in self.rows(f)), [2, 8])
        f = queries.Filters.parse("2026-11-01", "2026-11-30", agent="codex")
        self.assertEqual([r["tokens"] for r in self.rows(f)], [4])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class LatestScoresTest(DbCase):
    def test_latest_scores(self):
        self.conn.execute("UPDATE tickets SET state = 'open'")
        self.score(at(1), answers=tier("easy"))
        self.score(at(2), answers=tier("hard"), late=True)
        self.score(at(3), error="decider down")
        self.score(at(1), ticket=self.other, error="old error")
        self.score(at(2), ticket=self.other, error="new error")
        closed = self.new_ticket("14")
        self.conn.execute("UPDATE tickets SET state = 'closed' WHERE ticket_id = %s", (closed,))
        self.score(at(1), ticket=closed, answers=tier("easy"))
        fresh = self.new_ticket("15")
        self.conn.execute("UPDATE tickets SET state = 'open' WHERE ticket_id = %s", (fresh,))
        self.use("u1", at(4))
        rows = {r["ticket_id"]: r for r in queries.latest_scores(self.conn, self.project)}
        self.assertEqual(set(rows), {self.ticket, self.other, fresh})
        mine = rows[self.ticket]
        self.assertEqual((mine["ticket"], mine["answers"], mine["late"], mine["scored_at"], mine["error"]),
                         ("12", tier("hard"), True, at(2), None))
        self.assertEqual((rows[self.other]["answers"], rows[self.other]["error"]), (None, "new error"))
        self.assertEqual((rows[fresh]["answers"], rows[fresh]["error"]), (None, None))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class SettingsTest(DbCase):
    def test_app_settings(self):
        self.assertEqual(queries.get_app_settings(self.conn), {})
        queries.set_app_setting(self.conn, "hourly_rate", "80")
        queries.set_app_setting(self.conn, "budget_model", "opus")
        queries.set_app_setting(self.conn, "hourly_rate", "90")
        self.assertEqual(queries.get_app_settings(self.conn), {"hourly_rate": "90", "budget_model": "opus"})
        queries.set_app_setting(self.conn, "hourly_rate", None)
        queries.set_app_setting(self.conn, "budget_model", "")
        self.assertEqual(queries.get_app_settings(self.conn), {})

    def test_project_budgeting(self):
        self.assertEqual(queries.project_budgeting(self.conn, self.project),
                         {"budget_model": None, "usd_per_mtok": None, "hourly_rate": None})
        queries.set_project_budgeting(self.conn, self.project, "opus", 4.5, 100.0)
        self.assertEqual(queries.project_budgeting(self.conn, self.project),
                         {"budget_model": "opus", "usd_per_mtok": 4.5, "hourly_rate": 100.0})
        queries.set_project_budgeting(self.conn, self.project, None, None, 100.0)
        self.assertIsNone(queries.project_budgeting(self.conn, self.project)["usd_per_mtok"])

    def test_ticket_effort(self):
        self.assertIsNone(queries.ticket_effort(self.conn, self.ticket))
        queries.set_ticket_effort(self.conn, self.ticket, 1.5, None)
        queries.set_ticket_effort(self.conn, self.ticket, 2.0, 6.0)
        row = queries.ticket_effort(self.conn, self.ticket)
        self.assertEqual((row["review_hours"], row["by_hand_hours"]), (2.0, 6.0))
        self.assertIsNotNone(row["entered_at"])
        queries.set_ticket_effort(self.conn, self.ticket, None, None)
        self.assertIsNone(queries.ticket_effort(self.conn, self.ticket))

    def test_ticket_prs(self):
        self.assertEqual(queries.ticket_prs(self.conn, self.ticket), [])
        for n, merged in ((7, at(3)), (5, at(1))):
            self.conn.execute("INSERT INTO ticket_prs (ticket_id, pr_number, merged_at, review_rounds) "
                              "VALUES (%s, %s, %s, 2)", (self.ticket, n, merged))
        self.assertEqual([r["pr_number"] for r in queries.ticket_prs(self.conn, self.ticket)], [5, 7])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class RetrainOutcomeTest(DbCase):
    def test_queued_then_finished(self):
        self.assertIsNone(queries.retrain_outcome(self.conn, self.project))
        queries.queue_retrain(self.conn, self.project)
        row = queries.retrain_outcome(self.conn, self.project)
        self.assertEqual((row["message"], row["error"], row["at"]), (None, None, None))
        self.assertIsNotNone(row["queued_at"])
        self.assertTrue(row["pending"])
        queries.save_retrain_outcome(self.conn, self.project, "tokens model: promoted.", None)
        done = queries.retrain_outcome(self.conn, self.project)
        self.assertEqual(done["message"], "tokens model: promoted.")
        self.assertEqual(done["queued_at"], row["queued_at"])      # the outcome keeps when it was queued
        self.assertIsNotNone(done["at"])
        self.assertFalse(done["pending"])
        # Queued again: pending, and the previous outcome is kept until the new one arrives.
        queries.queue_retrain(self.conn, self.project)
        again = queries.retrain_outcome(self.conn, self.project)
        self.assertTrue(again["pending"])
        self.assertEqual((again["message"], again["at"]), (done["message"], done["at"]))

    def test_outcome_without_queue_and_scopes(self):
        queries.save_retrain_outcome(self.conn, None, None, "boom")
        row = queries.retrain_outcome(self.conn, None)
        self.assertEqual(row["error"], "boom")
        self.assertIsNone(row["queued_at"])
        self.assertFalse(row["pending"])
        queries.queue_retrain(self.conn, None)
        self.assertTrue(queries.retrain_outcome(self.conn, None)["pending"])
        self.assertIsNone(queries.retrain_outcome(self.conn, self.project))   # pooled is its own scope

    def test_queue_and_save_in_one_transaction_is_not_pending(self):
        with self.conn.transaction():
            queries.queue_retrain(self.conn, self.project)
            queries.save_retrain_outcome(self.conn, self.project, "done", None)
        self.assertFalse(queries.retrain_outcome(self.conn, self.project)["pending"])

    def test_unqueue_restores_the_previous_state(self):
        # A row the queue created goes away; an earlier outcome and queued_at come back.
        queries.unqueue_retrain(self.conn, self.project, queries.queue_retrain(self.conn, self.project))
        self.assertIsNone(queries.retrain_outcome(self.conn, self.project))
        queries.queue_retrain(self.conn, None)
        queries.save_retrain_outcome(self.conn, None, "done", None)
        before = queries.retrain_outcome(self.conn, None)
        queries.unqueue_retrain(self.conn, None, queries.queue_retrain(self.conn, None))
        self.assertEqual(queries.retrain_outcome(self.conn, None), before)
        # Queued again meanwhile: that newer queue is kept.
        queued = queries.queue_retrain(self.conn, None)
        newer = queries.queue_retrain(self.conn, None)[1]
        queries.unqueue_retrain(self.conn, None, queued)
        self.assertEqual(queries.retrain_outcome(self.conn, None)["queued_at"], newer)

    def test_a_queue_older_than_the_stale_limit_is_stale_not_pending(self):
        self.assertEqual(queries.RETRAIN_STALE, timedelta(minutes=30))
        queries.queue_retrain(self.conn, self.project)
        row = queries.retrain_outcome(self.conn, self.project)
        self.assertEqual((row["pending"], row["stale"]), (True, False))
        self.conn.execute("UPDATE retrain_outcomes SET queued_at = now() - interval '31 minutes' WHERE scope = %s",
                          (self.project,))
        row = queries.retrain_outcome(self.conn, self.project)
        self.assertEqual((row["pending"], row["stale"]), (False, True))
        # An outcome newer than the queue: neither
        queries.save_retrain_outcome(self.conn, self.project, "done", None)
        row = queries.retrain_outcome(self.conn, self.project)
        self.assertEqual((row["pending"], row["stale"]), (False, False))
        # Never queued: neither
        queries.save_retrain_outcome(self.conn, None, "done", None)
        row = queries.retrain_outcome(self.conn, None)
        self.assertEqual((row["pending"], row["stale"]), (False, False))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ClaimRetryTest(DbCase):
    def test_one_claim_until_it_is_due(self):
        self.assertTrue(queries.claim_retry(self.conn, "score", 300))
        self.assertFalse(queries.claim_retry(self.conn, "score", 300))
        self.assertTrue(queries.claim_retry(self.conn, "other", 300))      # per job name
        self.conn.execute("UPDATE job_state SET retry_at = now() WHERE name = 'score'")
        self.assertTrue(queries.claim_retry(self.conn, "score", 300))
        left = self.conn.execute("SELECT retry_at - now() AS left FROM job_state WHERE name = 'score'").fetchone()
        self.assertAlmostEqual(left["left"].total_seconds(), 300, delta=5)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class LoginFailuresTest(DbCase):
    """docs/prd/dashboard-login.md R2, R4 and R7."""
    IP = "203.0.113.7"

    def row(self, ip=IP):
        return self.conn.execute("SELECT failures, next_at - last_at AS delay FROM login_failures WHERE ip = %s",
                                 (ip,)).fetchone()

    def age(self, minutes, ip=IP):
        self.conn.execute("""UPDATE login_failures SET last_at = last_at - make_interval(mins => %s),
                                                       next_at = next_at - make_interval(mins => %s)
                             WHERE ip = %s""", (minutes, minutes, ip))

    def test_counting_and_delay(self):
        self.assertIsNone(queries.login_wait(self.conn, self.IP))
        self.assertEqual(queries.record_login_failure(self.conn, self.IP), (1, 0))
        self.assertEqual(self.row()["failures"], 1)
        self.assertEqual(queries.record_login_failure(self.conn, self.IP), (2, 0))
        self.assertIsNone(queries.login_wait(self.conn, self.IP))
        self.assertEqual(queries.record_login_failure(self.conn, self.IP), (3, 1))
        wait = queries.login_wait(self.conn, self.IP)
        self.assertIsInstance(wait, int)
        self.assertTrue(1 <= wait <= 2, wait)
        self.assertEqual(queries.record_login_failure(self.conn, self.IP), (4, 2))
        row = self.row()
        self.assertEqual((row["failures"], row["delay"].total_seconds()), (4, 2))
        # Past next_at: allowed again
        self.conn.execute("UPDATE login_failures SET next_at = now() - interval '1 second'")
        self.assertIsNone(queries.login_wait(self.conn, self.IP))

    def test_delay_caps(self):
        # A count far past the cap: 2 ** 38 must not be computed into the delay
        self.conn.execute("""INSERT INTO login_failures (ip, failures, last_at, next_at)
                             VALUES (%s, 40, now(), now())""", (self.IP,))
        self.assertEqual(queries.record_login_failure(self.conn, self.IP), (41, 300))
        self.assertEqual(queries.record_login_failure(self.conn, self.IP), (42, 300))
        self.assertEqual(queries.login_wait(self.conn, self.IP), 300)
        self.conn.execute("UPDATE login_failures SET failures = 10")   # the 11th: 2 ** 8
        self.assertEqual(queries.record_login_failure(self.conn, self.IP), (11, 256))

    def test_forget_window(self):
        for _ in range(4):
            queries.record_login_failure(self.conn, self.IP)
        self.age(16)
        # Shift next_at forward again: a forgotten row never throttles, whatever next_at says
        self.conn.execute("UPDATE login_failures SET next_at = now() + interval '1 minute'")
        self.assertIsNone(queries.login_wait(self.conn, self.IP))
        self.assertEqual(queries.record_login_failure(self.conn, self.IP), (1, 0))
        self.assertEqual(self.row()["failures"], 1)

    def test_clear(self):
        for _ in range(4):
            queries.record_login_failure(self.conn, self.IP)
        queries.record_login_failure(self.conn, "198.51.100.1")
        queries.clear_login_failures(self.conn, self.IP)
        self.assertIsNone(self.row())
        self.assertIsNone(queries.login_wait(self.conn, self.IP))
        self.assertEqual(self.row("198.51.100.1")["failures"], 1)

    def test_cleanup_of_forgotten_rows(self):
        queries.record_login_failure(self.conn, "198.51.100.1")
        queries.record_login_failure(self.conn, "198.51.100.2")
        self.age(16, "198.51.100.1")
        self.age(10, "198.51.100.2")
        queries.record_login_failure(self.conn, self.IP)
        ips = {r["ip"] for r in self.conn.execute("SELECT ip FROM login_failures")}
        self.assertEqual(ips, {self.IP, "198.51.100.2"})

    def test_parallel_failures_all_count(self):
        import threading
        url = make_conninfo(TEST_DB, options=f"-c search_path={self.schema}")
        barrier = threading.Barrier(10)
        errors = []

        def fail():
            try:
                with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
                    barrier.wait()
                    queries.record_login_failure(conn, self.IP)
            except Exception as exc:  # reported below; a thread's exception would be lost
                errors.append(exc)

        threads = [threading.Thread(target=fail) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.row()["failures"], 10)

    def test_parallel_attempts_get_one_check(self):
        # The guard takes the IP's lock first, so a burst at a throttled IP whose wait just ended gets one
        # credential check, not one per connection (R7).
        import threading
        self.conn.execute("""INSERT INTO login_failures (ip, failures, last_at, next_at)
                             VALUES (%s, 20, now(), now() - interval '1 second')""", (self.IP,))
        url = make_conninfo(TEST_DB, options=f"-c search_path={self.schema}")
        barrier = threading.Barrier(10)
        checked, errors = [], []

        def attempt():
            try:
                with psycopg.connect(url, row_factory=dict_row) as conn:  # one transaction, like the guard
                    barrier.wait()
                    queries.lock_login_ip(conn, self.IP)
                    if queries.login_wait(conn, self.IP) is None:
                        checked.append(1)
                        queries.record_login_failure(conn, self.IP)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=attempt) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(checked), 1)
        self.assertEqual(self.row()["failures"], 21)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ApiKeysTest(DbCase):
    def client(self, key_id, last_seen, user="ann"):
        self.conn.execute("INSERT INTO clients (client_id, user_name, host, api_key_name, api_key_id, last_seen) "
                          "VALUES (%s, %s, 'box', 'k', %s, %s)", (str(uuid.uuid4()), user, key_id, last_seen))

    def test_create_lookup_revoke(self):
        row = queries.create_api_key(self.conn, "laptop", "tt_secret", "admin")
        self.assertEqual((row["key_id"], row["key_hash"], row["name"], row["created_by"], row["revoked_at"]),
                         (key_id("tt_secret"), key_hash("tt_secret"), "laptop", "admin", None))
        self.assertIsNotNone(row["created_at"])
        self.assertEqual(queries.api_key_by_hash(self.conn, key_hash("tt_secret")), ("laptop", key_id("tt_secret")))
        self.assertIsNone(queries.api_key_by_hash(self.conn, key_hash("tt_other")))
        self.assertTrue(queries.has_active_api_key(self.conn))
        self.assertTrue(queries.revoke_api_key(self.conn, key_id("tt_secret")))
        self.assertIsNone(queries.api_key_by_hash(self.conn, key_hash("tt_secret")))
        self.assertFalse(queries.has_active_api_key(self.conn))
        self.assertFalse(queries.revoke_api_key(self.conn, key_id("tt_secret")))    # already revoked
        self.assertFalse(queries.revoke_api_key(self.conn, "nope"))

    def test_the_key_is_stored_nowhere(self):
        queries.create_api_key(self.conn, "laptop", "tt_secret", "admin")
        row = self.conn.execute("SELECT * FROM api_keys").fetchone()
        self.assertNotIn("tt_secret", [str(v) for v in row.values()])

    def test_active_names_are_unique_ignoring_case(self):
        queries.create_api_key(self.conn, "laptop", "tt_a", None)
        with self.assertRaises(psycopg.errors.UniqueViolation):
            queries.create_api_key(self.conn, "LAPTOP", "tt_b", None)
        queries.revoke_api_key(self.conn, key_id("tt_a"))
        queries.create_api_key(self.conn, "Laptop", "tt_b", None)
        self.assertEqual(queries.active_api_key_names(self.conn), ["Laptop"])

    def test_listing_and_active_names(self):
        queries.create_api_key(self.conn, "old", "tt_old", None)
        queries.revoke_api_key(self.conn, key_id("tt_old"))
        queries.create_api_key(self.conn, "busy", "tt_busy", "admin")
        queries.create_api_key(self.conn, "idle", "tt_idle", None)
        rows = queries.api_keys(self.conn)
        self.assertEqual([r["name"] for r in rows][2], "old")                       # revoked keys last
        self.assertIsNotNone(rows[2]["revoked_at"])
        self.assertNotIn("key_hash", rows[0])
        self.assertEqual(sorted(queries.active_api_key_names(self.conn)), ["busy", "idle"])

    def test_clients_newest_first(self):
        self.client("x", at(2), user="early")
        self.client("x", at(9), user="late")
        names = [r["user_name"] for r in queries.clients(self.conn)]
        self.assertEqual(names, [None, "late", "early"])                            # setUp's client: seen now


REMOTE = "git@github.com:acme/widgets.git"


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class SliceCorrectionsTest(DbCase):
    """Reassigning and wasting slices (docs/prd/session-corrections.md C1-C6)."""

    def setUp(self):
        super().setUp()
        self.conn.execute("UPDATE clients SET user_name = 'ann', host = 'box'")
        self.third = self.new_ticket("14")
        # s1 worked on #12 with a subagent (sub) that has one of its own (subsub), then switched to #14.
        self.session("s1")
        self.session("sub", parent="s1")
        self.session("subsub", parent="sub")
        self.row("u1", "s1", self.ticket, 100, at(1))
        self.row("u2", "sub", self.ticket, 20, at(2), subagent=True)
        self.row("u3", "subsub", self.ticket, 3, at(3), subagent=True)
        self.row("u4", "s1", self.third, 1000, at(4))

    def session(self, sid, parent=None, remote=REMOTE):
        self.conn.execute(
            "INSERT INTO sessions (client_id, session_id, agent, project_id, parent_id, repo_remote, started_at, "
            "last_seen_at) VALUES (%s, %s, 'claude', %s, %s, %s, %s, %s)",
            (CLIENT, sid, self.project, parent, remote, at(1), at(1)))

    def row(self, uid, session, ticket, tokens, when, subagent=False):
        """A usage row as ingest stores it: effective = reported ticket until corrections are applied."""
        self.use(uid, when, session=session, ticket=ticket, tokens=tokens, cost=tokens / 1000, subagent=subagent)
        self.conn.execute("UPDATE usage SET reported_ticket_id = ticket_id WHERE usage_id = %s", (uid,))

    def tickets(self):
        return {r["usage_id"]: (r["ticket_id"], r["reported_ticket_id"], r["wasted"]) for r in self.conn.execute(
            "SELECT usage_id, ticket_id, reported_ticket_id, wasted FROM usage")}

    def correct(self, session="s1", from_ticket=None, **kw):
        return queries.correct_slice(self.conn, CLIENT, session, from_ticket or self.ticket, set_by="admin", **kw)

    def corrections(self):
        return self.conn.execute("SELECT session_id, from_ticket_id, to_ticket_id, wasted, set_by "
                                 "FROM slice_corrections ORDER BY session_id, from_ticket_id").fetchall()

    def events(self):
        return [(e["session_id"], e["from_ticket_id"], e["old_ticket_id"], e["new_ticket_id"], e["wasted"],
                 e["set_by"]) for e in self.conn.execute(
            "SELECT * FROM slice_correction_events ORDER BY event_id")]

    def test_reassign_moves_subagents_at_any_depth_and_only_that_slice(self):
        self.assertEqual(self.correct(to_ticket_id=self.other), "ok")
        t, o, th = self.ticket, self.other, self.third
        self.assertEqual(self.tickets(), {"u1": (o, t, False), "u2": (o, t, False), "u3": (o, t, False),
                                          "u4": (th, th, False)})   # the session's #14 slice stays put
        self.assertEqual(self.corrections(), [{"session_id": "s1", "from_ticket_id": t, "to_ticket_id": o,
                                               "wasted": False, "set_by": "admin"}])
        self.assertEqual(self.events(), [("s1", t, t, o, False, "admin")])

    def test_undo_deletes_the_correction(self):
        self.correct(to_ticket_id=self.other)
        self.assertEqual(self.correct(to_ticket_id=self.ticket), "ok")
        self.assertEqual({k: v[0] for k, v in self.tickets().items()},
                         {"u1": self.ticket, "u2": self.ticket, "u3": self.ticket, "u4": self.third})
        self.assertEqual(self.corrections(), [])
        self.assertEqual(self.events()[-1], ("s1", self.ticket, self.other, self.ticket, False, "admin"))

    def test_wasted_on_and_off_keeps_the_reassignment(self):
        self.assertEqual(self.correct(wasted=True), "ok")
        self.assertEqual({k: v[2] for k, v in self.tickets().items()},
                         {"u1": True, "u2": True, "u3": True, "u4": False})
        self.assertEqual(self.corrections()[0]["to_ticket_id"], None)    # wasted only: kept, not reassigned
        self.correct(to_ticket_id=self.other)                            # the flag survives a reassignment
        self.assertEqual(self.tickets()["u2"], (self.other, self.ticket, True))
        self.correct(wasted=False)                                       # and a reassignment survives clearing it
        self.assertEqual(self.tickets()["u2"], (self.other, self.ticket, False))
        self.assertEqual(len(self.corrections()), 1)
        self.correct(to_ticket_id=self.ticket)                           # neither: the row goes
        self.assertEqual(self.corrections(), [])
        self.assertEqual(self.events(), [
            ("s1", self.ticket, self.ticket, self.ticket, True, "admin"),
            ("s1", self.ticket, self.ticket, self.other, True, "admin"),
            ("s1", self.ticket, self.other, self.other, False, "admin"),
            ("s1", self.ticket, self.other, self.ticket, False, "admin")])

    def test_no_change_writes_no_event(self):
        self.assertEqual(self.correct(wasted=False), "ok")
        self.assertEqual(self.correct(to_ticket_id=self.ticket), "ok")
        self.assertEqual((self.corrections(), self.events()), ([], []))

    def assert_nothing_written(self):
        self.assertEqual((self.corrections(), self.events()), ([], []))
        self.assertTrue(all(v[0] == v[1] and not v[2] for v in self.tickets().values()))

    def test_no_remote(self):
        self.session("bare", remote="")
        self.row("b1", "bare", self.ticket, 5, at(5))
        self.session("nulled", remote=None)
        self.row("n1", "nulled", self.ticket, 5, at(5))
        self.row("o1", "orphan", self.ticket, 5, at(5))      # its session row hasn't synced: its own root
        for sid in ("bare", "nulled", "orphan"):
            self.assertEqual(self.correct(session=sid, to_ticket_id=self.other), "no-remote")
            self.assertEqual(self.correct(session=sid, wasted=True), "no-remote")
        self.assert_nothing_written()

    def test_unknown(self):
        self.assertEqual(self.correct(from_ticket=self.other, wasted=True), "unknown")   # no usage reported there
        self.assertEqual(self.correct(session="sub", wasted=True), "unknown")            # not a root session
        self.assertEqual(self.correct(session="nope", wasted=True), "unknown")
        self.assertEqual(self.correct(wasted=True, current_ticket_id=self.other), "unknown")  # moved meanwhile
        self.assert_nothing_written()
        self.assertEqual(self.correct(wasted=True, current_ticket_id=self.ticket), "ok")

    def test_target_in_another_project(self):
        elsewhere = self.conn.execute("INSERT INTO projects (provider, repo) VALUES ('github', 'acme/other') "
                                      "RETURNING project_id").fetchone()["project_id"]
        foreign = self.conn.execute("INSERT INTO tickets (project_id, ticket) VALUES (%s, '#1') RETURNING ticket_id",
                                    (elsewhere,)).fetchone()["ticket_id"]
        self.assertEqual(self.correct(to_ticket_id=foreign), "other-project")
        self.assert_nothing_written()

    def test_apply_corrections_to_late_rows(self):
        self.correct(to_ticket_id=self.other, wasted=True)
        # A new row of the subagent, as ingest writes it (reported = effective), and the resend of an old one.
        self.row("u5", "subsub", self.ticket, 7, at(6), subagent=True)
        self.conn.execute("UPDATE usage SET ticket_id = reported_ticket_id, wasted = false WHERE usage_id = 'u1'")
        # A row whose session row arrives later: until then it is its own root, uncorrected.
        self.row("u6", "late", self.ticket, 9, at(6), subagent=True)
        self.use("x1", at(6), session="nameless", ticket=self.ticket)   # pre-upgrade: no reported ticket stored
        self.assertEqual(queries.apply_corrections(self.conn, CLIENT, ["subsub", "s1", "late", "nameless"]), 2)
        rows = self.tickets()
        self.assertEqual((rows["u1"], rows["u5"]), ((self.other, self.ticket, True),) * 2)
        self.assertEqual(rows["u6"], (self.ticket, self.ticket, False))
        self.assertEqual(rows["x1"], (self.ticket, None, False))      # uncorrected: left alone
        self.session("late", parent="sub")
        self.assertEqual(queries.apply_corrections(self.conn, CLIENT, ["late"]), 1)
        self.assertEqual(self.tickets()["u6"], (self.other, self.ticket, True))
        self.assertEqual(queries.apply_corrections(self.conn, CLIENT, ["late"]), 0)   # nothing left to change
        # Another client's sessions of the same id are not touched.
        stranger = str(uuid.uuid4())
        self.conn.execute("INSERT INTO clients (client_id) VALUES (%s)", (stranger,))
        self.use("z1", at(6), session="s1", ticket=self.ticket, client=stranger)
        self.conn.execute("UPDATE usage SET reported_ticket_id = ticket_id WHERE usage_id = 'z1'")
        self.assertEqual(queries.apply_corrections(self.conn, stranger, ["s1"]), 0)
        self.assertEqual(queries.apply_corrections(self.conn, CLIENT, []), 0)

    def test_apply_corrections_for_one_reported_ticket(self):
        self.conn.execute("INSERT INTO slice_corrections (client_id, session_id, from_ticket_id, to_ticket_id) "
                          "VALUES (%s, 's1', %s, %s), (%s, 's1', %s, %s)",
                          (CLIENT, self.ticket, self.other, CLIENT, self.third, self.other))
        self.assertEqual(queries.apply_corrections(self.conn, CLIENT, ["s1"], from_ticket_id=self.third), 1)
        self.assertEqual(self.tickets()["u4"][0], self.other)
        self.assertEqual(self.tickets()["u1"][0], self.ticket)

    def test_parent_cycles_end(self):
        self.session("a", parent="b")
        self.session("b", parent="a")
        self.row("c1", "a", self.ticket, 1, at(6))
        self.assertEqual(queries.apply_corrections(self.conn, CLIENT, ["a", "b"]), 0)
        self.assertIn(self.correct(session="a", wasted=True), ("unknown", "no-remote"))
        self.assertEqual(len(queries.slices(self.conn, self.ticket)[0]), 2)

    def test_slices_and_moved_away(self):
        self.session("s2")
        self.row("v1", "s2", self.ticket, 50, at(9))
        self.session("bare", remote="")
        self.row("b1", "bare", self.ticket, 5, at(8))
        self.correct(to_ticket_id=self.other, wasted=True)
        self.correct(session="s1", from_ticket=self.third, to_ticket_id=self.other)
        here, total = queries.slices(self.conn, self.ticket)
        self.assertEqual(total, 2)
        self.assertEqual([(s["session_id"], s["tokens"], s["correctable"], s["moved"]) for s in here],
                         [("s2", 50, True, False), ("bare", 5, False, False)])    # newest first
        s2 = here[0]
        self.assertEqual((s2["client_id"], s2["reported_ticket_id"], s2["reported_ticket"], s2["user_name"],
                          s2["host"], s2["agent"], s2["started"], s2["calls"], s2["wasted"]),
                         (uuid.UUID(CLIENT), self.ticket, "12", "ann", "box", "claude", at(9), 1, False))
        there = {s["reported_ticket_id"]: s for s in queries.slices(self.conn, self.other)[0]}
        self.assertEqual(set(there), {self.ticket, self.third})
        moved = there[self.ticket]
        self.assertEqual((moved["session_id"], moved["tokens"], moved["calls"], moved["moved"], moved["wasted"],
                          moved["reported_ticket"], moved["started"]),
                         ("s1", 123, 3, True, True, "12", at(1)))
        self.assertAlmostEqual(moved["cost"], 0.123)
        self.assertEqual(there[self.third]["wasted"], False)
        away = queries.moved_away(self.conn, self.ticket)
        self.assertEqual([(s["session_id"], s["reported_ticket_id"], s["ticket_id"], s["ticket"], s["tokens"])
                          for s in away], [("s1", self.ticket, self.other, "13", 123)])
        self.assertEqual(queries.moved_away(self.conn, self.other), [])

    def test_slices_are_capped(self):
        for n in range(3):
            self.session(f"n{n}")
            self.row(f"n{n}", f"n{n}", self.ticket, 1, at(10 + n))
        with mock.patch.object(queries, "SLICES_SHOWN", 2):
            rows, total = queries.slices(self.conn, self.ticket)
        self.assertEqual(([s["session_id"] for s in rows], total), (["n2", "n1"], 4))   # newest first; s1 is 4th
        self.assertEqual(len(queries.slices(self.conn, self.ticket)[0]), 4)

    def test_rows_from_before_corrections(self):
        # A pre-upgrade row has no reported ticket: it counts as reported under its ticket_id (never corrected).
        self.session("old")
        self.use("o1", at(6), session="old", ticket=self.ticket, tokens=5)
        self.session("old2")
        self.use("o2", at(7), session="old2", ticket=self.ticket, tokens=5)
        listed = {s["session_id"]: s for s in queries.slices(self.conn, self.ticket)[0]}
        self.assertEqual((listed["old"]["reported_ticket_id"], listed["old"]["correctable"], listed["old"]["moved"]),
                         (self.ticket, True, False))
        self.assertEqual(self.correct(session="old", to_ticket_id=self.other), "ok")
        self.assertEqual(self.tickets()["o1"], (self.other, self.ticket, False))   # the original is kept
        self.assertEqual([s["session_id"] for s in queries.moved_away(self.conn, self.ticket)], ["old"])
        self.assertEqual(self.correct(session="old", to_ticket_id=self.ticket), "ok")
        self.assertEqual(self.tickets()["o1"], (self.ticket, self.ticket, False))
        self.assertEqual(self.correct(session="old2", wasted=True), "ok")
        self.assertEqual(self.tickets()["o2"], (self.ticket, self.ticket, True))
        self.assertEqual(self.correct(session="old2", current_ticket_id=self.other, wasted=False), "unknown")

    def test_apply_corrections_to_corrected_trees_only(self):
        self.session("s2")
        self.row("v1", "s2", self.ticket, 50, at(9))
        self.correct(to_ticket_id=self.other)
        # Rows that drifted from their slice's correction: only the corrected tree's is put back.
        self.conn.execute("UPDATE usage SET ticket_id = %s WHERE usage_id IN ('u2', 'v1')", (self.third,))
        self.assertEqual(queries.apply_corrections(self.conn, CLIENT, ["sub", "s2"], corrected_only=True), 1)
        rows = self.tickets()
        self.assertEqual((rows["u2"][0], rows["v1"][0]), (self.other, self.third))
        self.assertEqual(queries.apply_corrections(self.conn, CLIENT, ["s2"]), 1)   # unrestricted: reset
        self.assertEqual(self.tickets()["v1"][0], self.ticket)


if __name__ == "__main__":
    unittest.main()
