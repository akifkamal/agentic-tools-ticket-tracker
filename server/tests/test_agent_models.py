"""Agent model tests (stage 6): normalizing model ids, a ticket's dominant model, a repo's main model and the
training rows of a repo × model scope. The DB tests need a Postgres at TEST_DATABASE_URL; each works in its own
schema, dropped afterwards."""
import unittest
from datetime import datetime, timedelta, timezone

from app import queries
from app.agent_models import normalize_model
from tests.test_queries import CLIENT
from tests.test_trainer import TEST_DB, VERSION, TrainerCase

NORMALIZED = [
    ("claude-opus-4-5-20251101", "claude-opus-4-5"),
    ("anthropic/claude-sonnet-4-5", "claude-sonnet-4-5"),
    ("GPT-5", "gpt-5"),
    (None, None),
    ("", None),
    ("   ", None),
    ("Anthropic/Claude-Haiku-4-5-20251001", "claude-haiku-4-5"),
    ("  claude-3-5-sonnet-20241022 ", "claude-3-5-sonnet"),
    ("openrouter/anthropic/claude-opus-4-5", "claude-opus-4-5"),
    ("openai/gpt-5-2025-08-07", "gpt-5-2025-08-07"),     # not an 8-digit date suffix
    ("gpt-4o-20240513x", "gpt-4o-20240513x"),
    ("model-2024101", "model-2024101"),                   # 7 digits
    ("anthropic/", None),
    ("-20251101", None),
]


class NormalizeModelTest(unittest.TestCase):
    def test_table(self):
        for raw, expected in NORMALIZED:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_model(raw), expected)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class AgentModelQueriesTest(TrainerCase):
    def use(self, ticket, model, tokens, *, days_ago=1, subagent=False, project=None):
        self.n += 1
        self.conn.execute(
            "INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, model, recorded_at, "
            "input_tokens, output_tokens, is_subagent) VALUES (%s, %s, 's', 'claude', %s, %s, %s, %s, %s, %s, %s)",
            (CLIENT, f"m{self.n}", project or self.project, ticket, model,
             datetime.now(timezone.utc) - timedelta(days=days_ago), tokens // 2, tokens - tokens // 2, subagent))

    def modelled(self, count, model, **kw):
        """`count` finished tickets (`TrainerCase.done`) whose usage is all by `model`."""
        first = self.n + 1
        self.done(count, **kw)
        self.conn.execute("UPDATE usage SET model = %s WHERE usage_id = ANY(%s)",
                          (model, [f"u{i}" for i in range(first, self.n + 1)]))

    def test_sql_matches_python(self):
        raws = [raw for raw, _ in NORMALIZED]
        rows = self.conn.execute(
            f"SELECT {queries.AGENT_MODEL} AS model FROM unnest(%s::text[]) WITH ORDINALITY AS u(model, i) "
            "ORDER BY i", (raws,)).fetchall()
        self.assertEqual([r["model"] for r in rows], [normalize_model(raw) for raw in raws])

    def test_dominant_model_by_tokens(self):
        self.use(self.ticket, "claude-opus-4-5-20251101", 600)
        self.use(self.ticket, "anthropic/claude-opus-4-5", 500)       # same normalized model: 1100 in all
        self.use(self.ticket, "claude-sonnet-4-5", 1000)
        self.use(self.ticket, None, 50_000)                            # no model: ignored
        self.use(self.ticket, "  ", 50_000)                            # blank: ignored
        self.assertEqual(queries.ticket_agent_models(self.conn, [self.ticket]), {self.ticket: "claude-opus-4-5"})

    def test_subagents_count(self):
        self.use(self.ticket, "claude-opus-4-5", 1000)
        self.use(self.ticket, "claude-haiku-4-5", 800)
        self.use(self.ticket, "claude-haiku-4-5", 800, subagent=True)
        self.assertEqual(queries.ticket_agent_models(self.conn, [self.ticket]), {self.ticket: "claude-haiku-4-5"})

    def test_ties_by_name(self):
        self.use(self.ticket, "gpt-5", 1000)
        self.use(self.ticket, "claude-opus-4-5", 1000)
        self.assertEqual(queries.ticket_agent_models(self.conn, [self.ticket]), {self.ticket: "claude-opus-4-5"})

    def test_tickets_without_modelled_usage_are_left_out(self):
        self.use(self.ticket, "gpt-5", 10)
        self.use(self.other, None, 10)
        self.assertEqual(queries.ticket_agent_models(self.conn, [self.ticket, self.other]), {self.ticket: "gpt-5"})
        self.assertEqual(queries.ticket_agent_models(self.conn, []), {})

    def test_main_model_last_90_days(self):
        self.assertIsNone(queries.main_model(self.conn, self.project))
        self.use(self.ticket, "claude-opus-4-5", 5000, days_ago=100)   # too old
        self.use(self.ticket, "gpt-5", 1000, days_ago=80)
        self.use(self.other, "claude-sonnet-4-5", 600, days_ago=1)
        self.use(self.other, None, 99_000)
        self.assertEqual(queries.main_model(self.conn, self.project), "gpt-5")
        self.assertEqual(queries.main_model(self.conn, self.project, days=200), "claude-opus-4-5")
        other = self.project_named("acme/gadgets")
        self.assertIsNone(queries.main_model(self.conn, other))

    def test_training_rows_by_agent_model(self):
        self.modelled(3, "claude-opus-4-5-20251101")
        self.modelled(2, "gpt-5")
        self.done(1, model=None)                                        # no modelled usage
        rows = queries.training_rows(self.conn, self.project, "tokens", VERSION)
        self.assertEqual([r["agent_model"] for r in rows], ["claude-opus-4-5"] * 3 + ["gpt-5"] * 2 + [None])
        opus = queries.training_rows(self.conn, self.project, "tokens", VERSION, agent_model="claude-opus-4-5")
        self.assertEqual(len(opus), 3)
        self.assertEqual(opus, rows[:3])                                # same rows, same order
        self.assertEqual(len(queries.training_rows(self.conn, self.project, "review", VERSION, agent_model="gpt-5")),
                         2)
        self.assertEqual(len(queries.training_rows(self.conn, None, "tokens", VERSION)), 6)   # pooled: no filter

    def test_model_scopes_with_finished(self):
        self.assertEqual(queries.model_scopes_with_finished(self.conn), [])
        other = self.project_named("acme/gadgets")
        self.modelled(2, "gpt-5", project=other)
        self.modelled(1, "claude-opus-4-5", version="old")             # any baseline version counts
        self.modelled(1, "gpt-5")
        self.done(1, model=None)                                        # no agent model: no scope
        self.assertEqual(queries.model_scopes_with_finished(self.conn),
                         [(self.project, "claude-opus-4-5"), (self.project, "gpt-5"), (other, "gpt-5")])
        self.assertEqual(queries.model_scopes_with_finished(self.conn, other), [(other, "gpt-5")])
        self.assertEqual(queries.model_scopes_with_finished(self.conn, self.project_named("acme/empty")), [])


if __name__ == "__main__":
    unittest.main()
