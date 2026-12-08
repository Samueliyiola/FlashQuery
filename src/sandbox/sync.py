# src/sandbox/sync.py
"""Copy the lab database into the sandbox.

Benchmarks are only meaningful if the sandbox holds the same tables, data
and indexes as the lab. This module makes that copy and proves it worked:

    1. Safety checks   config is safe, sandbox is local, and the target
                       container really is the one serving the sandbox port
    2. Remove label    the sandbox is "not ready" until the copy is verified
    3. Copy            pg_dump (lab) | psql (sandbox), inside the sandbox container
    4. ANALYZE         pg_dump copies data but NOT planner statistics
    5. Verify          same tables, exact row counts and indexes as the lab
    6. Label           only now is the sandbox marked as ready

Why inside the container: pg_dump and psql already exist there (no tools
needed on Windows), and the container reaches the lab directly over the
shared Docker network.

Limitation: copying everything works for the lab (100k rows, ~1 s). It
does not scale to very large databases; see the HypoPG pre-check (Ticket 10).
"""

import os
import shlex
import subprocess
import time
from typing import Dict, List, Set, Tuple

from psycopg import Connection, sql

from src.core.config import Config, config
from src.core.models import SyncResult
from src.database.connection import get_connection
from src.database.schema_inspector import inspect_table
from src.sandbox.manager import (
    SandboxError,
    _normalize_host,
    assert_sandbox_config_is_safe,
    get_sandbox_connection,
    is_marked_sandbox,
    mark_sandbox,
    unmark_sandbox,
)

SYNC_TIMEOUT_S = 600      # generous: the lab copy takes ~1-2 s
DOCKER_TIMEOUT_S = 30     # for quick docker queries (e.g. `docker port`)


# ============================================================
# RUNNING DOCKER COMMANDS
# ============================================================

def _run(cmd: List[str], timeout: int, env: "Dict[str, str] | None" = None) -> str:
    """Run a command, return stdout. Any failure becomes a clear SandboxError."""
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            env={**os.environ, **(env or {})},
        )
    except FileNotFoundError:
        raise SandboxError(
            "The `docker` command was not found. Sandbox sync needs Docker "
            "(is Docker Desktop installed and running?)."
        ) from None
    except subprocess.TimeoutExpired:
        raise SandboxError(f"Command timed out after {timeout}s: {cmd[0]} {cmd[1]}") from None

    if result.returncode != 0:
        # The last few lines of stderr hold the actual error message
        tail = "\n".join(result.stderr.strip().splitlines()[-5:])
        raise SandboxError(f"Sandbox sync failed (exit {result.returncode}):\n{tail}")
    return result.stdout


# ============================================================
# STEP 1: SAFETY CHECKS
# ============================================================

def parse_host_ports(docker_port_output: str) -> Set[int]:
    """Parse `docker port <container> 5432/tcp` output into host ports.

    Example output:   0.0.0.0:5433
                      [::]:5433          ->  {5433}
    """
    ports = set()
    for line in docker_port_output.splitlines():
        line = line.strip()
        if ":" in line:
            ports.add(int(line.rsplit(":", 1)[1]))
    return ports


def assert_container_is_sandbox(cfg: Config = config) -> None:
    """Refuse unless SANDBOX_CONTAINER is the container serving SANDBOX_PORT.

    The copy runs inside a container chosen BY NAME, a path the connection
    guards in manager.py never see. If SANDBOX_CONTAINER named the lab
    container by mistake, we would load the dump into the lab. Asking Docker
    which port the container is published on ties the name back to the
    sandbox connection that the other guards already checked.
    """
    output = _run(
        ["docker", "port", cfg.sandbox_container, "5432/tcp"], timeout=DOCKER_TIMEOUT_S
    )
    ports = parse_host_ports(output)
    if cfg.sandbox_port not in ports:
        raise SandboxError(
            f"Container '{cfg.sandbox_container}' is published on port(s) "
            f"{sorted(ports) or 'none'}, not the sandbox port {cfg.sandbox_port}. "
            "Refusing to copy data into it: check SANDBOX_CONTAINER."
        )


def _assert_sync_is_safe(cfg: Config) -> None:
    assert_sandbox_config_is_safe(cfg)          # manager.py layer 1
    if _normalize_host(cfg.sandbox_host) != "localhost":
        raise SandboxError(
            "Sandbox sync only supports a sandbox container on this machine "
            f"(SANDBOX_HOST is '{cfg.sandbox_host}')."
        )
    assert_container_is_sandbox(cfg)            # the container really is the sandbox


# ============================================================
# STEP 3: THE COPY COMMAND
# ============================================================

