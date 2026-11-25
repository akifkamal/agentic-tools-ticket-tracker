"""Postgres connection pool and schema setup."""
from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from typing import Iterator

import psycopg
from psycopg import pq
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

SCHEMA = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")
SCHEMA_LOCK = 0x7454_5363      # transaction advisory lock around applying SCHEMA (trainer.TRAIN_LOCK is 0x7454_7261,
                               # jobs.JOB_LOCK 0x7454_4a62)

log = logging.getLogger("ticket_tracker.db")


def make_pool(database_url: str) -> ConnectionPool:
    """Sessions run in UTC (so dates cast from timestamps are UTC days); `options` already in the URL are kept."""
    options = f"{conninfo_to_dict(database_url).get('options') or ''} -c timezone=UTC".strip()
    return ConnectionPool(make_conninfo(database_url, options=options), kwargs={"row_factory": dict_row},
                          min_size=1, max_size=10, open=False)


def init_schema(pool: ConnectionPool) -> None:
    """Apply SCHEMA in one transaction, serialised by an advisory lock: the API and the workers start together, and
       concurrent `CREATE ... IF NOT EXISTS` on an empty database can still collide."""
    with pool.connection() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))
        conn.execute(SCHEMA)


@contextlib.contextmanager
def advisory_lock(conn: psycopg.Connection, key: tuple[int, int], what: str) -> Iterator[bool]:
    """Try to take a session-level advisory lock (two-key form) on `conn`, so it spans the commits in between and
       works across processes. Yields whether it was taken (never waits); released on exit. A connection that breaks
       meanwhile loses the lock with its session. `what` names the lock in the log."""
    got = conn.execute("SELECT pg_try_advisory_lock(%s, %s) AS got", key).fetchone()["got"]
    try:
        yield got
    finally:
        if got:
            try:
                if conn.info.transaction_status == pq.TransactionStatus.INERROR:
                    conn.rollback()
                conn.execute("SELECT pg_advisory_unlock(%s, %s)", key)
            except Exception:
                log.exception("releasing %s failed", what)
