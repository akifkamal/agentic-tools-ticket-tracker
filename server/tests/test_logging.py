"""Logging setup tests: `create_app` sends the app's own loggers to stderr (no database needed)."""
import io
import logging
import unittest
from unittest import mock

from app import scorer, validator
from app.config import Settings
from app.main import create_app
from app.providers import Registry
from tests import drop_app_log_handler


class LoggingTest(unittest.TestCase):
    def setUp(self):
        drop_app_log_handler()
        self.addCleanup(drop_app_log_handler)
        self.stderr = io.StringIO()
        patcher = mock.patch("sys.stderr", self.stderr)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = logging.getLogger()
        self.root_state = (self.root.level, list(self.root.handlers))
        self.uvicorn_handlers = list(logging.getLogger("uvicorn").handlers)

    def app_handlers(self):
        return [h for h in logging.getLogger("ticket_tracker").handlers if getattr(h, "ticket_tracker", False)]

    def test_scorer_info_reaches_stderr(self):
        create_app(Settings(), Registry([]))
        scorer.log.info("scoring pass: %s", {"scored": 1})
        validator.log.debug("not shown at INFO")
        line = self.stderr.getvalue()
        self.assertIn("INFO ticket_tracker.scorer: scoring pass: {'scored': 1}", line)
        self.assertRegex(line, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")
        self.assertNotIn("not shown", line)
        # Neither the root logger nor uvicorn's are touched.
        self.assertEqual((self.root.level, self.root.handlers), self.root_state)
        self.assertEqual(logging.getLogger("uvicorn").handlers, self.uvicorn_handlers)

    def test_one_handler_however_often_the_app_is_created(self):
        create_app(Settings(), Registry([]))
        create_app(Settings(), Registry([]))
        self.assertEqual(len(self.app_handlers()), 1)
        scorer.log.info("once")
        self.assertEqual(self.stderr.getvalue().count("once"), 1)

    def test_log_level_warning_hides_info(self):
        create_app(Settings(log_level="WARNING"), Registry([]))
        scorer.log.info("routine")
        scorer.log.warning("decider not ready")
        self.assertNotIn("routine", self.stderr.getvalue())
        self.assertIn("WARNING ticket_tracker.scorer: decider not ready", self.stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
