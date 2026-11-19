"""Postgres connection pool and schema setup."""
from __future__ import annotations

from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

SCHEMA = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")


def make_pool(database_url: str) -> ConnectionPool:
    return ConnectionPool(database_url, kwargs={"row_factory": dict_row}, min_size=1, max_size=10, open=False)


def init_schema(pool: ConnectionPool) -> None:
    with pool.connection() as conn:
        conn.execute(SCHEMA)
