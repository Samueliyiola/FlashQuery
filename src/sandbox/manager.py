# src/sandbox/manager.py
"""Connect to the sandbox database, safely.

The sandbox is the ONLY database where FlashQuery runs suggested SQL
(CREATE INDEX, ANALYZE, ...). Pointing it at the lab, or at production,
by mistake would mean changing a real database. So there are two
independent safety layers:

  1. Config check (before connecting)
     Refuse if the sandbox settings are empty or point at the same
     host/port/database as the lab.

  2. Marker check (after connecting)
     The real sandbox database carries a label (a database comment).
     Before running any suggested SQL, callers must confirm the label is
     there with require_marked_sandbox(). This proves "I am the sandbox"
     instead of just "the config looks different" (which is fooled when
     two hostnames point at the same machine).
"""

from contextlib import contextmanager
from typing import Iterator

from psycopg import Connection, sql

from src.core.config import Config, config
from src.database.connection import get_connection

# Stored as the sandbox database's comment. Written only by mark_sandbox().
SANDBOX_MARKER = "flashquery-sandbox"

# Hostnames that all mean "this machine"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class SandboxError(RuntimeError):
    """The sandbox is misconfigured, unreachable, or not verifiably a sandbox."""


# ============================================================
# LAYER 1: CONFIG CHECK
# ============================================================

def _normalize_host(host: str) -> str:
    host = (host or "").strip().lower()
    return "localhost" if host in _LOCAL_HOSTS else host


def assert_sandbox_config_is_safe(cfg: Config = config) -> None:
    """Refuse sandbox settings that could end up touching the lab.

    Raises:
        SandboxError -- with a message saying which setting to fix.
    """
    # Empty values are dangerous, not just invalid: get_connection() falls
    # back to the LAB value for any empty argument (`host or config.db_host`).
    required = {
        "SANDBOX_HOST": cfg.sandbox_host,
        "SANDBOX_PORT": cfg.sandbox_port,
        "SANDBOX_DB": cfg.sandbox_db,
        "SANDBOX_USER": cfg.sandbox_user,
        "SANDBOX_PASSWORD": cfg.sandbox_password,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise SandboxError(
            f"Sandbox settings missing: {', '.join(missing)}. "
            "Set them in .env (see .env.example)."
        )

    lab = (_normalize_host(cfg.db_host), int(cfg.db_port), cfg.db_name)
    sandbox = (_normalize_host(cfg.sandbox_host), int(cfg.sandbox_port), cfg.sandbox_db)
    if lab == sandbox:
        raise SandboxError(
            f"Sandbox settings point at the lab database "
            f"({cfg.db_host}:{cfg.db_port}/{cfg.db_name}). Refusing: FlashQuery would "
            "create indexes on it. Point SANDBOX_* at the sandbox container (port 5433)."
        )


@contextmanager
def get_sandbox_connection(cfg: Config = config) -> Iterator[Connection]:
    """Open a connection to the sandbox (config check first).

    Note: this does NOT check the marker, so it can be used for setup
    (copying data, marking). Anything that runs suggested SQL must call
    require_marked_sandbox(conn) first.
    """
    assert_sandbox_config_is_safe(cfg)
    with get_connection(
        host=cfg.sandbox_host,
        port=cfg.sandbox_port,
        dbname=cfg.sandbox_db,
        user=cfg.sandbox_user,
        password=cfg.sandbox_password,
    ) as conn:
        yield conn


# ============================================================
# LAYER 2: MARKER CHECK
# ============================================================

_READ_MARKER_SQL = """
SELECT shobj_description(d.oid, 'pg_database')
FROM pg_database d
WHERE d.datname = current_database()
"""


def is_marked_sandbox(conn: Connection) -> bool:
    """True if the database `conn` points at carries the sandbox label."""
    with conn.cursor() as cur:
        cur.execute(_READ_MARKER_SQL)
        row = cur.fetchone()
    return bool(row) and row[0] == SANDBOX_MARKER


def require_marked_sandbox(conn: Connection) -> None:
    """Call before running ANY suggested SQL. Raises unless this is the sandbox."""
    if not is_marked_sandbox(conn):
        raise SandboxError(
            "Connected database is not labelled as a FlashQuery sandbox. "
            "Refusing to run suggested SQL on it. Prepare the sandbox first."
        )


def _set_sandbox_comment(cfg: Config, comment: "str | None") -> None:
    """Set (or clear, with None) the sandbox database's comment."""
    with get_sandbox_connection(cfg) as conn, conn.cursor() as cur:
        # COMMENT ON DATABASE needs the name as an identifier, not a parameter
        cur.execute(
            sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                sql.Identifier(cfg.sandbox_db),
                sql.Literal(comment) if comment is not None else sql.SQL("NULL"),
            )
        )


def mark_sandbox(cfg: Config = config) -> None:
    """Label the sandbox database. Only ever reaches it via the guarded connection.

    The sync (src/sandbox/sync.py) applies the label only after a verified
    copy, so "labelled" means "this is the sandbox AND it holds a good copy".
    """
    _set_sandbox_comment(cfg, SANDBOX_MARKER)


def unmark_sandbox(cfg: Config = config) -> None:
    """Remove the label. Called at the start of a sync: until the new copy is
    verified, the sandbox must not be used for validation."""
    _set_sandbox_comment(cfg, None)


# ============================================================
# HEALTH CHECK
# ============================================================

def check_sandbox(cfg: Config = config) -> dict:
    """Report whether the sandbox is configured, reachable and labelled.

    Never raises; returns e.g.
        {"ok": True, "version": "PostgreSQL 16...", "marked": True}
        {"ok": False, "error": "..."}
    """
    try:
        with get_sandbox_connection(cfg) as conn, conn.cursor() as cur:
            cur.execute("SELECT version()")
            version = cur.fetchone()[0]
            marked = is_marked_sandbox(conn)
        return {"ok": True, "version": version, "marked": marked}
    except Exception as e:
        return {"ok": False, "error": str(e).strip().splitlines()[0]}