def build_sync_command(cfg: Config = config) -> List[str]:
    """Build the `docker exec` command that copies lab -> sandbox.

    Runs inside the sandbox container:
        pg_dump  -h postgres-lab ... | psql ... sandboxdb

    Details that matter:
    - `bash -o pipefail`: in a plain pipe, only psql's exit code counts. If
      pg_dump failed (e.g. wrong password), psql would get empty input and
      "succeed". pipefail makes any failing stage fail the whole command.
    - `--clean --if-exists`: drop old copies first, so re-syncing is safe.
      A dump never includes the database comment, so this can't touch the label.
    - `--no-owner --no-privileges`: don't depend on lab roles/grants.
    - `--single-transaction` + `ON_ERROR_STOP`: all or nothing. A failure
      half-way rolls back, never leaving a half-loaded sandbox.
    - The password is passed as `-e PGPASSWORD` WITHOUT a value: Docker reads
      it from our environment, so it never appears in the command line
      (visible in process lists).
    - shlex.join quotes every value, so odd names can't inject shell commands.
    """
    dump = [
        "pg_dump",
        "-h", cfg.lab_host_for_sandbox,
        "-p", str(cfg.lab_port_for_sandbox),
        "-U", cfg.db_user,
        "-d", cfg.db_name,
        "--clean", "--if-exists", "--no-owner", "--no-privileges",
    ]
    load = [
        "psql", "-q",
        "-v", "ON_ERROR_STOP=1",
        "--single-transaction",
        "-U", cfg.sandbox_user,
        "-d", cfg.sandbox_db,
    ]
    # psql's own output (e.g. setval results) is noise: send it to /dev/null,
    # but keep stderr so real errors reach us.
    script = f"{shlex.join(dump)} | {shlex.join(load)} > /dev/null"

    return [
        "docker", "exec",
        "-e", "PGPASSWORD",                                  # value comes from our env
        "-e", "PGOPTIONS=-c client_min_messages=warning",    # hide harmless NOTICEs
        cfg.sandbox_container,
        "bash", "-o", "pipefail", "-c", script,
    ]


# ============================================================
# STEP 5: VERIFICATION
# ============================================================

_USER_TABLES_SQL = """
SELECT schemaname, tablename
FROM pg_tables
WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
ORDER BY schemaname, tablename
"""

# table -> (exact row count, {index name: [columns]})
Snapshot = Dict[str, Tuple[int, Dict[str, List[str]]]]


def take_snapshot(conn: Connection) -> Snapshot:
    """Record every user table's exact row count and indexes.

    Exact count(*), not the planner's estimate: estimates come from ANALYZE's
    random sample and can differ slightly between two identical databases.
    """
    snapshot: Snapshot = {}
    with conn.cursor() as cur:
        cur.execute(_USER_TABLES_SQL)
        tables = cur.fetchall()
        for schema, table in tables:
            cur.execute(
                sql.SQL("SELECT count(*) FROM {}.{}").format(
                    sql.Identifier(schema), sql.Identifier(table)
                )
            )
            rows = cur.fetchone()[0]
            name = f"{schema}.{table}"
            snapshot[name] = (rows, inspect_table(conn, name).indexes)
    return snapshot


def describe_differences(lab: Snapshot, sandbox: Snapshot) -> List[str]:
    """Human-readable list of every way the sandbox differs from the lab."""
    problems = []
    for table in sorted(lab.keys() - sandbox.keys()):
        problems.append(f"missing in sandbox: {table}")
    for table in sorted(sandbox.keys() - lab.keys()):
        problems.append(f"extra in sandbox: {table}")
    for table in sorted(lab.keys() & sandbox.keys()):
        lab_rows, lab_idx = lab[table]
        sb_rows, sb_idx = sandbox[table]
        if lab_rows != sb_rows:
            problems.append(f"{table}: {lab_rows:,} rows in lab, {sb_rows:,} in sandbox")
        if lab_idx != sb_idx:
            problems.append(f"{table}: indexes differ (lab {lab_idx}, sandbox {sb_idx})")
    return problems


# ============================================================
# PUBLIC API
# ============================================================

def sync_sandbox(cfg: Config = config) -> SyncResult:
    """Copy the lab into the sandbox and prove the copy matches.

    Raises:
        SandboxError -- unsafe config, Docker problem, copy failure, or a
                        copy that doesn't match the lab.
    """
    start = time.monotonic()

    # 1. Safety checks (before anything is written)
    _assert_sync_is_safe(cfg)

    # 2. Not ready until verified
    unmark_sandbox(cfg)

    # 3. Copy
    _run(build_sync_command(cfg), timeout=SYNC_TIMEOUT_S, env={"PGPASSWORD": cfg.db_password})

    # 4. Fresh statistics, so the sandbox planner sees what the lab planner sees
    with get_sandbox_connection(cfg) as conn, conn.cursor() as cur:
        cur.execute("ANALYZE")

    # 5. Verify against the lab
    with get_connection() as lab_conn:
        lab_snapshot = take_snapshot(lab_conn)
    with get_sandbox_connection(cfg) as sb_conn:
        sandbox_snapshot = take_snapshot(sb_conn)

    problems = describe_differences(lab_snapshot, sandbox_snapshot)
    if problems:
        raise SandboxError("Sandbox copy does not match the lab:\n  " + "\n  ".join(problems))

    # 6. Ready
    mark_sandbox(cfg)

    return SyncResult(
        tables={table: rows for table, (rows, _) in sandbox_snapshot.items()},
        index_count=sum(len(indexes) for _, indexes in sandbox_snapshot.values()),
        duration_s=round(time.monotonic() - start, 2),
    )


def sandbox_is_ready(cfg: Config = config) -> bool:
    """True if the sandbox is labelled (= holds a verified copy) and has tables."""
    with get_sandbox_connection(cfg) as conn:
        if not is_marked_sandbox(conn):
            return False
        with conn.cursor() as cur:
            cur.execute(_USER_TABLES_SQL)
            return cur.fetchone() is not None


def ensure_sandbox_ready(cfg: Config = config) -> "SyncResult | None":
    """Sync only if needed. Returns the SyncResult if a copy was made, else None.

    Called before validation (Ticket 9). The sandbox lives on a RAM disk, so
    a container restart wipes it; this re-copies automatically. It does NOT
    detect lab changes: use a forced sync (--sync-sandbox, Ticket 9) for that.
    """
    if sandbox_is_ready(cfg):
        return None
    return sync_sandbox(cfg)
