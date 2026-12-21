"""Classifier training tests (stages 3 and 6): model storage, the training thresholds per scope (repo × agent model,
pooled), every training becoming the current version, and the training loop.
The DB tests need a Postgres at TEST_DATABASE_URL; each works in its own schema, dropped afterwards."""
import asyncio
import os
import statistics
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import sklearn
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from app import classifier, queries, trainer
from app.config import Settings
from app.db import make_pool
from app.questions import question_set, scorer_version
from app.views import Engine
from tests import no_job_lock
from tests.test_queries import CLIENT, DbCase

TEST_DB = os.environ.get("TEST_DATABASE_URL")
MODEL = "decider-test"
VERSION = scorer_version(question_set(Settings()), MODEL)
LEVEL_TOKENS = (20_000, 80_000, 300_000, 1_200_000)    # tokens per feature level: the decider can't see it
LEVEL_HOURS = (0.5, 2.0, 6.0, 16.0)                     # review hours per feature level
OPUS, GPT = "claude-opus-4-5", "gpt-5"
ANSWERS = {"agent_tier": {"3": 1.0}, "human_tier": {"2": 1.0}, "implement_hours": {"1-4h": 1.0},
           "review_hours": {"<1h": 1.0}, "agent_tokens": {"200K-1M": 1.0}}


def settings(**kw):
    return Settings(decider_model=MODEL, **{"train_min_tickets": 20, "train_every": 20, **kw})


