import contextlib
import logging
from unittest import mock


def drop_app_log_handler() -> None:
    """Undoes `create_app`'s logging setup, so later tests don't print the app's log lines."""
    logger = logging.getLogger("ticket_tracker")
    for handler in [h for h in logger.handlers if getattr(h, "ticket_tracker", False)]:
        logger.removeHandler(handler)
    logger.setLevel(logging.NOTSET)


@contextlib.contextmanager
def no_job_lock():
    """Patches out the background loops' job lock (`jobs.pass_lock`), for loop tests without a database."""
    @contextlib.contextmanager
    def taken(pool, name):
        yield True

    with mock.patch("app.jobs.pass_lock", taken):
        yield
