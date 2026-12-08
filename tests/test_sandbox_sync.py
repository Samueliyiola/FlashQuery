# tests/test_sandbox_sync.py
"""Ticket 6: copying the lab into the sandbox."""

import shlex
import subprocess
from dataclasses import replace

import pytest

from src.core.config import config
from src.database.connection import get_connection
from src.sandbox import sync
from src.sandbox.manager import SandboxError, get_sandbox_connection, is_marked_sandbox
from src.sandbox.sync import (
    build_sync_command,
    describe_differences,
    ensure_sandbox_ready,
    parse_host_ports,
    sandbox_is_ready,
    sync_sandbox,
    take_snapshot,
)

# ------------------------------------------------------------
# The copy command (no Docker needed)
# ------------------------------------------------------------

def test_password_never_appears_in_the_command_line():
    cmd = build_sync_command(replace(config, db_password="s3cret-pw"))
    assert not any("s3cret-pw" in part for part in cmd)
    assert "PGPASSWORD" in cmd          # passed by name; Docker reads the value from our env


def test_pipe_failures_are_not_hidden():
    """Without pipefail, a failed pg_dump would look like a successful (empty) copy."""
    cmd = build_sync_command()
    # command ends with: bash -o pipefail -c <script>
    assert cmd[-5:-1] == ["bash", "-o", "pipefail", "-c"]


def test_copy_is_all_or_nothing():
    script = build_sync_command()[-1]
    assert "--single-transaction" in script
    assert "ON_ERROR_STOP=1" in script
    assert "--clean" in script and "--if-exists" in script


def test_odd_names_cannot_inject_shell_commands():
    nasty = "testdb; rm -rf /"
    script = build_sync_command(replace(config, db_name=nasty))[-1]
    # shlex quoting keeps the whole value as ONE argument to pg_dump
    assert nasty in shlex.split(script)


def test_parse_host_ports():
    assert parse_host_ports("0.0.0.0:5433\n[::]:5433\n") == {5433}
    assert parse_host_ports("") == set()


# ------------------------------------------------------------
# Verification logic (no Docker needed)
# ------------------------------------------------------------

LAB = {
    "public.orders": (100_000, {"orders_pkey": ["id"]}),
    "public.customers": (10_000, {"customers_pkey": ["id"]}),
}


def test_identical_snapshots_have_no_differences():
    assert describe_differences(LAB, dict(LAB)) == []


def test_differences_are_all_reported():
    sandbox = {
        "public.orders": (99_999, {}),          # wrong row count AND missing index
        "public.extra": (1, {}),                # not in the lab
    }                                           # customers missing entirely
    problems = describe_differences(LAB, sandbox)
    assert "missing in sandbox: public.customers" in problems
    assert "extra in sandbox: public.extra" in problems
    assert any("100,000 rows in lab, 99,999 in sandbox" in p for p in problems)
    assert any("indexes differ" in p for p in problems)


# ------------------------------------------------------------
# Safety: refuse BEFORE running anything
# ------------------------------------------------------------

@pytest.fixture
def no_docker(monkeypatch):
    """Fail the test if anything tries to run a command."""
    def forbidden(*args, **kwargs):
        raise AssertionError(f"command should not have run: {args[0]}")
    monkeypatch.setattr(subprocess, "run", forbidden)


def test_unsafe_config_refused_before_docker_runs(no_docker):
    with pytest.raises(SandboxError, match="point at the lab"):
        sync_sandbox(replace(config, sandbox_port=config.db_port, sandbox_db=config.db_name,
                             sandbox_host=config.db_host))


def test_remote_sandbox_refused_before_docker_runs(no_docker):
    with pytest.raises(SandboxError, match="only supports a sandbox container on this machine"):
        sync_sandbox(replace(config, sandbox_host="db.example.com"))


def test_command_failure_becomes_clear_error(monkeypatch):
    def failing(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 1, stdout="", stderr="line1\nFATAL: boom")
    monkeypatch.setattr(subprocess, "run", failing)
    with pytest.raises(SandboxError, match="FATAL: boom"):
        sync._run(["docker", "version"], timeout=5)


# ------------------------------------------------------------
# Live: real copy between the two containers
# ------------------------------------------------------------

def test_wrong_container_is_refused(both_dbs):
    """SANDBOX_CONTAINER naming the LAB container must never receive the dump."""
    with pytest.raises(SandboxError, match="Refusing to copy data"):
        sync_sandbox(replace(config, sandbox_container="pg_optimizer_lab"))


def test_sync_copies_the_lab_exactly(both_dbs):
    result = sync_sandbox()

    with get_connection() as lab_conn:
        lab = take_snapshot(lab_conn)
    with get_sandbox_connection() as sb_conn:
        sandbox = take_snapshot(sb_conn)
        marked = is_marked_sandbox(sb_conn)
        with sb_conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_stats WHERE tablename = 'orders'")
            stats_rows = cur.fetchone()[0]

    assert describe_differences(lab, sandbox) == []
    assert result.tables == {table: rows for table, (rows, _) in lab.items()}
    assert result.index_count == sum(len(idx) for _, idx in lab.values())
    assert marked                     # labelled only after verification
    assert stats_rows > 0             # ANALYZE ran (pg_dump doesn't copy statistics)


def test_ensure_ready_skips_when_already_synced(both_dbs):
    ensure_sandbox_ready()            # make sure it's ready
    assert ensure_sandbox_ready() is None


def test_ensure_ready_recopies_a_wiped_sandbox(both_dbs):
    """Simulates a container restart (RAM disk wiped): next run re-copies."""
    with get_sandbox_connection() as conn, conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS orders, customers CASCADE")
    assert not sandbox_is_ready()

    result = ensure_sandbox_ready()

    assert result is not None
    assert result.tables["public.orders"] > 0
    assert sandbox_is_ready()