class TrainerCase(DbCase):
    def setUp(self):
        super().setUp()
        self.n = 0

    def project_named(self, repo):
        return self.conn.execute("INSERT INTO projects (provider, repo) VALUES ('github', %s) RETURNING project_id",
                                 (repo,)).fetchone()["project_id"]

    def done(self, count=1, *, project=None, version=VERSION, review=True, tokens=None, model=OPUS):
        """`count` finished tickets whose tokens (and hand-entered review hours, with `review`) follow the
           `n_named_files` feature, done with agent `model`; each finishes a little later than the one before."""
        project = project or self.project
        for _ in range(count):
            self.n += 1
            level = self.n % 4
            ticket = self.conn.execute(
                "INSERT INTO tickets (project_id, ticket, state) VALUES (%s, %s, 'closed') RETURNING ticket_id",
                (project, f"#{1000 + self.n}")).fetchone()["ticket_id"]
            finished = datetime.now(timezone.utc) - timedelta(days=30) + timedelta(minutes=self.n)
            self.conn.execute(
                "INSERT INTO ticket_scores (ticket_id, scored_at, scorer_version, answers, features) "
                "VALUES (%s, %s, %s, %s, %s)",
                (ticket, finished - timedelta(days=10), version, Jsonb(ANSWERS),
                 Jsonb({"n_named_files": level, "codegraph": "off"})))
            self.conn.execute(
                "INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, recorded_at, "
                "input_tokens, model) VALUES (%s, %s, 's', 'claude', %s, %s, %s, %s, %s)",
                (CLIENT, f"u{self.n}", project, ticket, finished,
                 tokens if tokens is not None else LEVEL_TOKENS[level] + self.n, model))
            if review:
                self.conn.execute("INSERT INTO ticket_effort (ticket_id, review_hours) VALUES (%s, %s)",
                                  (ticket, LEVEL_HOURS[level]))

    def models(self, kind="tokens", project_id=None, agent_model=OPUS):
        return [m for m in queries.models_for(self.conn, project_id,
                                              agent_model=None if project_id is None else agent_model)
                if m["kind"] == kind]

    def train(self, s=None, kind="tokens", project_id=-1, force=False, agent_model=OPUS):
        """Train one scope: the test project × `agent_model` by default; project_id None = pooled."""
        project_id = self.project if project_id == -1 else project_id
        return trainer.train_due(self.conn, s or settings(), kind, project_id,
                                 None if project_id is None else agent_model, force=force)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class TrainingRowsTest(TrainerCase):
    def test_row_shape(self):
        self.done(3)
        rows = queries.training_rows(self.conn, self.project, "tokens", VERSION)
        self.assertEqual(len(rows), 3)
        row = rows[0]
        self.assertEqual(row["answers"], ANSWERS)
        self.assertEqual(row["features"]["n_named_files"], 1)
        self.assertEqual(row["tokens"], LEVEL_TOKENS[1] + 1)
        self.assertEqual(row["review_hours"], LEVEL_HOURS[1])
        self.assertEqual(row["project_id"], self.project)
        self.assertIsNotNone(row["finished_at"])
        self.assertIn("ticket_id", row)

    def wasted_usage(self, tokens):
        """Another usage row of the latest `done` ticket (its own session), marked wasted."""
        ticket = self.conn.execute("SELECT ticket_id, recorded_at FROM usage WHERE usage_id = %s",
                                   (f"u{self.n}",)).fetchone()
        self.conn.execute(
            "INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, recorded_at, "
            "input_tokens, model, wasted) VALUES (%s, %s, 'w', 'claude', %s, %s, %s, %s, %s, true)",
            (CLIENT, f"w{self.n}", self.project, ticket["ticket_id"], ticket["recorded_at"], tokens, OPUS))
        return ticket["ticket_id"]

    def test_labels_are_useful_tokens(self):
        self.done(1, tokens=5_000)
        partly = self.wasted_usage(25_000)                  # 30K tokens, 25K of them wasted
        self.done(1, tokens=12_000)
        fully = self.conn.execute("UPDATE usage SET wasted = true WHERE usage_id = %s RETURNING ticket_id",
                                  (f"u{self.n}",)).fetchone()["ticket_id"]     # every token wasted
        rows = queries.training_rows(self.conn, self.project, "tokens", VERSION)
        self.assertEqual([(r["ticket_id"], r["tokens"]) for r in rows], [(partly, 5_000)])
        # The finished definition and history stay on all tokens.
        finished = {r["ticket_id"]: r["tokens"] for r in queries.finished_tickets(self.conn, self.project)}
        self.assertEqual(finished, {partly: 30_000, fully: 12_000})
        self.assertEqual(queries.model_scopes_with_finished(self.conn, self.project), [(self.project, OPUS)])

    def test_old_scorer_version_rows_are_excluded(self):
        self.done(4, version="old")
        self.done(2)
        self.assertEqual(len(queries.training_rows(self.conn, self.project, "tokens", VERSION)), 2)
        self.assertEqual(len(queries.training_rows(self.conn, self.project, "tokens", None)), 0)
        self.done(18, version="old")
        outcome = self.train()
        self.assertEqual(outcome.status, trainer.BELOW)
        self.assertEqual(self.models(), [])

    def test_review_kind_needs_hand_entered_hours(self):
        self.done(3)
        self.done(2, review=False)
        self.assertEqual(len(queries.training_rows(self.conn, self.project, "tokens", VERSION)), 5)
        review = queries.training_rows(self.conn, self.project, "review", VERSION)
        self.assertEqual(len(review), 3)
        self.assertTrue(all(r["review_hours"] > 0 for r in review))

    def test_pooled_rows_span_projects(self):
        other = self.project_named("acme/gadgets")
        self.done(2)
        self.done(3, project=other)
        self.assertEqual(len(queries.training_rows(self.conn, None, "tokens", VERSION)), 5)
        self.assertEqual(len(queries.training_rows(self.conn, other, "tokens", VERSION)), 3)

    def test_current_scorer_version(self):
        self.assertEqual(trainer.current_scorer_version(self.conn, settings()), VERSION)
        unset = Settings()
        self.assertIsNone(trainer.current_scorer_version(self.conn, unset))   # nothing scored yet
        self.done(1, version="older")
        self.done(1, version="newest")
        self.conn.execute("INSERT INTO ticket_scores (ticket_id, scored_at, scorer_version, error) "
                          "VALUES (%s, now(), 'failed', 'boom')", (self.ticket,))
        self.assertEqual(trainer.current_scorer_version(self.conn, unset), "newest")


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class TrainDueTest(TrainerCase):
    def test_threshold_49_vs_50(self):
        s = Settings(decider_model=MODEL)       # defaults: 50 tickets, every 20
        self.done(49)
        outcome = self.train(s)
        self.assertEqual(outcome.status, trainer.BELOW)
        self.assertIn("49", outcome.message)
        self.assertEqual(self.models(), [])
        self.done(1)
        outcome = self.train(s)
        self.assertEqual(outcome.status, trainer.TRAINED)
        [model] = self.models(project_id=self.project)
        self.assertEqual((model["n_rows"], model["n_train"], model["n_holdout"]), (50, 40, 10))

    def test_retrain_every_20_new_tickets(self):
        self.done(20)
        self.assertEqual(self.train().status, trainer.TRAINED)
        self.assertEqual(self.train().status, trainer.NOT_DUE)
        self.done(19)
        self.assertEqual(self.train().status, trainer.NOT_DUE)
        self.done(1)
        self.assertEqual(self.train().status, trainer.TRAINED)
        self.assertEqual(sorted(m["version"] for m in self.models(project_id=self.project)), [1, 2])

    def test_force_trains_regardless_of_every_but_needs_the_minimum(self):
        self.done(19)
        self.assertEqual(self.train(force=True).status, trainer.BELOW)
        self.assertEqual(self.models(project_id=self.project), [])
        self.done(1)
        self.train()
        self.assertEqual(self.train().status, trainer.NOT_DUE)
        self.assertEqual(self.train(force=True).status, trainer.TRAINED)
        self.assertEqual(len(self.models(project_id=self.project)), 2)

    def test_trained_model_is_active_with_both_errors(self):
        self.done(20)
        outcome = self.train()
        self.assertEqual(outcome.status, trainer.TRAINED)
        self.assertIn("now current", outcome.message)
        [model] = self.models(project_id=self.project)
        self.assertTrue(model["promoted"] and model["active"])
        self.assertEqual(model["agent_model"], OPUS)
        self.assertLess(model["error_candidate"], model["error_current"])   # the feature tells the levels apart
        self.assertEqual(model["current_source"], "history or decider guess")
        self.assertEqual((model["n_rows"], model["n_train"], model["n_holdout"]), (20, 10, 10))
        self.assertEqual((model["scorer_version"], model["sklearn_version"]), (VERSION, sklearn.__version__))
        self.assertIsNone(model["error"])
        self.assertEqual(model["meta"]["feature_names"], ["n_named_files"])
        self.assertEqual(len(model["meta"]["edges"]), 5)
        active = queries.active_model(self.conn, "tokens", self.project, agent_model=OPUS)
        trained = classifier.load(active["blob"], active["sklearn_version"])
        self.assertIsNotNone(trained)
        guess = classifier.predict(trained, ANSWERS, {"n_named_files": 3}).expected
        self.assertGreater(guess, 500_000)          # refitted on all rows: the top level is learnt
        self.assertIsNone(queries.active_model(self.conn, "tokens", None))
        self.assertIsNone(queries.active_model(self.conn, "tokens", self.project))     # no stage 3 per-repo model
        self.assertIsNone(queries.active_model(self.conn, "review", self.project, agent_model=OPUS))

        # The next version is compared with the baseline estimate again (never with v1) and replaces v1.
        self.assertEqual(self.train(force=True).status, trainer.TRAINED)
        models = {m["version"]: m for m in self.models(project_id=self.project)}
        self.assertEqual(models[2]["current_source"], "history or decider guess")
        self.assertEqual((models[1]["active"], models[2]["active"]), (False, True))
        self.assertTrue(models[1]["promoted"])
        self.assertEqual(queries.active_model(self.conn, "tokens", self.project, agent_model=OPUS)["version"], 2)

    def test_a_version_behind_the_baseline_still_becomes_current(self):
        # Stage 6: the held-out comparison is information only; the shadow check decides what is shown.
        self.done(20)
        self.train()
        with mock.patch("app.trainer.classifier.evaluate", return_value=(0.9, 0.5, False)):
            outcome = self.train(force=True)
        self.assertEqual(outcome.status, trainer.TRAINED)
        self.assertIn("0.900 vs 0.500", outcome.message)
        models = {m["version"]: m for m in self.models(project_id=self.project)}
        self.assertEqual((models[2]["promoted"], models[2]["active"]), (True, True))
        self.assertEqual((models[2]["error_candidate"], models[2]["error_current"]), (0.9, 0.5))
        self.assertFalse(models[1]["active"])

    def test_failure_is_stored_and_logged(self):
        self.done(20, tokens=50_000)                  # one label class only
        with self.assertLogs("ticket_tracker.trainer", "WARNING") as logs:
            outcome = self.train()
        self.assertEqual(outcome.status, trainer.ERROR)
        self.assertIn("two label classes", outcome.message)
        self.assertNotIn("50000", " ".join(logs.output))
        [model] = self.models(project_id=self.project)
        self.assertIn("two label classes", model["error"])
        self.assertEqual((model["active"], model["promoted"], model["n_rows"]), (False, False, 20))
        self.assertIsNone(queries.active_model(self.conn, "tokens", self.project, agent_model=OPUS))
        self.assertEqual(self.train().status, trainer.NOT_DUE)     # no retry until 20 more tickets (or force)

    def test_unexpected_failure_is_stored(self):
        self.done(20)
        with mock.patch("app.trainer.classifier.train", side_effect=RuntimeError("solver exploded")):
            with self.assertLogs("ticket_tracker.trainer", "ERROR"):
                outcome = self.train()
        self.assertEqual(outcome.status, trainer.ERROR)
        [model] = self.models(project_id=self.project)
        self.assertIn("RuntimeError: solver exploded", model["error"])

    def test_model_from_another_sklearn_version_is_retrained(self):
        self.done(20)
        self.train()
        self.conn.execute("UPDATE ticket_models SET sklearn_version = '0.0'")
        outcome = self.train()
        self.assertEqual(outcome.status, trainer.TRAINED)
        self.assertEqual(self.models(project_id=self.project)[0]["current_source"], "history or decider guess")

    def test_pooled_model_spans_two_projects(self):
        other = self.project_named("acme/gadgets")
        self.done(10)
        self.done(10, project=other)
        self.assertEqual(self.train().status, trainer.BELOW)
        self.assertEqual(self.train(project_id=other).status, trainer.BELOW)
        outcome = self.train(project_id=None)
        self.assertEqual(outcome.status, trainer.TRAINED)
        [model] = self.models(project_id=None)
        self.assertEqual((model["project_id"], model["agent_model"]), (None, None))
        self.assertEqual(model["n_rows"], 20)
        self.assertEqual(self.models(project_id=self.project), [])
        self.assertTrue(queries.active_model(self.conn, "tokens", None)["active"])
        self.assertIsNone(queries.active_model(self.conn, "tokens", self.project, agent_model=OPUS))

    def test_repo_model_scope_is_compared_with_the_baseline_not_the_pooled_model(self):
        self.done(20)
        self.assertEqual(self.train(project_id=None).status, trainer.TRAINED)
        self.assertEqual(self.train().status, trainer.TRAINED)
        [model] = self.models(project_id=self.project)
        self.assertEqual(model["current_source"], "history or decider guess")
        self.assertEqual(self.train(project_id=None, force=True).status, trainer.TRAINED)
        self.assertEqual(self.models(project_id=None)[0]["current_source"], "history or decider guess")

    def test_review_kind_uses_hand_entered_hours(self):
        self.done(15)
        self.done(10, review=False)
        self.assertEqual(self.train(kind="review").status, trainer.BELOW)
        self.done(5)
        outcome = self.train(kind="review")
        self.assertEqual(outcome.status, trainer.TRAINED)
        [model] = self.models("review", self.project)
        self.assertEqual(model["n_rows"], 20)
        self.assertEqual(model["current_source"], "decider")
        self.assertEqual(self.models("tokens", self.project), [])

    def test_a_scope_counts_only_its_own_models_tickets(self):
        s = Settings(decider_model=MODEL)       # defaults: 50 tickets, every 20
        self.done(40, model=OPUS)
        self.done(20, model=GPT)
        self.assertEqual(self.train(s).status, trainer.BELOW)                    # 40 of 50
        self.assertEqual(self.train(s, agent_model=GPT).status, trainer.BELOW)   # 20 of 50
        self.assertEqual(self.models(project_id=self.project), [])
        self.assertEqual(self.models(project_id=self.project, agent_model=GPT), [])
        outcome = self.train(s, project_id=None)                                 # pooled: 60 overall
        self.assertEqual(outcome.status, trainer.TRAINED)
        self.assertEqual(self.models(project_id=None)[0]["n_rows"], 60)
        self.done(10, model=OPUS)
        self.assertEqual(self.train(s).status, trainer.TRAINED)
        [model] = self.models(project_id=self.project)
        self.assertEqual((model["n_rows"], model["agent_model"]), (50, OPUS))
        self.assertEqual(self.train(s, agent_model=GPT).status, trainer.BELOW)

    def test_train_every_is_counted_per_scope(self):
        self.done(20, model=OPUS)
        self.done(20, model=GPT)
        self.assertEqual(self.train().status, trainer.TRAINED)
        self.assertEqual(self.train(agent_model=GPT).status, trainer.TRAINED)
        self.done(20, model=OPUS)
        self.assertEqual(self.train().status, trainer.TRAINED)
        self.assertEqual(self.train(agent_model=GPT).status, trainer.NOT_DUE)
        self.assertEqual([m["version"] for m in self.models(project_id=self.project)], [2, 1])
        self.assertEqual([m["version"] for m in self.models(project_id=self.project, agent_model=GPT)], [1])

    def test_no_new_per_repo_models(self):
        self.done(20)
        with self.assertRaises(ValueError):
            trainer.train_due(self.conn, settings(), "tokens", self.project, None)
        self.assertEqual(queries.models_for(self.conn, self.project), [])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class BaselineEstimateTest(TrainerCase):
    def test_baseline_estimate_leaves_the_ticket_out_and_ignores_classifiers(self):
        self.done(7)
        rows = queries.finished_tickets(self.conn, self.project)
        self.assertEqual(len(rows), 7)
        row = rows[0]
        others = [r["tokens"] for r in rows if r["ticket_id"] != row["ticket_id"]]
        engine = Engine(self.conn, settings(), self.project)
        est = engine.baseline_estimate(row)
        self.assertAlmostEqual(est.tokens, statistics.median(others))
        self.assertTrue(est.tokens_source.startswith("history"), est.tokens_source)
        self.assertEqual(est.review_source, "decider")

        # A live classifier changes `baseline` but never `baseline_estimate`; one in shadow changes neither.
        self.done(13)
        self.assertEqual(self.train(project_id=None).status, trainer.TRAINED)
        self.assertEqual(self.train(kind="review", project_id=None).status, trainer.TRAINED)
        row = queries.finished_tickets(self.conn, self.project)[0]
        engine = Engine(self.conn, settings(), self.project)
        self.assertTrue(engine.baseline(row).tokens_source.startswith("history"))
        queries.save_model_scope(self.conn, "tokens", None, None, n=10, error_classifier=0.2, error_baseline=0.5,
                                 win_share=0.8, live=True)
        engine = Engine(self.conn, settings(), self.project)
        self.assertTrue(engine.baseline(row).tokens_source.startswith("classifier"))
        est = engine.baseline_estimate(row)
        self.assertTrue(est.tokens_source.startswith("history"), est.tokens_source)
        self.assertEqual(est.review_source, "decider")

    def test_a_partly_wasted_training_row_is_still_left_out_of_history(self):
        self.done(6)
        self.conn.execute("UPDATE usage SET wasted = true WHERE usage_id = 'u1'")
        self.conn.execute(      # u1 keeps 5K useful tokens next to its wasted ones
            "INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, recorded_at, "
            "input_tokens, model) SELECT client_id, 'u1-useful', 'w', agent, project_id, ticket_id, recorded_at, "
            "5000, model FROM usage WHERE usage_id = 'u1'")
        ticket = self.conn.execute("SELECT ticket_id FROM usage WHERE usage_id = 'u1'").fetchone()["ticket_id"]
        [row] = [r for r in queries.training_rows(self.conn, self.project, "tokens", VERSION)
                 if r["ticket_id"] == ticket]
        self.assertEqual(row["tokens"], 5_000)
        finished = queries.finished_tickets(self.conn, self.project)
        others = [r["tokens"] for r in finished if r["ticket_id"] != ticket]
        engine = Engine(self.conn, settings(), self.project)
        self.assertAlmostEqual(engine.baseline_estimate(row).tokens, statistics.median(others))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class TrainPassTest(TrainerCase):
    def pool(self):
        pool = make_pool(make_conninfo(TEST_DB, options=f"-c search_path={self.schema}"))
        pool.open(True, 30)
        self.addCleanup(pool.close)
        return pool

    def test_pass_covers_repo_model_scopes_with_finished_tickets_and_pooled(self):
        other = self.project_named("acme/gadgets")
        self.project_named("acme/empty")
        self.done(20)
        self.done(3, model=GPT)
        self.done(5, project=other)
        outcomes = trainer.train_pass(self.pool(), settings())
        self.assertEqual(set(outcomes), {(kind, *scope) for kind in ("tokens", "review")
                                         for scope in ((self.project, OPUS), (self.project, GPT), (other, OPUS),
                                                       (None, None))})
        self.assertEqual(outcomes[("tokens", self.project, OPUS)].status, trainer.TRAINED)
        self.assertEqual(outcomes[("tokens", self.project, GPT)].status, trainer.BELOW)
        self.assertEqual(outcomes[("tokens", other, OPUS)].status, trainer.BELOW)
        self.assertEqual(outcomes[("tokens", None, None)].status, trainer.TRAINED)
        self.assertEqual(len(queries.models_for(self.conn, self.project, agent_model=OPUS)), 2)  # tokens, review
        self.assertEqual(queries.models_for(self.conn, self.project), [])          # never a per-repo model

    def test_pass_skips_a_scope_being_trained(self):
        self.done(20)
        pool = self.pool()
        with pool.connection() as other, trainer.scope_lock(other, self.project, OPUS) as got:
            self.assertTrue(got)
            outcomes = trainer.train_pass(pool, settings())
        self.assertEqual(outcomes[("tokens", self.project, OPUS)].status, trainer.BUSY)
        self.assertEqual(outcomes[("review", self.project, OPUS)].status, trainer.BUSY)
        self.assertEqual(outcomes[("tokens", None, None)].status, trainer.TRAINED)      # other scopes go on
        self.assertEqual(queries.models_for(self.conn, self.project, agent_model=OPUS), [])
        # Released: the next pass trains it.
        self.assertEqual(trainer.train_pass(pool, settings())[("tokens", self.project, OPUS)].status,
                         trainer.TRAINED)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class TrainScopeTest(TrainerCase):
    def test_retrain_now_covers_every_model_scope_of_the_project(self):
        other = self.project_named("acme/gadgets")
        self.done(20)
        self.done(3, model=GPT)
        self.done(20, project=other)
        outcomes = trainer.train_scope(self.conn, settings(), self.project, force=True)
        self.assertEqual(set(outcomes), {(kind, self.project, m) for kind in ("tokens", "review")
                                         for m in (OPUS, GPT)})
        self.assertEqual(outcomes[("tokens", self.project, OPUS)].status, trainer.TRAINED)
        self.assertEqual(outcomes[("tokens", self.project, GPT)].status, trainer.BELOW)
        self.assertEqual(queries.models_for(self.conn, other, agent_model=OPUS), [])
        lines = [trainer.outcome_line(k, o) for k, o in outcomes.items()]
        self.assertIn(f"project {self.project} · {OPUS} tokens model: version 1 trained on 20", " ".join(lines))
        self.assertTrue(any(line.startswith(f"project {self.project} · {GPT} review model: 3 of 20")
                            for line in lines), lines)

    def test_a_project_without_a_scope_says_so(self):
        outcomes = trainer.train_scope(self.conn, settings(), self.project, force=True)
        self.assertEqual(set(outcomes), {("tokens", self.project, None), ("review", self.project, None)})
        self.assertTrue(all(o.status == trainer.BELOW for o in outcomes.values()))
        line = trainer.outcome_line(("review", self.project, None), outcomes[("review", self.project, None)])
        self.assertTrue(line.startswith(f"project {self.project} review model: 0 of 20 finished tickets with "
                                        "review hours"), line)
        self.assertIn("agent model", line)

    def test_pooled_and_busy_scopes(self):
        self.done(20)
        self.done(20, model=GPT)
        outcomes = trainer.train_scope(self.conn, settings(), None, force=True)
        self.assertEqual(set(outcomes), {("tokens", None, None), ("review", None, None)})
        self.assertTrue(trainer.outcome_line(("tokens", None, None), outcomes[("tokens", None, None)])
                        .startswith("pooled tokens model: version 1"))
        pool = TrainPassTest.pool(self)
        with pool.connection() as other, trainer.scope_lock(other, self.project, GPT) as got:
            self.assertTrue(got)
            outcomes = trainer.train_scope(self.conn, settings(), self.project, force=True)
            self.assertEqual(outcomes[("tokens", self.project, GPT)].status, trainer.BUSY)
            self.assertEqual(outcomes[("tokens", self.project, OPUS)].status, trainer.TRAINED)
            with trainer.scope_lock(other, self.project, OPUS) as both:
                self.assertTrue(both)
                self.assertIsNone(trainer.train_scope(self.conn, settings(), self.project, force=True))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ScopeLockTest(TrainerCase):
    def test_scope_lock_is_per_scope_and_released(self):
        pool = make_pool(make_conninfo(TEST_DB, options=f"-c search_path={self.schema}"))
        pool.open(True, 30)
        self.addCleanup(pool.close)
        with pool.connection() as a, pool.connection() as b:
            with trainer.scope_lock(a, None) as got:
                self.assertTrue(got)
                with trainer.scope_lock(b, None) as again, trainer.scope_lock(b, self.project) as project:
                    self.assertEqual((again, project), (False, True))
            with trainer.scope_lock(b, None) as got:
                self.assertTrue(got)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class AgentModelScopeTest(TrainerCase):
    """Stage 6: a repo has one scope per agent model; each numbers, activates and locks on its own."""
    def save(self, agent_model=None, project_id=-1, kind="tokens", promoted=True):
        return queries.save_model(self.conn, kind=kind, project_id=self.project if project_id == -1 else project_id,
                                  agent_model=agent_model, scorer_version=VERSION, n_rows=50,
                                  sklearn_version=sklearn.__version__, promoted=promoted, blob=b"x")

    def test_scopes_of_one_project_version_and_activate_independently(self):
        self.assertEqual(self.save("claude-opus-4-5")["version"], 1)
        self.assertEqual(self.save("gpt-5")["version"], 1)
        self.assertEqual(self.save("gpt-5")["version"], 2)
        self.assertEqual(self.save(None)["version"], 1)          # the stage 3 (agent_model NULL) scope
        opus = queries.active_model(self.conn, "tokens", self.project, agent_model="claude-opus-4-5")
        gpt = queries.active_model(self.conn, "tokens", self.project, agent_model="gpt-5")
        self.assertEqual((opus["version"], opus["agent_model"]), (1, "claude-opus-4-5"))
        self.assertEqual((gpt["version"], gpt["agent_model"]), (2, "gpt-5"))
        self.assertEqual(queries.active_model(self.conn, "tokens", self.project)["agent_model"], None)
        self.assertIsNone(queries.active_model(self.conn, "tokens", self.project, agent_model="other"))
        self.assertEqual(queries.last_model(self.conn, "tokens", self.project, VERSION,
                                            agent_model="gpt-5")["version"], 2)
        self.assertEqual(queries.last_model(self.conn, "tokens", self.project, VERSION)["version"], 1)
        self.assertEqual([(m["agent_model"], m["version"]) for m in
                          queries.models_for(self.conn, self.project, agent_model="gpt-5")], [("gpt-5", 2), ("gpt-5", 1)])
        self.assertEqual([m["agent_model"] for m in queries.models_for(self.conn, self.project)], [None])

    def test_saving_deactivates_only_its_own_scope(self):
        self.save("claude-opus-4-5")
        self.save(None, project_id=None)                         # pooled
        self.save("gpt-5")
        self.save("gpt-5")
        active = self.conn.execute("SELECT project_id, agent_model, version FROM ticket_models WHERE active "
                                   "ORDER BY model_id").fetchall()
        self.assertEqual([(r["project_id"], r["agent_model"], r["version"]) for r in active],
                         [(self.project, "claude-opus-4-5", 1), (None, None, 1), (self.project, "gpt-5", 2)])
        self.save("gpt-5", promoted=False)                       # not promoted: the active one stays
        self.assertEqual(queries.active_model(self.conn, "tokens", self.project, agent_model="gpt-5")["version"], 2)

    def test_scope_lock_is_per_agent_model(self):
        pool = make_pool(make_conninfo(TEST_DB, options=f"-c search_path={self.schema}"))
        pool.open(True, 30)
        self.addCleanup(pool.close)
        with pool.connection() as a, pool.connection() as b:
            with trainer.scope_lock(a, self.project, "gpt-5") as got:
                self.assertTrue(got)
                with trainer.scope_lock(b, self.project, "gpt-5") as same,                         trainer.scope_lock(b, self.project, "claude-opus-4-5") as other,                         trainer.scope_lock(b, self.project) as legacy, trainer.scope_lock(b, None) as pooled:
                    self.assertEqual((same, other, legacy, pooled), (False, True, True, True))
            with trainer.scope_lock(b, self.project, "gpt-5") as got:
                self.assertTrue(got)


