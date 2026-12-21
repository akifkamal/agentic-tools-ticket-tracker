"""Settings tests: environment parsing (no database needed)."""
import functools
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dotenv

from app.config import Settings, key_hash, key_id, new_api_key, parse_token_buckets


class SettingsTest(unittest.TestCase):
    def setUp(self):
        # from_env() loads server/.env; the tests set the whole environment themselves.
        patcher = mock.patch("app.config.load_dotenv")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_dotenv_file(self):
        """Values from a .env file are read, and the real environment wins over them."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("DECIDER_URL=http://from-file\nLOG_LEVEL=debug\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"LOG_LEVEL": "warning"}, clear=True), \
                    mock.patch("app.config.load_dotenv", functools.partial(dotenv.load_dotenv, path)):
                s = Settings.from_env()
        self.assertEqual(s.decider_url, "http://from-file")
        self.assertEqual(s.log_level, "WARNING")

    def test_scoring_defaults(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            s = Settings.from_env()
        self.assertIsNone(s.decider_url)
        self.assertIsNone(s.decider_model)
        self.assertIsNone(s.secret_key)
        self.assertEqual(s.score_interval, 86400)
        self.assertEqual(s.score_retry, 300)
        self.assertEqual(s.score_max_issues, 100)
        self.assertEqual(s.score_max_repo_mb, 500)
        self.assertEqual(s.score_data_dir, "/data/repos")
        self.assertEqual(s.codegraph_bin, "codegraph")
        self.assertEqual(s.agent_token_buckets, [200_000, 1_000_000, 3_000_000, 10_000_000])
        self.assertEqual(s.log_level, "INFO")

    def test_log_level_from_env(self):
        with mock.patch.dict(os.environ, {"LOG_LEVEL": "warning"}, clear=True):
            self.assertEqual(Settings.from_env().log_level, "WARNING")

    def test_scoring_from_env(self):
        env = {"DECIDER_URL": "http://decider:8080", "DECIDER_MODEL": "strands-decider-2B",
               "SCORE_INTERVAL_SECONDS": "0", "SCORE_RETRY_SECONDS": "30", "SCORE_MAX_ISSUES": "5",
               "SCORE_MAX_REPO_MB": "50",
               "SCORE_DATA_DIR": "/tmp/repos", "SECRET_KEY": "s3cret", "CODEGRAPH_BIN": "/opt/cg",
               "AGENT_TOKEN_BUCKETS": "100K, 1.5M,20M"}
        with mock.patch.dict(os.environ, env, clear=True):
            s = Settings.from_env()
        self.assertEqual((s.decider_url, s.decider_model), ("http://decider:8080", "strands-decider-2B"))
        self.assertEqual((s.score_interval, s.score_max_issues, s.score_max_repo_mb), (0, 5, 50))
        self.assertEqual(s.score_retry, 30)
        self.assertEqual((s.score_data_dir, s.secret_key, s.codegraph_bin), ("/tmp/repos", "s3cret", "/opt/cg"))
        self.assertEqual(s.agent_token_buckets, [100_000, 1_500_000, 20_000_000])

    def test_default_usd_per_mtok(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(Settings.from_env().default_usd_per_mtok, 3.0)
        with mock.patch.dict(os.environ, {"DEFAULT_USD_PER_MTOK": "4.25"}, clear=True):
            self.assertEqual(Settings.from_env().default_usd_per_mtok, 4.25)
        for bad in ("0", "-1", "abc", "nan", "inf"):
            with mock.patch.dict(os.environ, {"DEFAULT_USD_PER_MTOK": bad}, clear=True):
                with self.assertRaises(ValueError, msg=bad):
                    Settings.from_env()

    def test_training_settings(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            s = Settings.from_env()
        self.assertEqual((s.train_min_tickets, s.train_every, s.train_check_seconds), (50, 20, 3600))
        env = {"TRAIN_MIN_TICKETS": "30", "TRAIN_EVERY": "5", "TRAIN_CHECK_SECONDS": "0"}
        with mock.patch.dict(os.environ, env, clear=True):
            s = Settings.from_env()
        self.assertEqual((s.train_min_tickets, s.train_every, s.train_check_seconds), (30, 5, 0))

    def test_shadow_settings(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            s = Settings.from_env()
        self.assertEqual((s.shadow_window, s.shadow_win_share), (10, 0.6))
        with mock.patch.dict(os.environ, {"SHADOW_WINDOW": "20", "SHADOW_WIN_SHARE": "0.75"}, clear=True):
            s = Settings.from_env()
        self.assertEqual((s.shadow_window, s.shadow_win_share), (20, 0.75))
        with mock.patch.dict(os.environ, {"SHADOW_WINDOW": "1", "SHADOW_WIN_SHARE": "1"}, clear=True):
            self.assertEqual(Settings.from_env().shadow_window, 1)
        for bad in ("0", "-3", "2.5", "abc"):
            with mock.patch.dict(os.environ, {"SHADOW_WINDOW": bad}, clear=True):
                with self.assertRaisesRegex(ValueError, "SHADOW_WINDOW", msg=bad):
                    Settings.from_env()
        for bad in ("0", "1.5", "-0.1", "abc"):
            with mock.patch.dict(os.environ, {"SHADOW_WIN_SHARE": bad}, clear=True):
                with self.assertRaises(ValueError, msg=bad):
                    Settings.from_env()

    def test_token_buckets_must_increase(self):
        self.assertEqual(parse_token_buckets("500,2k"), [500, 2000])
        for bad in ("1M,200K", "1M,1M", "abc", ","):
            with self.assertRaises(ValueError, msg=bad):
                parse_token_buckets(bad)


    def test_broker_url(self):
        for env in ({}, {"CELERY_BROKER_URL": ""}):
            with mock.patch.dict(os.environ, env, clear=True):
                s = Settings.from_env()
            self.assertIsNone(s.broker_url)
            self.assertFalse(s.worker_mode)
        with mock.patch.dict(os.environ, {"CELERY_BROKER_URL": "redis://redis:6379/0"}, clear=True):
            s = Settings.from_env()
        self.assertEqual(s.broker_url, "redis://redis:6379/0")
        self.assertTrue(s.worker_mode)


class ApiKeyTest(unittest.TestCase):
    def test_key_hash_is_the_full_sha256(self):
        self.assertEqual(key_hash("tt_abc"), hashlib.sha256(b"tt_abc").hexdigest())
        self.assertEqual(len(key_hash("tt_abc")), 64)
        self.assertTrue(key_hash("tt_abc").startswith(key_id("tt_abc")))

    def test_new_api_key(self):
        a, b = new_api_key(), new_api_key()
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith("tt_"))
        self.assertGreaterEqual(len(a), 3 + 43)    # 32 random bytes, urlsafe base64
        self.assertRegex(a, r"^tt_[A-Za-z0-9_-]+$")


if __name__ == "__main__":
    unittest.main()
