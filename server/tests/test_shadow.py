"""Shadow check tests (docs/prd/issue-estimates.md, "Stage 6"): the pure `shadow.check`, then (DB) recording
predictions, the rows a scope's check is judged on and the stored `model_scopes` state.
The DB tests need a Postgres at TEST_DATABASE_URL; each works in its own schema, dropped afterwards."""
import math
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import sklearn
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from app import jobs, queries, shadow, trainer, views
from app.db import make_pool
from app.providers import Registry
from tests.test_queries import CLIENT
from tests.test_trainer import ANSWERS, GPT, OPUS, TEST_DB, VERSION, TrainerCase, settings


def rows(closer: int, farther: int, actual: float = 100.0) -> list[tuple[float, float, float]]:
    """`closer` rows where the classifier is nearer the actual, then `farther` where the baseline is."""
    return [(actual * 1.1, actual * 2, actual)] * closer + [(actual * 3, actual * 1.2, actual)] * farther


class CheckTest(unittest.TestCase):
    def test_window_not_full_is_not_live(self):
        result = shadow.check(rows(9, 0), 10, 0.6)
        self.assertEqual(result.n, 9)
        self.assertEqual(result.win_share, 1.0)
        self.assertLess(result.error_classifier, result.error_baseline)
        self.assertFalse(result.live)

    def test_no_rows(self):
        self.assertEqual(shadow.check([], 10, 0.6), shadow.Check(0, None, None, None, False))

    def test_lower_median_but_only_half_the_wins_is_not_live(self):
        # Five near misses for the classifier, five big wins: its median error is lower, but it wins only 50 %.
        data = [(105.0, 104.0, 100.0)] * 5 + [(100.0, 400.0, 100.0)] * 5
        result = shadow.check(data, 10, 0.6)
        self.assertLess(result.error_classifier, result.error_baseline)
        self.assertEqual(result.win_share, 0.5)
        self.assertFalse(result.live)

    def test_wins_but_higher_median_is_not_live(self):
        data = [(110.0, 120.0, 100.0)] * 2 + [(2000.0, 2100.0, 100.0)] * 4 + [(10_000.0, 101.0, 100.0)] * 4
        result = shadow.check(data, 10, 0.6)
        self.assertEqual(result.win_share, 0.6)
        self.assertGreater(result.error_classifier, result.error_baseline)
        self.assertFalse(result.live)

    def test_lower_median_and_enough_wins_is_live(self):
        result = shadow.check(rows(6, 4), 10, 0.6)
        self.assertEqual(result.n, 10)
        self.assertAlmostEqual(result.win_share, 0.6)
        self.assertAlmostEqual(result.error_classifier, math.log(1.1))
        self.assertAlmostEqual(result.error_baseline, math.log(2))
        self.assertTrue(result.live)

    def test_only_the_newest_window_counts(self):
        # Ten old losses, then ten wins: the window sees only the wins. And back: newest losses revert it.
        self.assertTrue(shadow.check(rows(0, 10) + rows(10, 0), 10, 0.6).live)
        self.assertFalse(shadow.check(rows(10, 0) + rows(0, 10), 10, 0.6).live)
        self.assertEqual(shadow.check(rows(10, 0) + rows(0, 10), 10, 0.6).n, 10)

    def test_a_tie_is_not_a_win(self):
        data = [(110.0, 110.0, 100.0)] * 4 + [(101.0, 200.0, 100.0)] * 6
        result = shadow.check(data, 10, 0.6)
        self.assertAlmostEqual(result.win_share, 0.6)
        self.assertTrue(result.live)
        data = [(110.0, 110.0, 100.0)] * 5 + [(101.0, 200.0, 100.0)] * 5
        self.assertFalse(shadow.check(data, 10, 0.6).live)

    def test_medians(self):
        result = shadow.check([(200.0, 50.0, 100.0), (100.0, 400.0, 100.0), (300.0, 100.0, 100.0)], 3, 0.6)
        self.assertAlmostEqual(result.error_classifier, math.log(2))
        self.assertAlmostEqual(result.error_baseline, math.log(2))
        self.assertAlmostEqual(result.win_share, 1 / 3)
        self.assertFalse(result.live)


