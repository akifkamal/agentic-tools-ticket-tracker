"""Stage 3/6 classifiers in the estimate engine and the settings pages: token and review precedence, source labels,
the model lists and the "retrain now" actions. Need a Postgres at TEST_DATABASE_URL (see test_api)."""
import json
import re
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

import sklearn
from kombu.exceptions import OperationalError

from app import classifier, jobs, main, queries, trainer, views
from app.questions import question_set
from tests.test_api import SAME_ORIGIN, TEST_DB, EstimatesCase, answers, body, session

LEVEL_TOKENS = (20_000, 80_000, 300_000, 1_200_000)
LEVEL_HOURS = (0.5, 2.0, 6.0, 16.0)
VERSION = "v1"                     # EstimatesCase scores carry scorer_version 'v1'


def training_rows(n=40):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [{"answers": answers(), "features": {"n_named_files": i % 4}, "tokens": LEVEL_TOKENS[i % 4] + i,
             "review_hours": LEVEL_HOURS[i % 4], "finished_at": start + timedelta(hours=i)} for i in range(n)]


MAIN = "claude-opus-5-5"           # the repo's main model in these tests (as in the fixture's usage)
REPO_SOURCE = f"classifier v1 (project · {MAIN})"


class ModelCase(EstimatesCase):
    def setUp(self):
        super().setUp()
        self.questions = question_set(self.app.state.settings)
        self.trained = {kind: classifier.train(training_rows(), kind, self.questions) for kind in classifier.KINDS}

    def save(self, kind="tokens", project_id=-1, scorer_version=VERSION, sklearn_version=None, promoted=True,
             error=None, agent_model=-1):
        """A model row; by default the repo × MAIN scope of the GitHub project (project_id None: pooled)."""
        project_id = self.gh if project_id == -1 else project_id
        if agent_model == -1:
            agent_model = None if project_id is None else MAIN
        trained = self.trained[kind]
        with self.app.state.pool.connection() as conn:
            return queries.save_model(
                conn, kind=kind, project_id=project_id, agent_model=agent_model, scorer_version=scorer_version,
                n_rows=40, sklearn_version=sklearn_version or sklearn.__version__, n_train=30, n_holdout=10,
                error_candidate=0.25, error_current=0.75, current_source="history or decider guess",
                promoted=promoted, blob=None if error else classifier.dump(trained),
                meta={"edges": trained.edges, "medians": trained.medians,
                      "feature_names": trained.feature_names}, error=error)["version"]

    def live(self, kind="tokens", project_id=-1, agent_model=-1, on=True):
        """Store a scope's shadow check as live (or not); the default scope as in `save`."""
        project_id = self.gh if project_id == -1 else project_id
        if agent_model == -1:
            agent_model = None if project_id is None else MAIN
        with self.app.state.pool.connection() as conn:
            queries.save_model_scope(conn, kind, project_id, agent_model, n=10, error_classifier=0.2,
                                     error_baseline=0.5, win_share=0.8 if on else 0.3, live=on)

    def main_model(self, model=MAIN, tokens=1000):
        """Recent usage of the GitHub project (on no ticket) by `model`: the repo's main model is the one with the
           most tokens."""
        self.sql("INSERT INTO usage (client_id, usage_id, session_id, agent, project_id, model, input_tokens, "
                 "recorded_at) VALUES (%s, %s, 'sm', 'claude', %s, %s, %s, now() - interval '1 day')",
                 self.client_id, f"m{next(self.names)}", self.gh, model, tokens)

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

    def source(self, ticket_id):
        return self.estimate(ticket_id)["tokens_source"]


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class EngineModelTest(ModelCase):
    """Stage 6 precedence: the live repo × main-model classifier, the live pooled one, history, the decider guess."""

    def setUp(self):
        super().setUp()
        self.main_model()

    def test_live_repo_model_gives_the_token_estimate(self):
        self.save()
        self.live()
        ticket_id = self.scored()
        row = self.estimate(ticket_id)
        p = self.expected("tokens")
        self.assertEqual(row["tokens_source"], REPO_SOURCE)
        self.assertAlmostEqual(row["tokens"], p.expected)
        self.assertEqual((row["tokens_low"], row["tokens_high"]), (p.low, p.high))
        self.assertAlmostEqual(row["tokens_suggested"], p.suggested)
        self.assertEqual(row["suggested_pct"], 90)
        self.assertAlmostEqual(row["agent_cost"], p.expected / 1_000_000 * row["rate"])
        self.assertEqual(row["review_source"], "decider")          # no review model
        self.assertEqual(row["review_hours"], 0.5)
        page = self.row(self.page(), ticket_id)
        self.assertIn(f"classifier v1 (this repo · {MAIN})", page)
        self.assertIn("(p90)", page)

    def test_precedence(self):
        for _ in range(5):
            self.finished(300_000)                                # history n=5 (project) for agent tier 3
        ticket_id = self.scored()
        self.assertEqual(self.source(ticket_id), "history n=5 (project)")
        self.save(project_id=None)
        self.save()
        self.assertEqual(self.source(ticket_id), "history n=5 (project)")    # both in shadow: never shown
        self.live(project_id=None)
        self.assertEqual(self.source(ticket_id), "classifier v1 (pooled)")
        self.live()
        self.assertEqual(self.source(ticket_id), REPO_SOURCE)
        self.live(on=False)                                       # the repo scope goes back to shadow
        self.assertEqual(self.source(ticket_id), "classifier v1 (pooled)")
        self.live(project_id=None, on=False)
        self.assertEqual(self.source(ticket_id), "history n=5 (project)")

    def test_decider_guess_without_live_models_or_history(self):
        self.save(project_id=None)
        self.save()
        ticket_id = self.scored()
        self.assertEqual(self.source(ticket_id), "decider guess")
        self.live("review")                                       # another kind's scope being live doesn't count
        self.live(project_id=None, on=False)
        self.assertEqual(self.source(ticket_id), "decider guess")

    def test_live_scope_without_a_model_falls_through(self):
        self.live()
        self.live(project_id=None)
        self.assertEqual(self.source(self.scored()), "decider guess")

    def test_repo_model_of_another_agent_model_is_not_used(self):
        self.save(agent_model="gpt-5")
        self.live(agent_model="gpt-5")
        ticket_id = self.scored()
        self.assertEqual(self.source(ticket_id), "decider guess")
        self.save(project_id=None)
        self.live(project_id=None)
        self.assertEqual(self.source(ticket_id), "classifier v1 (pooled)")
        self.main_model("gpt-5", tokens=10**8)                     # gpt-5 becomes the repo's main model
        self.assertEqual(self.source(ticket_id), "classifier v1 (project · gpt-5)")

    def test_retired_per_repo_model_is_not_used(self):
        self.save(agent_model=None)                               # a stage 3 per-repo row
        self.live(agent_model=None)
        self.assertEqual(self.source(self.scored()), "decider guess")

    def test_newest_version_of_a_live_scope(self):
        self.save()
        self.save()
        self.live()
        self.assertEqual(self.source(self.scored()), f"classifier v2 (project · {MAIN})")

    def test_old_scorer_version_falls_back(self):
        self.save()
        self.live()
        old = self.scored(version="v0", title="Old")
        new = self.scored(title="New")                            # the newest score makes 'v1' current
        self.assertEqual(self.source(old), "decider guess")
        self.assertEqual(self.estimate(old)["suggested_pct"], 75)
        self.assertEqual(self.source(new), REPO_SOURCE)

    def test_model_of_an_old_scorer_version_is_ignored(self):
        self.save(scorer_version="v0")
        self.live()
        self.assertEqual(self.source(self.scored()), "decider guess")

    def test_model_from_another_sklearn_is_ignored(self):
        self.save(sklearn_version="0.0")
        self.live()
        ticket_id = self.scored()
        self.assertEqual(self.source(ticket_id), "decider guess")
        self.save(project_id=None)
        self.live(project_id=None)
        self.assertEqual(self.source(ticket_id), "classifier v1 (pooled)")

    def test_review_model_replaces_review_hours(self):
        self.set_budget(hourly=100.0)
        self.save("review")
        ticket_id = self.scored()
        self.assertEqual(self.estimate(ticket_id)["review_source"], "decider")    # in shadow
        self.live("review")
        row = self.estimate(ticket_id)
        hours = self.expected("review").expected
        self.assertAlmostEqual(row["review_hours"], hours)
        self.assertGreater(hours, 1)                              # the decider said "<1h"
        self.assertEqual(row["review_source"], REPO_SOURCE)
        self.assertAlmostEqual(row["review_cost"], hours * 100)
        self.assertAlmostEqual(row["net_saving"], row["human_cost"] - row["agent_cost"] - row["review_cost"])
        self.assertEqual(row["tokens_source"], "decider guess")    # no tokens model
        shown = f"classifier v1 (this repo · {MAIN})"
        self.assertIn(shown, self.row(self.page(), ticket_id))
        ticket = self.client.get(f"/tickets/{ticket_id}", auth=("u", "p")).text
        self.assertIn(shown, ticket)

    def test_accuracy_baseline_follows_the_live_models(self):
        done = self.finished(300_000)
        for _ in range(5):
            self.finished(300_000)
        self.save()
        settings = self.app.state.settings

        def baseline_source():
            with self.app.state.pool.connection() as conn:
                engine = views.Engine(conn, settings, self.gh)
                [row] = [r for r in engine.finished if r["ticket_id"] == done]
                return engine.baseline(row).tokens_source

        self.assertEqual(baseline_source(), "history n=5 (project)")         # the ticket itself left out
        self.live()
        self.assertEqual(baseline_source(), REPO_SOURCE)

    def test_api_carries_the_raw_sources(self):
        self.save()
        self.live()
        self.save("review", project_id=None)
        self.live("review", project_id=None)
        self.scored()
        data = self.client.get("/api/v1/estimates", params={"repo": "acme/widgets"}, auth=("u", "p")).json()
        [issue] = data["issues"]
        self.assertEqual(issue["tokens"]["source"], REPO_SOURCE)
        self.assertEqual(issue["tokens"]["suggested_pct"], 90)
        self.assertEqual(issue["review_source"], "classifier v1 (pooled)")
        single = self.client.get("/api/v1/estimates", params={"repo": "acme/widgets", "ticket": issue["ticket"]},
                                 auth=("u", "p")).json()
        self.assertEqual((single["tokens"]["source"], single["review_source"]),
                         (REPO_SOURCE, "classifier v1 (pooled)"))

    def test_every_surface_gives_the_same_source(self):
        # The Estimates view, the ticket page, the API and the sync response all go through one Engine.
        views.clear_sync_cache()
        self.addCleanup(views.clear_sync_cache)
        with self.app.state.pool.connection() as conn:
            queries.set_estimates(conn, self.gh, True)
        ticket_id = self.scored()
        name = self.sql("SELECT ticket FROM tickets WHERE ticket_id = %s", ticket_id)["ticket"]

        def sources():
            view = self.source(ticket_id)
            page = self.row(self.page(), ticket_id)
            ticket = self.client.get(f"/tickets/{ticket_id}", auth=("u", "p")).text
            api = self.client.get("/api/v1/estimates", params={"repo": "acme/widgets", "ticket": name},
                                  auth=("u", "p")).json()["tokens"]["source"]
            synced = self.sync(body(str(uuid.uuid4()), sessions=[session("s5", "12")]))["estimates"]
            [est] = [e for e in synced if e["ticket"] == name]
            shown = main.source_label(view)
            self.assertIn(shown, page)
            self.assertIn(shown, ticket)
            self.assertEqual((api, est["source"]), (view, view))
            return view

        self.save(project_id=None)
        self.save()
        self.assertEqual(sources(), "decider guess")
        self.live(project_id=None)
        self.assertEqual(sources(), "classifier v1 (pooled)")
        self.live()
        self.assertEqual(sources(), REPO_SOURCE)


