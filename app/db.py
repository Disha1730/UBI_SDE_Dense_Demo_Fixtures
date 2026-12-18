from contextlib import contextmanager
from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import config

_pool: ConnectionPool | None = None


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(
            config.DATABASE_URL, min_size=1, max_size=10, open=True,
            check=ConnectionPool.check_connection,  # Neon closes idle connections
            # no server-side prepared statements: safe behind a transaction-mode pooler (Neon)
            kwargs={"row_factory": dict_row, "prepare_threshold": None},
        )
    return _pool


@contextmanager
def tx():
    """One transaction: commits on success, rolls back on any exception."""
    with pool().connection() as conn:
        with conn.transaction():
            yield conn


def one(sql: str, *args):
    with tx() as conn:
        return conn.execute(sql, args).fetchone()


def many(sql: str, *args):
    with tx() as conn:
        return conn.execute(sql, args).fetchall()


def run(sql: str, *args) -> int:
    with tx() as conn:
        return conn.execute(sql, args).rowcount


def init_schema() -> None:
    sql = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")
    with tx() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(727001)")
        conn.execute(sql)


def close() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None
