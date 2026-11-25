"""Stage 3 classifier in the estimate engine and the settings pages: token and review precedence, source labels,
the model lists and the "retrain now" actions. Need a Postgres at TEST_DATABASE_URL (see test_api)."""
import json
import re
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import sklearn
from kombu.exceptions import OperationalError

from app import classifier, jobs, queries, trainer
from app.questions import question_set
from tests.test_api import SAME_ORIGIN, TEST_DB, EstimatesCase, answers

LEVEL_TOKENS = (20_000, 80_000, 300_000, 1_200_000)
LEVEL_HOURS = (0.5, 2.0, 6.0, 16.0)
VERSION = "v1"                     # EstimatesCase scores carry scorer_version 'v1'


def training_rows(n=40):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [{"answers": answers(), "features": {"n_named_files": i % 4}, "tokens": LEVEL_TOKENS[i % 4] + i,
             "review_hours": LEVEL_HOURS[i % 4], "finished_at": start + timedelta(hours=i)} for i in range(n)]


class ModelCase(EstimatesCase):
    def setUp(self):
        super().setUp()
        self.questions = question_set(self.app.state.settings)
        self.trained = {kind: classifier.train(training_rows(), kind, self.questions) for kind in classifier.KINDS}

    def save(self, kind="tokens", project_id=-1, scorer_version=VERSION, sklearn_version=None, promoted=True,
             error=None):
        project_id = self.gh if project_id == -1 else project_id
        trained = self.trained[kind]
        with self.app.state.pool.connection() as conn:
            return queries.save_model(
                conn, kind=kind, project_id=project_id, scorer_version=scorer_version, n_rows=40,
                sklearn_version=sklearn_version or sklearn.__version__, n_train=30, n_holdout=10,
                error_candidate=0.25, error_current=0.75, current_source="history or decider guess",
                promoted=promoted, blob=None if error else classifier.dump(trained),
                meta={"edges": trained.edges, "medians": trained.medians,
                      "feature_names": trained.feature_names}, error=error)["version"]

    def scored(self, level=3, version=VERSION, title="Big one"):
        ticket_id = self.issue(title)
        self.sql("INSERT INTO ticket_scores (ticket_id, scorer_version, answers, features, scored_at) "
                 "VALUES (%s, %s, %s, %s, now())", ticket_id, version, json.dumps(answers()),
                 json.dumps({"n_named_files": level}))
        return ticket_id

    def expected(self, kind, level=3):
        return classifier.predict(self.trained[kind], answers(), {"n_named_files": level})

    def estimate(self, ticket_id):
        return next(r for r in self.data()["rows"] if r["ticket_id"] == ticket_id)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class EngineModelTest(ModelCase):
    def test_repo_model_gives_the_token_estimate(self):
        self.save()
        ticket_id = self.scored()
        row = self.estimate(ticket_id)
        p = self.expected("tokens")
        self.assertEqual(row["tokens_source"], "classifier v1 (project)")
        self.assertAlmostEqual(row["tokens"], p.expected)
        self.assertEqual((row["tokens_low"], row["tokens_high"]), (p.low, p.high))
        self.assertAlmostEqual(row["tokens_suggested"], p.suggested)
        self.assertEqual(row["suggested_pct"], 90)
        self.assertAlmostEqual(row["agent_cost"], p.expected / 1_000_000 * row["rate"])
        self.assertEqual(row["review_source"], "decider")          # no review model
        self.assertEqual(row["review_hours"], 0.5)
        page = self.row(self.page(), ticket_id)
        self.assertIn("classifier v1 (project)", page)
        self.assertIn("(p90)", page)

    def test_pooled_model_when_the_repo_has_none(self):
        self.save(project_id=None)
        ticket_id = self.scored()
        self.assertEqual(self.estimate(ticket_id)["tokens_source"], "classifier v1 (pooled)")
        self.save()
        self.save()                                              # repo v2 wins over pooled v1
        self.assertEqual(self.estimate(ticket_id)["tokens_source"], "classifier v2 (project)")

    def test_old_scorer_version_falls_back(self):
        self.save()
        old = self.scored(version="v0", title="Old")
        new = self.scored(title="New")                            # the newest score makes 'v1' current
        self.assertEqual(self.estimate(old)["tokens_source"], "decider guess")
        self.assertEqual(self.estimate(old)["suggested_pct"], 75)
        self.assertEqual(self.estimate(new)["tokens_source"], "classifier v1 (project)")

    def test_model_of_an_old_scorer_version_is_ignored(self):
        self.save(scorer_version="v0")
        self.assertEqual(self.estimate(self.scored())["tokens_source"], "decider guess")

    def test_model_from_another_sklearn_is_ignored(self):
        self.save(sklearn_version="0.0")
        ticket_id = self.scored()
        self.assertEqual(self.estimate(ticket_id)["tokens_source"], "decider guess")
        self.save(project_id=None)
        self.assertEqual(self.estimate(ticket_id)["tokens_source"], "classifier v1 (pooled)")

    def test_review_model_replaces_review_hours(self):
        self.set_budget(hourly=100.0)
        self.save("review")
        ticket_id = self.scored()
        row = self.estimate(ticket_id)
        hours = self.expected("review").expected
        self.assertAlmostEqual(row["review_hours"], hours)
        self.assertGreater(hours, 1)                              # the decider said "<1h"
        self.assertEqual(row["review_source"], "classifier v1 (project)")
        self.assertAlmostEqual(row["review_cost"], hours * 100)
        self.assertAlmostEqual(row["net_saving"], row["human_cost"] - row["agent_cost"] - row["review_cost"])
        self.assertEqual(row["tokens_source"], "decider guess")    # no tokens model
        self.assertIn("classifier v1 (project)", self.row(self.page(), ticket_id))
        ticket = self.client.get(f"/tickets/{ticket_id}", auth=("u", "p")).text
        self.assertIn("classifier v1 (project)", ticket)

    def test_api_carries_the_sources(self):
        self.save()
        self.save("review", project_id=None)
        self.scored()
        data = self.client.get("/api/v1/estimates", params={"repo": "acme/widgets"}, auth=("u", "p")).json()
        [issue] = data["issues"]
        self.assertEqual(issue["tokens"]["source"], "classifier v1 (project)")
        self.assertEqual(issue["tokens"]["suggested_pct"], 90)
        self.assertEqual(issue["review_source"], "classifier v1 (pooled)")
        single = self.client.get("/api/v1/estimates", params={"repo": "acme/widgets", "ticket": issue["ticket"]},
                                 auth=("u", "p")).json()
        self.assertEqual((single["tokens"]["source"], single["review_source"]),
                         ("classifier v1 (project)", "classifier v1 (pooled)"))

    def test_without_models_the_review_source_is_the_decider(self):
        ticket_id = self.scored()
        row = self.estimate(ticket_id)
        self.assertEqual((row["tokens_source"], row["review_source"]), ("decider guess", "decider"))


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ModelSettingsTest(ModelCase):
    def test_models_listed_on_the_project_page(self):
        self.save()
        self.save(promoted=False)
        self.save("review", error="ValueError: training needs at least two label classes")
        page = self.client.get(f"/projects/{self.gh}/settings", auth=("u", "p")).text
        models = re.search(r'<section id="models">.*?</section>', page, re.S).group(0)
        self.assertEqual(len(re.findall(r"<tr data-model=", models)), 3)
        self.assertIn("0.250", models)
        self.assertIn("0.750", models)
        self.assertIn("history or AI estimate", models)  # source_label
        self.assertIn("two label classes", models)
        self.assertIn("active", models)
        self.assertIn(f'action="/projects/{self.gh}/settings/retrain"', models)
        pooled = self.client.get("/settings", auth=("u", "p")).text
        self.assertIn("no models trained yet", re.search(r'<section id="models">.*?</section>', pooled, re.S)
                      .group(0))

    def test_pooled_models_listed_on_settings(self):
        self.save(project_id=None)
        page = self.client.get("/settings", auth=("u", "p")).text
        models = re.search(r'<section id="models">.*?</section>', page, re.S).group(0)
        self.assertEqual(len(re.findall(r"<tr data-model=", models)), 1)
        self.assertIn('action="/settings/retrain"', models)
        project = self.client.get(f"/projects/{self.gh}/settings", auth=("u", "p")).text
        self.assertNotIn("<tr data-model=", project)

    def retrain(self, scope):
        """POST "retrain now" for a scope (None = pooled); returns the redirect."""
        path = "/settings/retrain" if scope is None else f"/projects/{scope}/settings/retrain"
        return self.client.post(path, auth=("u", "p"), headers=SAME_ORIGIN, follow_redirects=False)

    def outcome(self, scope):
        with self.app.state.pool.connection() as conn:
            return queries.retrain_outcome(conn, scope)

    def wait_outcome(self, scope):
        """Wait for the in-process retrain thread to store the scope's outcome."""
        deadline = time.monotonic() + 20
        while (row := self.outcome(scope)) is None or row["pending"]:
            self.assertLess(time.monotonic(), deadline, "the retrain outcome was never stored")
            time.sleep(0.05)
        return row

    def page(self, scope):
        path = "/settings" if scope is None else f"/projects/{scope}/settings"
        resp = self.client.get(path, auth=("u", "p"))
        self.assertEqual(resp.status_code, 200, resp.text)
        return re.search(r'<section id="models">.*?</section>', resp.text, re.S).group(0)

    def test_retrain_below_threshold(self):
        # POST/redirect/GET: the retrain runs in a thread (in-process mode), its outcome is stored per scope and
        # shown by the settings page, so a reload doesn't train again.
        resp = self.retrain(self.gh)
        self.assertEqual(resp.status_code, 303, resp.text)
        self.assertEqual(resp.headers["location"], f"/projects/{self.gh}/settings?msg=retrain-queued")
        page = self.client.get(resp.headers["location"], auth=("u", "p"))
        self.assertIn("Retraining queued", page.text)
        self.wait_outcome(self.gh)
        models = self.page(self.gh)
        self.assertIn("tokens model: 0 of 50 finished tickets", models)
        self.assertIn("review model: 0 of 50 finished tickets with review hours", models)
        self.assertNotIn("retrain queued", models)
        self.assertEqual(self.retrain(None).status_code, 303)
        self.wait_outcome(None)
        self.assertIn("training starts at 50", self.page(None))

    def test_retrain_returns_before_training_finishes(self):
        release, started = threading.Event(), threading.Event()

        def slow(conn, settings, kind, project_id, force=False):
            started.set()
            release.wait(10)
            return trainer.Outcome(trainer.BELOW, "done slowly", None)

        with mock.patch("app.jobs.trainer.train_due", slow):
            try:
                resp = self.retrain(self.gh)
                self.assertEqual(resp.status_code, 303)
                self.assertTrue(started.wait(10))
                row = self.outcome(self.gh)
                self.assertTrue(row["pending"])
                self.assertIsNotNone(row["queued_at"])
                models = self.page(self.gh)
                self.assertIn("retrain queued at", models)
                self.assertIn("reload to see the outcome", models)
            finally:
                release.set()
            self.wait_outcome(self.gh)
        self.assertIn("done slowly", self.page(self.gh))

    def test_retrain_forces_both_kinds_and_escapes_the_outcome(self):
        calls = []

        def fake(conn, settings, kind, project_id, force=False):
            calls.append((kind, project_id, force))
            return trainer.Outcome(trainer.ERROR if kind == "review" else trainer.PROMOTED, "<b>v9</b> done", 9)

        with mock.patch("app.jobs.trainer.train_due", fake):
            self.retrain(self.gh)
            self.wait_outcome(self.gh)
            self.retrain(None)
            self.wait_outcome(None)
        self.assertEqual(calls, [("tokens", self.gh, True), ("review", self.gh, True),
                                 ("tokens", None, True), ("review", None, True)])
        for scope in (self.gh, None):
            models = self.page(scope)
            self.assertIn("&lt;b&gt;v9&lt;/b&gt; done", models)
            self.assertNotIn("<b>v9</b>", models)
            self.assertIn('class="notice err"', models)    # the failed review model is shown as an error
            self.assertRegex(models, r"at \d{4}-\d\d-\d\d \d\d:\d\d UTC")

    def test_retrain_while_training_says_already_running(self):
        calls = []
        with mock.patch("app.jobs.trainer.train_due", lambda *a, **k: calls.append(a)), \
                self.app.state.pool.connection() as busy:
            for scope in (self.gh, None):
                with trainer.scope_lock(busy, scope) as got:
                    self.assertTrue(got)
                    resp = self.retrain(scope)
                    self.assertEqual(resp.status_code, 303)
                    self.assertTrue(resp.headers["location"].endswith("?msg=retrain-queued"))
                    self.assertEqual(self.wait_outcome(scope)["error"], jobs.BUSY_TEXT)
                    self.assertIn("already running", self.page(scope))
        self.assertEqual(calls, [])

    def test_retrain_outcome_is_per_scope(self):
        self.retrain(None)
        self.wait_outcome(None)
        self.assertIsNone(self.outcome(self.gh))
        models = self.page(self.gh)
        self.assertNotIn("training starts at 50", models)       # the pooled outcome isn't the project's
        self.assertNotIn("retrain queued", models)

    def test_retrain_in_worker_mode_publishes_the_task(self):
        self.app.state.settings.broker_url = "redis://broker:6379/0"
        from app import worker
        with mock.patch.object(worker.retrain, "delay") as delay:
            resp = self.retrain(self.gh)
        self.assertEqual(resp.headers["location"], f"/projects/{self.gh}/settings?msg=retrain-queued")
        delay.assert_called_once_with(self.gh)
        self.assertTrue(self.outcome(self.gh)["pending"])
        self.assertIn("retrain queued at", self.page(self.gh))
        # The worker runs the job: the page shows its outcome instead.
        jobs.retrain(self.app.state.pool, self.app.state.settings, self.gh)
        models = self.page(self.gh)
        self.assertIn("tokens model: 0 of 50 finished tickets", models)
        self.assertNotIn("retrain queued", models)
        # Queued again: the previous outcome stays shown, with its time, below the queued line
        with mock.patch.object(worker.retrain, "delay"):
            self.retrain(self.gh)
        models = self.page(self.gh)
        self.assertIn("retrain queued at", models)
        self.assertIn("last retrain at", models)
        self.assertIn("tokens model: 0 of 50 finished tickets", models)
        # A queue that never reported back (lost by the broker, a killed worker) stops saying "queued"
        with self.app.state.pool.connection() as conn:
            conn.execute("UPDATE retrain_outcomes SET queued_at = now() - interval '31 minutes', "
                         "at = now() - interval '40 minutes' WHERE scope = %s", (self.gh,))
        models = self.page(self.gh)
        self.assertNotIn("retrain queued at", models)
        self.assertIn("the queued retrain never reported back; try again", models)
        self.assertIn("last retrain at", models)

    def test_retrain_with_the_queue_unreachable(self):
        jobs.retrain(self.app.state.pool, self.app.state.settings, None)    # the pooled scope has an outcome
        before = self.outcome(None)

        def unreachable(name, *args):
            raise OperationalError("Error 111 connecting to broker:6379. Connection refused.")

        self.app.state.dispatch = unreachable
        with self.assertLogs("ticket_tracker", "ERROR"):
            for scope in (self.gh, None):
                resp = self.retrain(scope)
                self.assertEqual(resp.status_code, 303)
                self.assertTrue(resp.headers["location"].endswith("?msg=retrain-failed"))
                page = self.client.get(resp.headers["location"], auth=("u", "p")).text
                self.assertIn('<p class="notice err" role="alert">error: Couldn&#39;t queue the retrain', page)
                self.assertNotIn("retrain queued", page)
        self.assertIsNone(self.outcome(self.gh))           # nothing stored for a scope without an outcome
        self.assertEqual(self.outcome(None), before)       # the earlier outcome is kept, not pending
        self.assertIn("training starts at 50", self.page(None))

    def test_retrain_needs_login_and_same_origin(self):
        for path in (f"/projects/{self.gh}/settings/retrain", "/settings/retrain"):
            self.assertEqual(self.client.post(path, headers=SAME_ORIGIN).status_code, 401)
            self.assertEqual(self.client.post(path, auth=("u", "p")).status_code, 403)
            self.assertEqual(self.client.post(path, auth=("u", "p"),
                                              headers={"Origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(self.client.post("/projects/99999/settings/retrain", auth=("u", "p"),
                                          headers=SAME_ORIGIN).status_code, 404)


if __name__ == "__main__":
    unittest.main()
