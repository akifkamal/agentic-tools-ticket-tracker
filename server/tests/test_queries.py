"""Query tests. Need a Postgres at TEST_DATABASE_URL; each test works in its own schema, dropped afterwards."""
import os
import unittest
import uuid
from datetime import datetime, timezone

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from app import queries
from app.db import SCHEMA

TEST_DB = os.environ.get("TEST_DATABASE_URL")
CLIENT = str(uuid.uuid4())


def at(day, hour=10):
    return datetime(2026, 11, day, hour, tzinfo=timezone.utc)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class BaselineScoreTest(unittest.TestCase):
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

    def score(self, when, ticket=None, error=None):
        return self.conn.execute(
            "INSERT INTO ticket_scores (ticket_id, scored_at, scorer_version, error) VALUES (%s, %s, 'v1', %s) "
            "RETURNING score_id", (ticket or self.ticket, when, error)).fetchone()["score_id"]

    def use(self, uid, when, session="s1", ticket=None):
        self.conn.execute(
            "INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, recorded_at) "
            "VALUES (%s, %s, %s, 'claude', %s, %s, %s)", (CLIENT, uid, session, self.project, ticket or self.ticket,
                                                          when))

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

    def test_earliest_usage_across_sessions_counts(self):
        early = self.score(at(1))
        self.use("u2", at(2), session="s1")
        self.score(at(3))
        self.use("u1", at(5), session="s2")
        self.assertEqual(self.baseline(), early)


if __name__ == "__main__":
    unittest.main()
