# tests/conftest.py
"""Shared pytest fixtures."""

import os

import pytest

from src.database.connection import get_connection

# In CI the database MUST be there: a missing DB should fail the run, not
# quietly skip the most important tests and still show green.
REQUIRE_DB = os.getenv("FLASHQUERY_REQUIRE_DB") == "1"


@pytest.fixture(scope="session")
def db_available():
    """Check ONCE per test session whether the lab database is reachable.

    Without this, every DB test would wait for its own connection timeout
    when Docker is off (10 tests x ~10s = a very slow test run).
    Returns None if available, otherwise the reason it isn't.
    """
    try:
        with get_connection():
            return None
    except Exception as e:
        return str(e).strip().splitlines()[0]


@pytest.fixture
def db_conn(db_available):
    """A live connection to the lab database.

    Locally: tests using this are SKIPPED when the DB isn't running, so the
    unit tests still pass without Docker (start it: docker compose up -d).
    In CI (FLASHQUERY_REQUIRE_DB=1): they FAIL instead.
    """
    if db_available is not None:
        message = f"Lab database not available: {db_available}"
        if REQUIRE_DB:
            pytest.fail(message)
        pytest.skip(message)

    ctx = get_connection()
    conn = ctx.__enter__()
    try:
        yield conn
    finally:
        # Roll back so integration tests never leave changes behind
        conn.rollback()
        ctx.__exit__(None, None, None)