class LoopTest(unittest.TestCase):
    def test_loop_waits_before_the_first_pass_and_survives_a_failing_one(self):
        calls, sleeps = [], []

        def failing(pool, s, stop=None):
            calls.append(len(sleeps))
            raise RuntimeError("boom")

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 3:
                raise asyncio.CancelledError

        async def go():
            with mock.patch("app.trainer.train_pass", failing), \
                    mock.patch("app.trainer.asyncio.sleep", fake_sleep), no_job_lock():
                await trainer.run_trainer(None, Settings(train_check_seconds=77))

        with self.assertLogs("ticket_tracker.trainer", "ERROR"):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(go())
        # Start-up waits first (a short delay, at most the interval), then pass, sleep, pass, sleep.
        self.assertEqual(sleeps, [min(trainer.START_DELAY_SECONDS, 77), 77, 77])
        self.assertEqual(calls, [1, 2])

    def test_cancel_waits_for_the_pass_in_flight(self):
        """Shutdown cancels the loop, then closes the pool: the pass running in its thread is told to stop and
           awaited first, so it never uses a closed pool."""
        import threading
        started, release, seen = threading.Event(), threading.Event(), {}

        def slow(pool, s, stop=None):
            started.set()
            release.wait(5)
            seen["stop"] = stop.is_set()
            seen["finished"] = True
            return {}

        async def go():
            with mock.patch("app.trainer.train_pass", slow), \
                    mock.patch.object(trainer, "START_DELAY_SECONDS", 0), no_job_lock():
                task = asyncio.create_task(trainer.run_trainer(None, Settings(train_check_seconds=77)))
                await asyncio.to_thread(started.wait, 5)
                task.cancel()
                await asyncio.sleep(0.05)
                self.assertFalse(task.done())            # still waiting for the pass
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(seen, {"stop": True, "finished": True})

        asyncio.run(go())


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class LifespanTest(unittest.TestCase):
    def test_trainer_runs_only_with_an_interval(self):
        from fastapi.testclient import TestClient

        from app.main import create_app
        from app.providers import Registry
        from tests import drop_app_log_handler

        for interval, expected in ((3600, True), (0, False)):
            state = {"started": False, "cancelled": False}

            async def fake(pool, s):
                state["started"] = True
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    state["cancelled"] = True
                    raise

            # The env key skips the startup api_keys lookup (init_schema is mocked, so there is no table).
            s = Settings(database_url=TEST_DB, api_keys={"k1": "alice"}, validate_interval=0,
                         train_check_seconds=interval)
            self.addCleanup(drop_app_log_handler)
            with mock.patch("app.main.run_trainer", fake), mock.patch("app.main.init_schema"):
                with TestClient(create_app(s, Registry([]))):
                    pass
            self.assertEqual((state["started"], state["cancelled"]), (expected, expected))


if __name__ == "__main__":
    unittest.main()