@unittest.skipUnless(TEST_DB, "set TEST_DATABASE_URL to run the database tests")
class ModelSettingsTest(ModelCase):
    def section(self, path):
        page = self.client.get(path, auth=("u", "p"))
        self.assertEqual(page.status_code, 200, page.text)
        return re.search(r'<section id="models">.*?</section>', page.text, re.S).group(0)

    def check(self, kind, agent_model, project_id=-1, **values):
        """Store a scope's shadow check; the GitHub project by default (project_id None: pooled)."""
        project_id = self.gh if project_id == -1 else project_id
        with self.app.state.pool.connection() as conn:
            queries.save_model_scope(conn, kind, project_id, agent_model, **values)

    def test_models_listed_on_the_project_page(self):
        # Stage 6: one group per repo × model scope, each with its shadow status per kind and its versions; the
        # retired stage 3 per-repo rows under a collapsed <details>.
        self.main_model()
        self.save()                                             # MAIN tokens v1
        self.save("review")                                     # MAIN review v1
        self.save("tokens", agent_model="gpt-5")                # gpt-5 tokens v1
        self.save("tokens", agent_model="gpt-5", error="ValueError: training needs at least two label classes")
        self.save(agent_model=None, promoted=False)             # retired per-repo rows
        self.save("review", agent_model=None)
        self.save(project_id=None)                              # pooled: only on /settings
        self.live()
        self.check("review", MAIN, n=10, error_classifier=0.2, error_baseline=0.5, win_share=0.3, live=False)
        self.check("tokens", "gpt-5", n=3, error_classifier=0.2, error_baseline=0.5, win_share=1.0, live=False)
        models = self.section(f"/projects/{self.gh}/settings")
        groups = re.findall(r'<div class="scope" data-scope="([^"]*)">(.*?)</div>\s*<!-- /scope -->', models, re.S)
        self.assertEqual([g[0] for g in groups], [MAIN, "gpt-5"])      # the main model first, then by name
        main_group, gpt = (g[1] for g in groups)
        self.assertIn("main model", main_group)
        self.assertNotIn("main model", gpt)
        self.assertEqual(len(re.findall(r"<tr data-model=", main_group)), 2)
        self.assertEqual(len(re.findall(r"<tr data-model=", gpt)), 2)
        self.assertRegex(main_group, r"tokens: live since \d{4}-\d\d-\d\d \d\d:\d\d UTC")
        self.assertIn("review: recording, not ahead of the AI estimate (errors ±22 % vs ±65 %, closer on 30 %)",
                      main_group)
        self.assertIn("tokens: recording, 3 of 10 finished tickets", gpt)
        self.assertNotIn("review:", gpt)                         # no review model in that scope
        self.assertIn("two label classes", gpt)
        self.assertIn('<span class="badge valid">current</span>', main_group)
        self.assertIn("history or AI estimate", main_group)      # source_label
        self.assertIn("held-out vs baseline, for information", models)
        retired = re.search(r"<details class=\"retired\">(.*?)</details>", models, re.S)
        self.assertIsNotNone(retired)
        self.assertIn("<summary>earlier per-repo models (no longer used)</summary>", retired.group(1))
        self.assertEqual(len(re.findall(r"<tr data-model=", retired.group(1))), 2)
        self.assertNotIn('<span class="badge valid">current</span>', retired.group(1))
        self.assertEqual(retired.group(1).count('<span class="badge none">retired</span>'), 2)
        self.assertEqual(len(re.findall(r"<tr data-model=", models)), 6)   # the pooled row isn't here
        self.assertEqual(re.findall(r"<table[^>]*>(?!\s*<caption)", models), [])
        self.assertEqual(len(re.findall(r"<caption", models)), 3)
        self.assertIn(f'action="/projects/{self.gh}/settings/retrain"', models)
        self.assertIn("no models trained yet", self.section(f"/projects/{self.other}/settings"))

    def test_project_page_without_retired_rows(self):
        self.save()
        models = self.section(f"/projects/{self.gh}/settings")
        self.assertNotIn("<details", models)
        self.assertIn("tokens: recording, no finished tickets yet", models)   # never checked yet

    def test_pooled_models_listed_on_settings(self):
        self.save(project_id=None)
        self.save("review", project_id=None)
        self.check("tokens", None, project_id=None, n=0, error_classifier=None, error_baseline=None,
                   win_share=None, live=False)
        self.check("review", None, project_id=None, n=7, error_classifier=0.2, error_baseline=0.5,
                   win_share=0.5, live=False)
        models = self.section("/settings")
        groups = re.findall(r'<div class="scope" data-scope="([^"]*)">(.*?)</div>\s*<!-- /scope -->', models, re.S)
        self.assertEqual([g[0] for g in groups], ["pooled"])
        self.assertEqual(len(re.findall(r"<tr data-model=", models)), 2)
        self.assertIn("tokens: recording, no finished tickets yet", models)
        self.assertIn("review: recording, 7 of 10 finished tickets", models)
        self.assertNotIn("<details", models)
        self.assertEqual(re.findall(r"<table[^>]*>(?!\s*<caption)", models), [])
        self.assertIn('action="/settings/retrain"', models)
        self.assertNotIn("<tr data-model=", self.section(f"/projects/{self.gh}/settings"))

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

    def scopes(self):
        """One repo × model scope (gpt-5) for the GitHub project, without finished tickets."""
        return mock.patch("app.queries.model_scopes_with_finished", return_value=[(self.gh, "gpt-5")])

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

        def slow(conn, settings, kind, project_id, agent_model=None, force=False):
            started.set()
            release.wait(10)
            return trainer.Outcome(trainer.BELOW, "done slowly", None)

        with mock.patch("app.jobs.trainer.train_due", slow), self.scopes():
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

        def fake(conn, settings, kind, project_id, agent_model=None, force=False):
            calls.append((kind, project_id, agent_model, force))
            return trainer.Outcome(trainer.ERROR if kind == "review" else trainer.TRAINED, "<b>v9</b> done", 9)

        with mock.patch("app.jobs.trainer.train_due", fake), self.scopes():
            self.retrain(self.gh)
            self.wait_outcome(self.gh)
            self.retrain(None)
            self.wait_outcome(None)
        self.assertEqual(calls, [("tokens", self.gh, "gpt-5", True), ("review", self.gh, "gpt-5", True),
                                 ("tokens", None, None, True), ("review", None, None, True)])
        self.assertIn(f"project {self.gh} · gpt-5 tokens model: &lt;b&gt;v9", self.page(self.gh))
        for scope in (self.gh, None):
            models = self.page(scope)
            self.assertIn("&lt;b&gt;v9&lt;/b&gt; done", models)
            self.assertNotIn("<b>v9</b>", models)
            self.assertIn('class="notice err"', models)    # the failed review model is shown as an error
            self.assertRegex(models, r"at \d{4}-\d\d-\d\d \d\d:\d\d UTC")

    def test_retrain_while_training_says_already_running(self):
        calls = []
        with mock.patch("app.jobs.trainer.train_due", lambda *a, **k: calls.append(a)), self.scopes(), \
                self.app.state.pool.connection() as busy:
            for scope in (self.gh, None):
                with trainer.scope_lock(busy, scope, None if scope is None else "gpt-5") as got:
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
