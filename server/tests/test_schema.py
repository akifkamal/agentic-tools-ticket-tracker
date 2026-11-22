"""Schema tests. Need a Postgres at TEST_DATABASE_URL; each test works in its own schema, dropped afterwards."""
import os
import unittest
import uuid

import psycopg
from psycopg.conninfo import make_conninfo

from app.db import SCHEMA

TEST_DB = os.environ.get("TEST_DATABASE_URL")


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class SchemaTest(unittest.TestCase):
    def setUp(self):
        self.schema = f"tt_test_{uuid.uuid4().hex[:10]}"
        with psycopg.connect(TEST_DB, autocommit=True) as conn:
            conn.execute(f"CREATE SCHEMA {self.schema}")
        self.url = make_conninfo(TEST_DB, options=f"-c search_path={self.schema}")

    def tearDown(self):
        with psycopg.connect(TEST_DB, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA {self.schema} CASCADE")

    def columns(self, conn, table):
        rows = conn.execute("SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema = %s AND table_name = %s", (self.schema, table))
        return {r[0] for r in rows}

    def test_pool_sessions_use_utc_and_keep_url_options(self):
        from app.db import make_pool
        pool = make_pool(self.url)
        pool.open(True, 30)
        try:
            with pool.connection() as conn:
                self.assertEqual(conn.execute("SHOW timezone").fetchone()["TimeZone"], "UTC")
                self.assertEqual(conn.execute("SHOW search_path").fetchone()["search_path"], self.schema)
        finally:
            pool.close()

    def test_applying_twice_is_a_no_op(self):
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(SCHEMA)
            conn.execute(SCHEMA)
            self.assertLessEqual({"estimates_enabled", "token_enc", "token_hint", "token_set_at", "scan_status",
                                  "token_missing"},
                                 self.columns(conn, "projects"))
            self.assertIn("issue_hash", self.columns(conn, "tickets"))
            self.assertEqual(self.columns(conn, "ticket_scores"),
                             {"score_id", "ticket_id", "scored_at", "scorer_version", "decider_model", "retriever",
                              "repo_commit", "issue_hash", "context", "answers", "features", "error", "late"})
            indexes = {r[0] for r in conn.execute("SELECT indexname FROM pg_indexes WHERE schemaname = %s",
                                                  (self.schema,))}
            self.assertIn("ticket_scores_ticket_time", indexes)
            # Existing projects get the new flag switched off.
            conn.execute("INSERT INTO projects (provider, repo) VALUES ('github', 'acme/widgets')")
            conn.execute(SCHEMA)
            row = conn.execute("SELECT estimates_enabled FROM projects").fetchone()
            self.assertEqual(row[0], False)
            # Scores are not late unless the scorer says so.
            conn.execute("INSERT INTO tickets (project_id, ticket) SELECT project_id, '#1' FROM projects")
            conn.execute("INSERT INTO ticket_scores (ticket_id, scorer_version) SELECT ticket_id, 'v1' FROM tickets")
            conn.execute(SCHEMA)
            self.assertEqual(conn.execute("SELECT late FROM ticket_scores").fetchone()[0], False)

    def test_stage_2_objects_exist_after_applying_twice(self):
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(SCHEMA)
            conn.execute(SCHEMA)
            self.assertEqual(self.columns(conn, "app_settings"), {"key", "value", "updated_at"})
            self.assertLessEqual({"budget_model", "usd_per_mtok", "hourly_rate"}, self.columns(conn, "projects"))
            self.assertEqual(self.columns(conn, "ticket_effort"),
                             {"ticket_id", "review_hours", "by_hand_hours", "entered_at"})
            self.assertEqual(self.columns(conn, "ticket_prs"),
                             {"ticket_id", "pr_number", "merged_at", "opened_at", "first_approved_at",
                              "review_rounds", "review_comments", "additions", "deletions", "fetched_at"})
            self.assertIn("prs_fetched_at", self.columns(conn, "tickets"))
            # Project budgeting columns are NULL (inherit) for existing projects.
            conn.execute("INSERT INTO projects (provider, repo) VALUES ('github', 'acme/widgets')")
            conn.execute("INSERT INTO tickets (project_id, ticket) SELECT project_id, '#1' FROM projects")
            conn.execute("INSERT INTO ticket_effort (ticket_id, review_hours) SELECT ticket_id, 1.5 FROM tickets")
            conn.execute("INSERT INTO ticket_prs (ticket_id, pr_number) SELECT ticket_id, 7 FROM tickets")
            conn.execute("INSERT INTO app_settings (key, value) VALUES ('usd_per_mtok', '3.5')")
            conn.execute(SCHEMA)
            self.assertEqual(conn.execute("SELECT budget_model, usd_per_mtok, hourly_rate FROM projects").fetchone(),
                             (None, None, None))
            self.assertIsNotNone(conn.execute("SELECT entered_at FROM ticket_effort").fetchone()[0])
            self.assertIsNotNone(conn.execute("SELECT updated_at FROM app_settings").fetchone()[0])
            with self.assertRaises(psycopg.errors.UniqueViolation):
                conn.execute("INSERT INTO ticket_prs (ticket_id, pr_number) SELECT ticket_id, 7 FROM tickets")


if __name__ == "__main__":
    unittest.main()
