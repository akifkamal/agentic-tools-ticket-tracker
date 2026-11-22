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
                              "repo_commit", "issue_hash", "context", "answers", "features", "error"})
            indexes = {r[0] for r in conn.execute("SELECT indexname FROM pg_indexes WHERE schemaname = %s",
                                                  (self.schema,))}
            self.assertIn("ticket_scores_ticket_time", indexes)
            # Existing projects get the new flag switched off.
            conn.execute("INSERT INTO projects (provider, repo) VALUES ('github', 'acme/widgets')")
            conn.execute(SCHEMA)
            row = conn.execute("SELECT estimates_enabled FROM projects").fetchone()
            self.assertEqual(row[0], False)


if __name__ == "__main__":
    unittest.main()
