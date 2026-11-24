"""Stage 3 classifier in the estimate engine and the settings pages: token and review precedence, source labels,
the model lists and the "retrain now" actions. Need a Postgres at TEST_DATABASE_URL (see test_api)."""
import json
import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import sklearn

from app import classifier, queries, trainer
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

    def test_retrain_below_threshold(self):
        # POST/redirect/GET: the outcome is stored per scope and shown by the settings page, so a reload doesn't
        # train again.
        resp = self.client.post(f"/projects/{self.gh}/settings/retrain", auth=("u", "p"), headers=SAME_ORIGIN,
                                follow_redirects=False)
        self.assertEqual(resp.status_code, 303, resp.text)
        self.assertEqual(resp.headers["location"], f"/projects/{self.gh}/settings?msg=retrained")
        resp = self.client.get(resp.headers["location"], auth=("u", "p"))
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("tokens model: 0 of 50 finished tickets", resp.text)
        self.assertIn("review model: 0 of 50 finished tickets with review hours", resp.text)
        resp = self.client.post("/settings/retrain", auth=("u", "p"), headers=SAME_ORIGIN)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("training starts at 50", resp.text)

    def test_retrain_forces_both_kinds_and_escapes_the_outcome(self):
        calls = []

        def fake(conn, settings, kind, project_id, force=False):
            calls.append((kind, project_id, force))
            return trainer.Outcome(trainer.ERROR if kind == "review" else trainer.PROMOTED, "<b>v9</b> done", 9)

        with mock.patch("app.main.trainer.train_due", fake):
            resp = self.client.post(f"/projects/{self.gh}/settings/retrain", auth=("u", "p"),
                                    headers=SAME_ORIGIN)
            pooled = self.client.post("/settings/retrain", auth=("u", "p"), headers=SAME_ORIGIN)
        self.assertEqual(calls, [("tokens", self.gh, True), ("review", self.gh, True),
                                 ("tokens", None, True), ("review", None, True)])
        for r in (resp, pooled):
            self.assertEqual(r.status_code, 200)
            self.assertIn("&lt;b&gt;v9&lt;/b&gt; done", r.text)
            self.assertNotIn("<b>v9</b>", r.text)

    def test_retrain_while_training_says_already_running(self):
        calls = []
        with mock.patch("app.main.trainer.train_due", lambda *a, **k: calls.append(a)),                 self.app.state.pool.connection() as busy:
            for scope, path in ((self.gh, f"/projects/{self.gh}/settings/retrain"), (None, "/settings/retrain")):
                with trainer.scope_lock(busy, scope) as got:
                    self.assertTrue(got)
                    resp = self.client.post(path, auth=("u", "p"), headers=SAME_ORIGIN, follow_redirects=False)
                    self.assertEqual(resp.status_code, 303)
                    self.assertTrue(resp.headers["location"].endswith("?msg=retrain-running"))
                    page = self.client.get(resp.headers["location"], auth=("u", "p"))
                    self.assertEqual(page.status_code, 200)
                    self.assertIn("Training is already running", page.text)
                    self.assertNotIn('class="notice err"', page.text)  # a status, not an error
        self.assertEqual(calls, [])

    def test_retrain_outcome_is_per_scope(self):
        self.client.post("/settings/retrain", auth=("u", "p"), headers=SAME_ORIGIN)
        page = self.client.get(f"/projects/{self.gh}/settings?msg=retrained", auth=("u", "p")).text
        self.assertNotIn("training starts at 50", page)       # the pooled outcome isn't the project's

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
