"""Connections that carry a tenant. Row-level security reads `app.tenant_id`; unset means no rows."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


def _reset(conn: psycopg.Connection) -> None:
    # Runs on every return to the pool. If it fails, the pool discards the connection.
    conn.execute("SELECT pg_advisory_unlock_all()")
    conn.execute("RESET app.tenant_id")


def make_pool(dsn: str, max_size: int = 10) -> ConnectionPool:
    return ConnectionPool(
        dsn, min_size=1, max_size=max_size, reset=_reset, open=True,
        kwargs={"autocommit": True, "row_factory": dict_row},
    )


@contextmanager
def tenant_tx(pool: ConnectionPool, tenant: str) -> Iterator[psycopg.Connection]:
    """One transaction for one tenant. The setting ends with the transaction."""
    with pool.connection() as conn, conn.transaction():
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant,))
        yield conn


@contextmanager
def tenant_session(pool: ConnectionPool, tenant: str) -> Iterator[psycopg.Connection]:
    """An autocommit session for one tenant, so each workflow step commits by itself."""
    with pool.connection() as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, false)", (tenant,))
        yield conn


def migrate(owner_dsn: str, app_password: str, worker_password: str, schema: Path) -> None:
    with psycopg.connect(owner_dsn, autocommit=True, row_factory=dict_row) as conn:
        for role, password in (("coverforge_app", app_password), ("coverforge_worker", worker_password)):
            exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
            verb = "ALTER" if exists else "CREATE"
            conn.execute(
                sql.SQL(verb + " ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)
                )
            )
        if conn.execute("SELECT to_regclass('public.tenants') AS t").fetchone()["t"]:
            return
        PostgresSaver(conn).setup()
        with conn.transaction():
            conn.execute(schema.read_text())
