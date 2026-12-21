"""Schema tests. Need a Postgres at TEST_DATABASE_URL; each test works in its own schema, dropped afterwards."""
import os
import threading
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

    def test_stage_3_models_table(self):
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(SCHEMA)
            conn.execute(SCHEMA)
            self.assertEqual(self.columns(conn, "ticket_models"),
                             {"model_id", "kind", "project_id", "version", "scorer_version", "trained_at", "n_rows",
                              "n_train", "n_holdout", "error_candidate", "error_current", "current_source",
                              "promoted", "active", "sklearn_version", "blob", "meta", "error", "agent_model"})
            conn.execute("INSERT INTO projects (provider, repo) VALUES ('github', 'acme/widgets')")
            insert = ("INSERT INTO ticket_models (kind, project_id, version, scorer_version, n_rows, sklearn_version) "
                      "VALUES (%s, %s, %s, 'v', 50, '1.5')")
            project = conn.execute("SELECT project_id FROM projects").fetchone()[0]
            conn.execute(insert, ("tokens", None, 1))
            conn.execute(insert, ("tokens", project, 1))
            conn.execute(insert, ("review", None, 1))
            conn.execute(SCHEMA)
            row = conn.execute("SELECT promoted, active, trained_at FROM ticket_models LIMIT 1").fetchone()
            self.assertEqual(row[:2], (False, False))
            self.assertIsNotNone(row[2])
            with self.assertRaises(psycopg.errors.UniqueViolation):    # pooled: NULL project counts as one scope
                conn.execute(insert, ("tokens", None, 1))
            with self.assertRaises(psycopg.errors.CheckViolation):
                conn.execute(insert, ("hours", None, 2))

    def test_stage_6_scopes_predictions_and_model_scopes(self):
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(SCHEMA)
            # A stage 3 database: its unique indexes don't know agent models; they are replaced.
            conn.execute("DROP INDEX ticket_models_scope_version, ticket_models_scope_active")
            conn.execute("CREATE UNIQUE INDEX ticket_models_version ON ticket_models "
                         "(kind, coalesce(project_id, 0), version)")
            conn.execute("CREATE UNIQUE INDEX ticket_models_active ON ticket_models "
                         "(kind, coalesce(project_id, 0)) WHERE active")
            conn.execute(SCHEMA)
            conn.execute(SCHEMA)
            indexes = {r[0] for r in conn.execute("SELECT indexname FROM pg_indexes WHERE schemaname = %s",
                                                  (self.schema,))}
            self.assertLessEqual({"ticket_models_scope_version", "ticket_models_scope_active",
                                  "ticket_predictions_ticket"}, indexes)
            self.assertFalse({"ticket_models_version", "ticket_models_active"} & indexes)
            self.assertIn("agent_model", self.columns(conn, "ticket_models"))
            self.assertEqual(self.columns(conn, "ticket_predictions"),
                             {"prediction_id", "ticket_id", "score_id", "kind", "source", "model_id", "value",
                              "recorded_at"})
            # A database from before bigint ids: the id and its sequence are widened.
            conn.execute("ALTER TABLE ticket_predictions ALTER COLUMN prediction_id TYPE integer")
            conn.execute("ALTER SEQUENCE ticket_predictions_prediction_id_seq AS integer")
            conn.execute(SCHEMA)
            conn.execute(SCHEMA)
            self.assertEqual(conn.execute(
                "SELECT data_type FROM information_schema.columns WHERE table_schema = %s "
                "AND table_name = 'ticket_predictions' AND column_name = 'prediction_id'", (self.schema,)
            ).fetchone()[0], "bigint")
            self.assertEqual(conn.execute(
                "SELECT data_type::text, max_value FROM pg_sequences WHERE schemaname = %s "
                "AND sequencename = 'ticket_predictions_prediction_id_seq'", (self.schema,)).fetchone(),
                ("bigint", 2 ** 63 - 1))
            self.assertEqual(self.columns(conn, "model_scopes"),
                             {"kind", "project_id", "agent_model", "n", "error_classifier", "error_baseline",
                              "win_share", "live", "live_since", "checked_at"})
            conn.execute("INSERT INTO projects (provider, repo) VALUES ('github', 'acme/widgets')")
            project = conn.execute("SELECT project_id FROM projects").fetchone()[0]
            insert = ("INSERT INTO ticket_models (kind, project_id, agent_model, version, scorer_version, n_rows, "
                      "sklearn_version, promoted, active) VALUES (%s, %s, %s, %s, 'v', 50, '1.5', %s, %s) "
                      "RETURNING model_id")
            retired = conn.execute(insert, ("tokens", project, None, 1, True, True)).fetchone()[0]
            pooled = conn.execute(insert, ("tokens", None, None, 1, True, True)).fetchone()[0]
            opus = conn.execute(insert, ("tokens", project, "claude-opus-4-5", 1, True, True)).fetchone()[0]
            conn.execute(insert, ("tokens", project, "gpt-5", 1, True, True))    # its own scope: version 1 again
            with self.assertRaises(psycopg.errors.UniqueViolation):
                conn.execute(insert, ("tokens", project, "gpt-5", 1, False, False))
            with self.assertRaises(psycopg.errors.UniqueViolation):
                conn.execute(insert, ("tokens", project, "gpt-5", 2, True, True))
            # Applying the schema again retires the stage 3 per-repo model (still listed), nothing else.
            conn.execute(SCHEMA)
            active = dict(conn.execute("SELECT model_id, active FROM ticket_models").fetchall())
            self.assertEqual(len(active), 4)
            self.assertFalse(active[retired])
            self.assertTrue(active[pooled] and active[opus])

            conn.execute("INSERT INTO tickets (project_id, ticket) SELECT project_id, '#1' FROM projects")
            ticket = conn.execute("SELECT ticket_id FROM tickets").fetchone()[0]
            score = conn.execute("INSERT INTO ticket_scores (ticket_id, scorer_version) VALUES (%s, 'v') "
                                 "RETURNING score_id", (ticket,)).fetchone()[0]
            predict = ("INSERT INTO ticket_predictions (ticket_id, score_id, kind, source, model_id, value) "
                       "VALUES (%s, %s, %s, %s, %s, %s)")
            conn.execute(predict, (ticket, score, "tokens", "decider", None, 1000))
            conn.execute(predict, (ticket, score, "tokens", "history", None, 2000))
            conn.execute(predict, (ticket, score, "tokens", "classifier", opus, 3000))
            conn.execute(predict, (ticket, score, "tokens", "classifier", pooled, 4000))
            conn.execute(predict, (ticket, score, "review", "decider", None, 1.5))
            conn.execute(SCHEMA)
            self.assertIsNotNone(conn.execute("SELECT recorded_at FROM ticket_predictions LIMIT 1").fetchone()[0])
            with self.assertRaises(psycopg.errors.UniqueViolation):     # once per score, kind, source and model
                conn.execute(predict, (ticket, score, "tokens", "decider", None, 1))
            with self.assertRaises(psycopg.errors.UniqueViolation):
                conn.execute(predict, (ticket, score, "tokens", "classifier", opus, 1))
            with self.assertRaises(psycopg.errors.CheckViolation):
                conn.execute(predict, (ticket, score, "tokens", "guess", None, 1))
            with self.assertRaises(psycopg.errors.NotNullViolation):
                conn.execute(predict, (ticket, score, "review", "history", None, None))

            scope = "INSERT INTO model_scopes (kind, project_id, agent_model, n, live) VALUES (%s, %s, %s, 3, false)"
            conn.execute(scope, ("tokens", None, None))
            conn.execute(scope, ("tokens", project, "gpt-5"))
            conn.execute(scope, ("review", project, "gpt-5"))
            conn.execute(SCHEMA)
            self.assertIsNotNone(conn.execute("SELECT checked_at FROM model_scopes LIMIT 1").fetchone()[0])
            with self.assertRaises(psycopg.errors.UniqueViolation):     # pooled: NULLs count as one scope
                conn.execute(scope, ("tokens", None, None))
            with self.assertRaises(psycopg.errors.UniqueViolation):
                conn.execute(scope, ("tokens", project, "gpt-5"))

    def test_stage_5_budget_tables(self):
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(SCHEMA)
            conn.execute(SCHEMA)
            self.assertEqual(self.columns(conn, "budget_events"),
                             {"event_id", "ticket_id", "client_id", "client_event_id", "session_id", "source",
                              "budget_usd", "budget_tokens", "set_at", "set_by"})
            self.assertEqual(self.columns(conn, "ticket_admin_budgets"),
                             {"ticket_id", "budget_usd", "budget_tokens", "set_at", "set_by"})
            conn.execute("INSERT INTO projects (provider, repo) VALUES ('github', 'acme/widgets')")
            conn.execute("INSERT INTO tickets (project_id, ticket) SELECT project_id, '#1' FROM projects")
            conn.execute("INSERT INTO clients (client_id) VALUES ('00000000-0000-0000-0000-000000000001')")
            event = ("INSERT INTO budget_events (ticket_id, client_id, client_event_id, source, budget_usd, set_by) "
                     "SELECT ticket_id, %s, %s, %s, 5, 'x' FROM tickets")
            client = "00000000-0000-0000-0000-000000000001"
            conn.execute(event, (client, "e1", "user"))
            conn.execute(event, (None, None, "admin"))
            conn.execute(event, (None, None, "admin cleared"))       # admin events never collide
            conn.execute("INSERT INTO ticket_admin_budgets (ticket_id, budget_tokens, set_by) "
                         "SELECT ticket_id, 1000, 'u' FROM tickets")
            conn.execute(SCHEMA)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM budget_events").fetchone()[0], 3)
            self.assertIsNotNone(conn.execute("SELECT set_at FROM budget_events LIMIT 1").fetchone()[0])
            self.assertIsNotNone(conn.execute("SELECT set_at FROM ticket_admin_budgets").fetchone()[0])
            with self.assertRaises(psycopg.errors.UniqueViolation):
                conn.execute(event, (client, "e1", "user"))
            with self.assertRaises(psycopg.errors.CheckViolation):
                conn.execute(event, (client, "e2", "guess"))

    def test_retrain_outcomes_can_be_queued(self):
        with psycopg.connect(self.url, autocommit=True) as conn:
            # A table from before queueing (`at` NOT NULL with a default) is migrated.
            conn.execute("CREATE TABLE retrain_outcomes (scope integer PRIMARY KEY, message text, error text, "
                         "at timestamptz NOT NULL DEFAULT now())")
            conn.execute("INSERT INTO retrain_outcomes (scope, message) VALUES (0, 'old')")
            conn.execute(SCHEMA)
            conn.execute(SCHEMA)
            self.assertEqual(self.columns(conn, "retrain_outcomes"), {"scope", "message", "error", "at", "queued_at"})
            self.assertEqual(conn.execute("SELECT message, queued_at FROM retrain_outcomes").fetchone(),
                             ("old", None))
            conn.execute("INSERT INTO retrain_outcomes (scope, queued_at) VALUES (1, now())")
            self.assertIsNone(conn.execute("SELECT at FROM retrain_outcomes WHERE scope = 1").fetchone()[0])

    def test_api_keys_table(self):
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(SCHEMA)
            conn.execute(SCHEMA)
            self.assertEqual(self.columns(conn, "api_keys"),
                             {"key_id", "key_hash", "name", "created_at", "created_by", "revoked_at"})
            insert = "INSERT INTO api_keys (key_id, key_hash, name) VALUES (%s, %s, %s)"
            conn.execute(insert, ("a", "ha", "laptop"))
            conn.execute(SCHEMA)
            self.assertIsNotNone(conn.execute("SELECT created_at FROM api_keys").fetchone()[0])
            with self.assertRaises(psycopg.errors.UniqueViolation):    # active names are unique, ignoring case
                conn.execute(insert, ("b", "hb", "LAPTOP"))
            with self.assertRaises(psycopg.errors.UniqueViolation):
                conn.execute(insert, ("c", "ha", "other"))
            conn.execute("UPDATE api_keys SET revoked_at = now()")
            conn.execute(insert, ("b", "hb", "Laptop"))                # free again once revoked

    def test_session_corrections(self):
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(SCHEMA)
            # A database from before corrections: usage rows with and without a ticket.
            conn.execute("ALTER TABLE usage DROP COLUMN reported_ticket_id, DROP COLUMN wasted")
            conn.execute("INSERT INTO projects (provider, repo) VALUES ('github', 'acme/widgets')")
            conn.execute("INSERT INTO tickets (project_id, ticket) SELECT project_id, '#1' FROM projects")
            conn.execute("INSERT INTO clients (client_id) VALUES ('00000000-0000-0000-0000-000000000001')")
            use = ("INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, recorded_at) "
                   "SELECT '00000000-0000-0000-0000-000000000001', %s, 's', 'claude', project_id, %s, now() "
                   "FROM projects")
            ticket = conn.execute("SELECT ticket_id FROM tickets").fetchone()[0]
            conn.execute(use, ("u1", ticket))
            conn.execute(use, ("u2", None))
            conn.execute(SCHEMA)
            conn.execute(SCHEMA)
            self.assertLessEqual({"reported_ticket_id", "wasted"}, self.columns(conn, "usage"))
            self.assertEqual(dict(conn.execute("SELECT usage_id, reported_ticket_id FROM usage").fetchall()),
                             {"u1": ticket, "u2": None})
            self.assertEqual(conn.execute("SELECT bool_or(wasted) FROM usage").fetchone()[0], False)
            # The back-fill leaves reported tickets alone once set (a corrected row keeps what the client sent).
            other = conn.execute("INSERT INTO tickets (project_id, ticket) SELECT project_id, '#2' FROM projects "
                                 "RETURNING ticket_id").fetchone()[0]
            conn.execute("UPDATE usage SET ticket_id = %s WHERE usage_id = 'u1'", (other,))
            conn.execute(SCHEMA)
            self.assertEqual(conn.execute("SELECT reported_ticket_id FROM usage WHERE usage_id = 'u1'").fetchone()[0],
                             ticket)
            self.assertEqual(self.columns(conn, "slice_corrections"),
                             {"client_id", "session_id", "from_ticket_id", "to_ticket_id", "wasted", "set_by",
                              "set_at"})
            self.assertEqual(self.columns(conn, "slice_correction_events"),
                             {"event_id", "client_id", "session_id", "from_ticket_id", "old_ticket_id",
                              "new_ticket_id", "wasted", "set_by", "set_at"})
            indexes = {r[0] for r in conn.execute("SELECT indexname FROM pg_indexes WHERE schemaname = %s",
                                                  (self.schema,))}
            self.assertLessEqual({"usage_session", "usage_reported_ticket", "sessions_parent"}, indexes)
            correction = ("INSERT INTO slice_corrections (client_id, session_id, from_ticket_id, to_ticket_id) "
                          "VALUES ('00000000-0000-0000-0000-000000000001', 's', %s, %s)")
            conn.execute(correction, (ticket, other))
            with self.assertRaises(psycopg.errors.UniqueViolation):    # one correction per slice
                conn.execute(correction, (ticket, None))

    def init_schema_pool(self):
        from app.db import make_pool
        pool = make_pool(self.url)
        pool.open(True, 30)
        self.addCleanup(pool.close)
        return pool

    def test_init_schema_twice(self):
        from app.db import init_schema
        pool = self.init_schema_pool()
        init_schema(pool)
        init_schema(pool)
        with pool.connection() as conn:
            self.assertIn("queued_at", {r["column_name"] for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = %s "
                "AND table_name = 'retrain_outcomes'", (self.schema,))})

    def test_concurrent_init_schema(self):
        # The API and the workers start together: both apply the schema to an empty database.
        from app.db import init_schema
        pools = [self.init_schema_pool() for _ in range(4)]
        errors = []

        def run(pool):
            try:
                init_schema(pool)
            except Exception as e:      # noqa: BLE001 - collected and asserted below
                errors.append(e)

        threads = [threading.Thread(target=run, args=(p,)) for p in pools]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