class ShadowCase(TrainerCase):
    def setUp(self):
        super().setUp()
        self.conn.execute("UPDATE projects SET estimates_enabled = true")

    def pool(self):
        pool = make_pool(make_conninfo(TEST_DB, options=f"-c search_path={self.schema}"))
        pool.open(True, 30)
        self.addCleanup(pool.close)
        return pool

    def open_issue(self, *, project=None, late=False, version=VERSION, used=False, name=None):
        """An open ticket with one good score; with `used`, it also has usage. Returns (ticket_id, score_id)."""
        project = project or self.project
        self.n += 1
        ticket = self.conn.execute(
            "INSERT INTO tickets (project_id, ticket, state) VALUES (%s, %s, 'open') RETURNING ticket_id",
            (project, name or f"#{5000 + self.n}")).fetchone()["ticket_id"]
        score = self.conn.execute(
            "INSERT INTO ticket_scores (ticket_id, scored_at, scorer_version, answers, features, late) "
            "VALUES (%s, now() - interval '1 hour', %s, %s, %s, %s) RETURNING score_id",
            (ticket, version, Jsonb(ANSWERS), Jsonb({"n_named_files": 2, "codegraph": "off"}), late)
        ).fetchone()["score_id"]
        if used:
            self.conn.execute(
                "INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, recorded_at, "
                "input_tokens, model) VALUES (%s, %s, 's', 'claude', %s, %s, now(), 1000, %s)",
                (CLIENT, f"open{self.n}", project, ticket, OPUS))
        return ticket, score

    def predictions(self, score=None):
        query = "SELECT kind, source, model_id, value FROM ticket_predictions"
        found = self.conn.execute(query + (" WHERE score_id = %s" if score else "") + " ORDER BY prediction_id",
                                  (score,) if score else ()).fetchall()
        return found

    def model_row(self, kind="tokens", project_id=-1, agent_model=OPUS):
        """A stored (blob-less) model row of a scope; returns its model_id."""
        project_id = self.project if project_id == -1 else project_id
        return queries.save_model(self.conn, kind=kind, project_id=project_id,
                                  agent_model=None if project_id is None else agent_model, scorer_version=VERSION,
                                  n_rows=50, sklearn_version=sklearn.__version__, promoted=True)["model_id"]

    def finished(self, classifier, baseline, actual, *, model_id, source="history", decider=None, project=None,
                 agent_model=OPUS, kind="tokens", late_by=None, finished_ago_days=30):
        """A finished ticket whose baseline score has a recorded `classifier` prediction (by `model_id`) and a
           `baseline` one from `source` (None: none), plus an optional `decider` one, all recorded before its first
           usage (or `late_by` after it). Actual tokens (or hand-entered review hours) = `actual`. Each finishes a
           minute after the previous one."""
        project = project or self.project
        self.n += 1
        ticket = self.conn.execute(
            "INSERT INTO tickets (project_id, ticket, state) VALUES (%s, %s, 'closed') RETURNING ticket_id",
            (project, f"#{9000 + self.n}")).fetchone()["ticket_id"]
        first = datetime.now(timezone.utc) - timedelta(days=finished_ago_days + 2) + timedelta(minutes=self.n)
        last = first + timedelta(days=2)
        score = self.conn.execute(
            "INSERT INTO ticket_scores (ticket_id, scored_at, scorer_version, answers, features) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING score_id",
            (ticket, first - timedelta(days=5), VERSION, Jsonb(ANSWERS), Jsonb({}))).fetchone()["score_id"]
        tokens = actual if kind == "tokens" else 50_000
        for i, when in enumerate((first, last)):
            self.conn.execute(
                "INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, recorded_at, "
                "input_tokens, model) VALUES (%s, %s, 's', 'claude', %s, %s, %s, %s, %s)",
                (CLIENT, f"f{self.n}-{i}", project, ticket, when, tokens // 2, agent_model))
        if kind == "review":
            self.conn.execute("INSERT INTO ticket_effort (ticket_id, review_hours) VALUES (%s, %s)", (ticket, actual))
        at = first + late_by if late_by is not None else first - timedelta(days=1)
        for src, value, mid in (("classifier", classifier, model_id), (source, baseline, None),
                                ("decider", decider, None)):
            if src is None or value is None:
                continue
            self.conn.execute("INSERT INTO ticket_predictions (ticket_id, score_id, kind, source, model_id, value, "
                              "recorded_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                              (ticket, score, kind, src, mid, value, at))
        return ticket


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class RecordTest(ShadowCase):
    def trained(self):
        self.done(20)
        for project_id in (self.project, None):
            for kind in ("tokens", "review"):
                self.assertEqual(self.train(kind=kind, project_id=project_id).status, trainer.TRAINED)

    def test_predictable_scores(self):
        ticket, score = self.open_issue()
        self.open_issue(used=True)
        self.open_issue(late=True)
        errored, _ = self.open_issue()
        self.conn.execute("INSERT INTO ticket_scores (ticket_id, scorer_version, error) VALUES (%s, %s, 'boom')",
                          (errored, VERSION))   # an error after a good score: the good one still counts
        disabled = self.project_named("acme/off")
        self.open_issue(project=disabled)
        found = queries.predictable_scores(self.conn)
        self.assertEqual([(r["ticket_id"], r["score_id"]) for r in found][0], (ticket, score))
        self.assertEqual(len(found), 2)
        row = found[0]
        self.assertEqual((row["project_id"], row["scorer_version"], row["answers"]), (self.project, VERSION, ANSWERS))
        self.assertEqual(row["features"]["n_named_files"], 2)

    def test_recording_is_idempotent_and_covers_every_source(self):
        self.trained()
        _, score = self.open_issue()
        added = trainer.record_predictions(self.conn, settings())
        found = self.predictions(score)
        sources = sorted((r["kind"], r["source"], r["model_id"] is not None) for r in found)
        self.assertEqual(sources, [("review", "classifier", True), ("review", "classifier", True),
                                   ("review", "decider", False),
                                   ("tokens", "classifier", True), ("tokens", "classifier", True),
                                   ("tokens", "decider", False), ("tokens", "history", False)])
        self.assertEqual(added, 7)
        models = {queries.active_model(self.conn, k, p, agent_model=m)["model_id"]
                  for k in ("tokens", "review") for p, m in ((self.project, OPUS), (None, None))}
        self.assertEqual({r["model_id"] for r in found if r["model_id"]}, models)
        self.assertTrue(all(r["value"] > 0 for r in found))
        self.assertEqual(trainer.record_predictions(self.conn, settings()), 0)
        self.assertEqual(len(self.predictions(score)), 7)

    def test_skips_scores_with_usage_and_late_scores(self):
        self.trained()
        self.open_issue(used=True)
        self.open_issue(late=True)
        self.assertEqual(trainer.record_predictions(self.conn, settings()), 0)
        self.assertEqual(self.predictions(), [])

    def test_without_history_or_models_only_the_decider_is_recorded(self):
        _, score = self.open_issue()
        trainer.record_predictions(self.conn, settings())
        self.assertEqual(sorted((r["kind"], r["source"]) for r in self.predictions(score)),
                         [("review", "decider"), ("tokens", "decider")])

    def test_a_model_of_another_scorer_version_does_not_apply(self):
        self.trained()
        _, old = self.open_issue(version="old")
        trainer.record_predictions(self.conn, settings())
        self.assertEqual({r["source"] for r in self.predictions(old)}, {"decider", "history"})

    def test_a_second_pass_burns_no_sequence_values(self):
        self.trained()
        self.open_issue()
        self.assertEqual(trainer.record_predictions(self.conn, settings()), 7)
        sequence = self.conn.execute(
            "SELECT pg_get_serial_sequence('ticket_predictions', 'prediction_id') AS name").fetchone()["name"]
        before = self.conn.execute(f"SELECT last_value FROM {sequence}").fetchone()["last_value"]
        self.assertEqual(trainer.record_predictions(self.conn, settings()), 0)
        self.assertEqual(self.conn.execute(f"SELECT last_value FROM {sequence}").fetchone()["last_value"], before)

    def test_every_repo_model_scope_records_and_a_non_main_one_can_go_live(self):
        self.done(20, model=OPUS)
        self.done(20, model=GPT)
        self.conn.execute(      # recent usage on no ticket: opus is the repo's main model
            "INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, recorded_at, input_tokens, "
            "model) VALUES (%s, 'main', 's', 'claude', %s, now() - interval '1 day', 100000000, %s)",
            (CLIENT, self.project, OPUS))
        for kind in ("tokens", "review"):
            for project_id, agent_model in ((self.project, OPUS), (self.project, GPT), (None, None)):
                self.assertEqual(self.train(kind=kind, project_id=project_id, agent_model=agent_model).status,
                                 trainer.TRAINED)
        ticket, score = self.open_issue()
        trainer.record_predictions(self.conn, settings())
        models = {k: {(p, m): queries.active_model(self.conn, k, p, agent_model=m)["model_id"]
                      for p, m in ((self.project, OPUS), (self.project, GPT), (None, None))}
                  for k in ("tokens", "review")}
        found = self.predictions(score)
        for kind in ("tokens", "review"):
            self.assertEqual({r["model_id"] for r in found if r["kind"] == kind and r["model_id"]},
                             set(models[kind].values()))
        # The issue is then done with gpt-5 at exactly what the gpt-5 scope predicted: that scope is judged on it.
        gpt = next(r["value"] for r in found if r["model_id"] == models["tokens"][(self.project, GPT)])
        self.conn.execute("UPDATE tickets SET state = 'closed' WHERE ticket_id = %s", (ticket,))
        self.conn.execute("UPDATE ticket_scores SET scored_at = now() - interval '25 days' WHERE score_id = %s",
                          (score,))
        self.conn.execute("UPDATE ticket_predictions SET recorded_at = now() - interval '20 days' "
                          "WHERE score_id = %s", (score,))
        self.conn.execute(
            "INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, ticket_id, recorded_at, "
            "input_tokens, model) VALUES (%s, 'gpt-done', 's', 'claude', %s, %s, now() - interval '10 days', %s, %s)",
            (CLIENT, self.project, ticket, round(gpt), GPT))
        result = trainer.shadow_check(self.conn, settings(shadow_window=1, shadow_win_share=1.0), "tokens",
                                      self.project, GPT)
        self.assertEqual((result.n, result.live), (1, True))
        # Shown estimates still only use the repo × main-model scope (or pooled): opus isn't live, pooled isn't.
        engine = views.Engine(self.conn, settings(), self.project)
        self.assertEqual(engine.main_model, OPUS)
        self.assertIsNone(engine.models["tokens"])

    def test_a_new_model_version_adds_rows_for_recorded_scores(self):
        self.trained()
        _, score = self.open_issue()
        trainer.record_predictions(self.conn, settings())
        self.assertEqual(self.train(force=True).status, trainer.TRAINED)   # tokens, project × opus: version 2
        self.assertEqual(trainer.record_predictions(self.conn, settings()), 1)
        tokens = [r for r in self.predictions(score) if r["kind"] == "tokens" and r["source"] == "classifier"]
        self.assertEqual(len(tokens), 3)

    def test_a_recording_failure_does_not_fail_the_train_pass(self):
        self.done(20)
        self.open_issue()
        with mock.patch("app.trainer.record_predictions", side_effect=RuntimeError("boom")), \
                self.assertLogs("ticket_tracker.trainer", "ERROR") as logs:
            outcomes = trainer.train_pass(self.pool(), settings())
        self.assertEqual(outcomes[("tokens", self.project, OPUS)].status, trainer.TRAINED)
        self.assertIn("recording predictions failed", "\n".join(logs.output))

    def test_the_train_pass_checks_scopes_and_records(self):
        self.done(20)
        _, score = self.open_issue()
        trainer.train_pass(self.pool(), settings())
        self.assertEqual(len(self.predictions(score)), 7)
        scopes = self.conn.execute("SELECT kind, project_id, agent_model, n, live FROM model_scopes "
                                   "ORDER BY kind, project_id NULLS LAST").fetchall()
        self.assertEqual([(r["kind"], r["project_id"], r["agent_model"]) for r in scopes],
                         [("review", self.project, OPUS), ("review", None, None),
                          ("tokens", self.project, OPUS), ("tokens", None, None)])
        self.assertTrue(all(r["n"] == 0 and not r["live"] for r in scopes))

    def test_a_stop_during_the_pass_skips_checks_and_recording(self):
        self.done(20)
        self.open_issue()
        stop = threading.Event()

        def scopes(conn):
            stop.set()      # shutdown arrives once training is over
            return [(self.project, OPUS)]
        with mock.patch("app.queries.scopes_with_models", side_effect=scopes), \
                mock.patch("app.trainer.shadow_check") as check, mock.patch("app.trainer.record") as record:
            trainer.train_pass(self.pool(), settings(), stop)
        check.assert_not_called()
        record.assert_not_called()

    def test_the_scoring_pass_records_and_survives_a_recording_failure(self):
        _, score = self.open_issue()
        s = settings(decider_url="http://decider")
        summary = {"scored": 1, "retry": False}
        with mock.patch("app.scorer.score_due", mock.AsyncMock(return_value=summary)):
            self.assertEqual(jobs.score(self.pool(), Registry([]), s), summary)
        self.assertEqual(len(self.predictions(score)), 2)
        with mock.patch("app.scorer.score_due", mock.AsyncMock(return_value=summary)), \
                mock.patch("app.trainer.record_predictions", side_effect=RuntimeError("boom")), \
                self.assertLogs("ticket_tracker.scorer", "ERROR") as logs:
            self.assertEqual(jobs.score(self.pool(), Registry([]), s), summary)
        self.assertIn("recording predictions failed", "\n".join(logs.output))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ShadowRowsTest(ShadowCase):
    def shadow(self, kind="tokens", project_id=-1, agent_model=OPUS, window=10):
        project_id = self.project if project_id == -1 else project_id
        return queries.shadow_rows(self.conn, kind, project_id, None if project_id is None else agent_model, window)

    def test_rows_oldest_first_newest_window(self):
        model = self.model_row()
        tickets = [self.finished(100_000 + i, 200_000, 150_000, model_id=model) for i in range(4)]
        found = self.shadow(window=3)
        self.assertEqual([r["ticket_id"] for r in found], tickets[1:])
        self.assertEqual((found[0]["classifier"], found[0]["baseline"], found[0]["actual"]),
                         (100_001, 200_000, 150_000))

    def test_predictions_recorded_after_first_usage_do_not_count(self):
        model = self.model_row()
        self.finished(100_000, 200_000, 150_000, model_id=model, late_by=timedelta(hours=1))
        kept = self.finished(100_000, 200_000, 150_000, model_id=model)
        self.assertEqual([r["ticket_id"] for r in self.shadow()], [kept])

    def test_a_repo_model_scope_ignores_another_models_tickets(self):
        model = self.model_row()
        gpt_model = self.model_row(agent_model=GPT)
        self.finished(100_000, 200_000, 150_000, model_id=model, agent_model=GPT)
        mine = self.finished(100_000, 200_000, 150_000, model_id=model)
        gpts = self.finished(100_000, 200_000, 150_000, model_id=gpt_model, agent_model=GPT)
        self.assertEqual([r["ticket_id"] for r in self.shadow()], [mine])
        self.assertEqual([r["ticket_id"] for r in self.shadow(agent_model=GPT)], [gpts])

    def test_only_the_scopes_classifier_rows_count_any_version(self):
        v1 = self.model_row()
        v2 = self.model_row()
        pooled = self.model_row(project_id=None)
        a = self.finished(100_000, 200_000, 150_000, model_id=v1)
        b = self.finished(110_000, 200_000, 150_000, model_id=v2)
        c = self.finished(120_000, 200_000, 150_000, model_id=pooled)
        self.assertEqual([r["ticket_id"] for r in self.shadow()], [a, b])
        self.assertEqual([r["ticket_id"] for r in self.shadow(project_id=None)], [c])

    def test_history_is_preferred_over_the_decider(self):
        model = self.model_row()
        self.finished(100_000, 200_000, 150_000, model_id=model, decider=900_000)
        self.finished(100_000, 300_000, 150_000, model_id=model, source="decider")
        self.finished(100_000, None, 150_000, model_id=model, source=None)    # no comparator: left out
        self.assertEqual([r["baseline"] for r in self.shadow()], [200_000, 300_000])

    def test_review_rows_use_review_hours_and_the_decider(self):
        model = self.model_row(kind="review")
        self.finished(2.0, 6.0, 3.0, model_id=model, source="decider", kind="review")
        [row] = self.shadow(kind="review")
        self.assertEqual((row["classifier"], row["baseline"], row["actual"]), (2.0, 6.0, 3.0))
        self.assertEqual(self.shadow(), [])

    def test_actual_is_useful_tokens(self):
        model = self.model_row()
        partly = self.finished(100_000, 200_000, 150_000, model_id=model)
        fully = self.finished(100_000, 200_000, 150_000, model_id=model)
        self.conn.execute("UPDATE usage SET wasted = true WHERE usage_id = %s", (f"f{self.n - 1}-0",))
        self.conn.execute("UPDATE usage SET wasted = true WHERE ticket_id = %s", (fully,))
        [row] = self.shadow()
        self.assertEqual((row["ticket_id"], row["actual"], row["baseline"]), (partly, 75_000, 200_000))

    def test_unfinished_tickets_do_not_count(self):
        model = self.model_row()
        self.finished(100_000, 200_000, 150_000, model_id=model, finished_ago_days=2)
        self.assertEqual(self.shadow(), [])


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ShadowCheckTest(ShadowCase):
    def check(self, s=None):
        return trainer.shadow_check(self.conn, s or settings(), "tokens", self.project, OPUS)

    def test_live_and_back(self):
        model = self.model_row()
        for _ in range(9):
            self.finished(110_000, 200_000, 100_000, model_id=model)
        result = self.check()
        self.assertEqual((result.n, result.live), (9, False))
        stored = queries.model_scope(self.conn, "tokens", self.project, OPUS)
        self.assertEqual((stored["n"], stored["live"], stored["live_since"]), (9, False, None))
        self.assertEqual(stored["win_share"], 1.0)

        self.finished(110_000, 200_000, 100_000, model_id=model)
        with self.assertLogs("ticket_tracker.trainer", "INFO") as logs:
            self.assertTrue(self.check().live)
        self.assertIn(f"project {self.project} · {OPUS} tokens model went live", logs.output[0])
        since = queries.model_scope(self.conn, "tokens", self.project, OPUS)["live_since"]
        self.assertIsNotNone(since)
        self.check()
        self.assertEqual(queries.model_scope(self.conn, "tokens", self.project, OPUS)["live_since"], since)

        for _ in range(5):
            self.finished(300_000, 120_000, 100_000, model_id=model)
        with self.assertLogs("ticket_tracker.trainer", "INFO") as logs:
            result = self.check()
        self.assertFalse(result.live)
        self.assertIn("back to shadow", logs.output[0])
        stored = queries.model_scope(self.conn, "tokens", self.project, OPUS)
        self.assertEqual((stored["live"], stored["live_since"], stored["win_share"]), (False, None, 0.5))
        self.assertIsNone(queries.model_scope(self.conn, "review", self.project, OPUS))

    def test_settings_decide_the_window_and_share(self):
        model = self.model_row()
        for _ in range(3):
            self.finished(110_000, 200_000, 100_000, model_id=model)
        self.assertTrue(self.check(settings(shadow_window=3, shadow_win_share=1.0)).live)
        self.finished(300_000, 120_000, 100_000, model_id=model)
        self.assertFalse(self.check(settings(shadow_window=3, shadow_win_share=1.0)).live)

    def test_pooled_scope(self):
        model = self.model_row(project_id=None)
        other = self.project_named("acme/gadgets")
        for project in (self.project, other):
            for _ in range(5):
                self.finished(110_000, 200_000, 100_000, model_id=model, project=project, agent_model=GPT)
        result = trainer.shadow_check(self.conn, settings(), "tokens", None, None)
        self.assertTrue(result.live)
        self.assertTrue(queries.model_scope(self.conn, "tokens", None, None)["live"])

    def test_retrain_now_checks_the_scopes_it_touched(self):
        self.done(20)
        trainer.train_scope(self.conn, settings(), self.project, force=True)
        self.assertIsNotNone(queries.model_scope(self.conn, "tokens", self.project, OPUS))
        self.assertIsNotNone(queries.model_scope(self.conn, "review", self.project, OPUS))
        self.assertIsNone(queries.model_scope(self.conn, "tokens", None, None))
