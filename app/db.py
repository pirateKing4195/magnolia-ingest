"""Postgres access.

The login role on Supabase bypasses row-level security, so tenant work always
switches to `mdm_app`, a role that can't. Both settings are transaction-local,
which keeps them safe behind a transaction pooler.
"""

from contextlib import contextmanager
from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import config

MIGRATIONS = Path(__file__).parent / "migrations"
_pool: ConnectionPool | None = None


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        if not config.database_url():
            raise RuntimeError("DATABASE_URL is not set")
        _pool = ConnectionPool(
            config.database_url(),
            min_size=0,
            max_size=5,
            timeout=10,
            open=True,
            check=ConnectionPool.check_connection,  # the pooler may have dropped an idle connection
            # prepare_threshold=None: a transaction pooler can't keep prepared statements.
            kwargs={"row_factory": dict_row, "prepare_threshold": None, "connect_timeout": 10},
        )
    return _pool


def close() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


@contextmanager
def tenant_tx(tenant: str):
    """A transaction that can only see one tenant's rows."""
    with pool().connection() as conn, conn.transaction():
        conn.execute("SET LOCAL ROLE mdm_app")
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant,))
        yield conn


@contextmanager
def system_tx():
    """Cross-tenant access. Only for migrations, readiness and the job queue."""
    with pool().connection() as conn, conn.transaction():
        yield conn


def migrate() -> None:
    with system_tx() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(727001)")
        conn.execute("CREATE SCHEMA IF NOT EXISTS mdm")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS mdm.schema_migrations"
            " (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r["name"] for r in conn.execute("SELECT name FROM mdm.schema_migrations")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.name not in done:
                conn.execute(path.read_text())
                conn.execute("INSERT INTO mdm.schema_migrations (name) VALUES (%s)", (path.name,))


def ready() -> bool:
    names = {p.name for p in MIGRATIONS.glob("*.sql")}
    with system_tx() as conn:
        if conn.execute("SELECT to_regclass('mdm.schema_migrations') AS t").fetchone()["t"] is None:
            return False
        return names <= {r["name"] for r in conn.execute("SELECT name FROM mdm.schema_migrations")}
