# tests/conftest.py
"""Shared pytest fixtures."""

import os

import pytest

from src.database.connection import get_connection
from src.sandbox.manager import get_sandbox_connection
from src.sandbox.sync import ensure_sandbox_ready

# In CI the databases MUST be there: a missing DB should fail the run, not
# quietly skip the most important tests and still show green.
REQUIRE_DB = os.getenv("FLASHQUERY_REQUIRE_DB") == "1"


def _reachable(connect) -> "str | None":
    """Try one connection. None if it works, otherwise the reason it didn't."""
    try:
        with connect():
            return None
    except Exception as e:
        return str(e).strip().splitlines()[0]


def _require(unavailable_reason, name):
    """Skip (locally) or fail (CI) if a database is down."""
    if unavailable_reason is not None:
        message = f"{name} database not available: {unavailable_reason}"
        if REQUIRE_DB:
            pytest.fail(message)
        pytest.skip(message)


def _live_connection(connect, unavailable_reason, name):
    """Yield a connection, or skip (locally) / fail (CI) if the DB is down."""
    _require(unavailable_reason, name)

    ctx = connect()
    conn = ctx.__enter__()
    try:
        yield conn
    finally:
        # Roll back so tests never leave changes behind
        conn.rollback()
        ctx.__exit__(None, None, None)


# Each database is checked ONCE per test session. Without this, every test
# would wait for its own connection timeout when Docker is off.

@pytest.fixture(scope="session")
def db_available():
    return _reachable(get_connection)


@pytest.fixture(scope="session")
def sandbox_available():
    return _reachable(get_sandbox_connection)


@pytest.fixture
def db_conn(db_available):
    """A live connection to the lab database (start it: docker compose up -d)."""
    yield from _live_connection(get_connection, db_available, "Lab")


@pytest.fixture
def sandbox_conn(sandbox_available):
    """A live connection to the sandbox database (start it: docker compose up -d)."""
    yield from _live_connection(get_sandbox_connection, sandbox_available, "Sandbox")


@pytest.fixture
def both_dbs(db_available, sandbox_available):
    """Require lab AND sandbox, WITHOUT holding a connection open.

    For tests that run a sync: the sync drops and recreates sandbox tables,
    and an open connection holding a lock on them would make it wait forever.
    """
    _require(db_available, "Lab")
    _require(sandbox_available, "Sandbox")


@pytest.fixture
def ready_sandbox(both_dbs):
    """Sandbox holding a verified copy of the lab (copies it if needed)."""
    ensure_sandbox_ready()
