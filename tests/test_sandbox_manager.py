# tests/test_sandbox_manager.py
"""Ticket 5: sandbox connection and safety guards."""

from dataclasses import replace

import pytest

from src.core.config import config
from src.sandbox.manager import (
    SandboxError,
    assert_sandbox_config_is_safe,
    check_sandbox,
    get_sandbox_connection,
    is_marked_sandbox,
    mark_sandbox,
    require_marked_sandbox,
)

# A known-good baseline: lab on 5432, sandbox on 5433 (like docker-compose)
SAFE = replace(
    config,
    db_host="localhost", db_port=5432, db_name="testdb",
    sandbox_host="localhost", sandbox_port=5433, sandbox_db="sandboxdb",
    sandbox_user="postgres", sandbox_password="postgres",
)


# ------------------------------------------------------------
# Layer 1: config check (no database needed)
# ------------------------------------------------------------

def test_separate_sandbox_config_is_accepted():
    assert_sandbox_config_is_safe(SAFE)  # does not raise


def test_sandbox_pointing_at_lab_is_refused():
    cfg = replace(SAFE, sandbox_port=5432, sandbox_db="testdb")
    with pytest.raises(SandboxError, match="point at the lab"):
        assert_sandbox_config_is_safe(cfg)


def test_localhost_aliases_are_treated_as_the_same_machine():
    """127.0.0.1 and localhost are the same server: must still be refused."""
    cfg = replace(SAFE, sandbox_host="127.0.0.1", sandbox_port=5432, sandbox_db="testdb")
    with pytest.raises(SandboxError, match="point at the lab"):
        assert_sandbox_config_is_safe(cfg)


@pytest.mark.parametrize("field", ["sandbox_host", "sandbox_db", "sandbox_user", "sandbox_password"])
def test_empty_sandbox_setting_is_refused(field):
    """Empty values would make get_connection() silently fall back to the LAB's value."""
    with pytest.raises(SandboxError, match="missing"):
        assert_sandbox_config_is_safe(replace(SAFE, **{field: ""}))


def test_guarded_connection_refuses_before_connecting():
    cfg = replace(SAFE, sandbox_port=5432, sandbox_db="testdb")
    with pytest.raises(SandboxError):
        with get_sandbox_connection(cfg):
            pass


def test_check_sandbox_reports_config_errors_without_raising():
    status = check_sandbox(replace(SAFE, sandbox_password=""))
    assert status["ok"] is False
    assert "SANDBOX_PASSWORD" in status["error"]


# ------------------------------------------------------------
# Layer 2: marker check (live databases)
# ------------------------------------------------------------

def test_sandbox_is_reachable(sandbox_conn):
    status = check_sandbox()
    assert status["ok"] is True, status
    assert "PostgreSQL 16" in status["version"]


def test_marking_labels_the_sandbox(sandbox_conn):
    mark_sandbox()
    assert is_marked_sandbox(sandbox_conn)
    require_marked_sandbox(sandbox_conn)  # does not raise


def test_lab_is_never_labelled_as_sandbox(db_conn):
    assert not is_marked_sandbox(db_conn)
    with pytest.raises(SandboxError, match="not labelled"):
        require_marked_sandbox(db_conn)
