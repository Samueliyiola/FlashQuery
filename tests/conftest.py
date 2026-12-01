# tests/conftest.py
"""Shared pytest fixtures."""

import pytest

from src.database.connection import get_connection


@pytest.fixture
def db_conn():
    """A live connection to the lab database.

    Tests using this fixture are SKIPPED (not failed) when the database is
    not running, so the unit tests still pass without Docker.
    Start it with: docker compose up -d
    """
    try:
        ctx = get_connection()
        conn = ctx.__enter__()
    except Exception as e:
        pytest.skip(f"Lab database not available: {e}")

    try:
        yield conn
    finally:
        # Roll back so integration tests never leave changes behind
        conn.rollback()
        ctx.__exit__(None, None, None)
