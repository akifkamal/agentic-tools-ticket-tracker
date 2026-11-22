"""Postgres connection pool and schema setup."""
from __future__ import annotations

from pathlib import Path

from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

SCHEMA = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")


def make_pool(database_url: str) -> ConnectionPool:
    """Sessions run in UTC (so dates cast from timestamps are UTC days); `options` already in the URL are kept."""
    options = f"{conninfo_to_dict(database_url).get('options') or ''} -c timezone=UTC".strip()
    return ConnectionPool(make_conninfo(database_url, options=options), kwargs={"row_factory": dict_row},
                          min_size=1, max_size=10, open=False)


def init_schema(pool: ConnectionPool) -> None:
    with pool.connection() as conn:
        conn.execute(SCHEMA)
