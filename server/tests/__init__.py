import logging


def drop_app_log_handler() -> None:
    """Undoes `create_app`'s logging setup, so later tests don't print the app's log lines."""
    logger = logging.getLogger("ticket_tracker")
    for handler in [h for h in logger.handlers if getattr(h, "ticket_tracker", False)]:
        logger.removeHandler(handler)
    logger.setLevel(logging.NOTSET)
