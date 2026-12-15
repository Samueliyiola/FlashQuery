# src/core/pipeline.py
"""The core pipeline: connects the layers into one run.

  1. run_analysis()        (lab, read-only)                       Milestone 1
     SQL -> capture_plan -> analyze_plan -> inspect_table -> rules -> AnalysisResult
           (explain.py)     (plan_parser)   (schema_inspector) (analyzer)

  2. validate_candidate()  (sandbox)                              Milestone 2
     ensure sandbox has a copy -> validate_fix(candidate) -> result.validation

The CLI calls both; Milestone 3 turns step 2 into the LLM's
propose -> validate -> retry loop.
"""

import json
import subprocess
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

import psycopg
from psycopg import Connection

from src.analyzer.engine import analyze_bottleneck
from src.core.config import PROJECT_ROOT, config
from src.core.models import AnalysisResult, TableInfo, ValidationResult
from src.database.connection import get_connection
from src.database.explain import capture_plan, validate_sql
from src.database.plan_parser import analyze_plan, relations_in_plan
from src.database.schema_inspector import inspect_table
from src.sandbox.benchmark import MAX_CV, NOISE_FLOOR_MS
from src.sandbox.fix_validator import MIN_IMPROVEMENT, validate_fix
from src.sandbox.manager import SandboxError, get_sandbox_connection
from src.sandbox.sync import ensure_sandbox_ready, sync_sandbox

# ============================================================
# RUN ANALYSIS
# ============================================================

def run_analysis(sql: str, conn: Optional[Connection] = None) -> AnalysisResult:
    """Diagnose `sql` and suggest a fix. Read-only: never changes the database.

    `conn` is optional: pass one in (e.g. from tests) or let the pipeline
    open and close its own connection to the lab database.

    Raises:
        ValueError     -- empty SQL, or multiple statements
        psycopg.Error  -- can't connect, or PostgreSQL rejects the query
    """
    # Reject bad input BEFORE connecting: fails fast even if the DB is down
    validate_sql(sql)

    if conn is not None:
        return _run(conn, sql)
    with get_connection() as own_conn:
        return _run(own_conn, sql)


def _run(conn: Connection, sql: str) -> AnalysisResult:
    warnings = []

    # Step 1: ask PostgreSQL how it executes the query (database layer)
    captured = capture_plan(conn, sql)
    if "warning" in captured:
        warnings.append(captured["warning"])

    # Step 2: parse the plan tree and find the slowest node
    parsed = analyze_plan(captured["plan"])

    # Step 3: collect facts about every table the plan touches.
    # A failure here shouldn't kill the run: rules still work without facts,
    # they just can't rule out duplicate or useless indexes.
    tables: Dict[str, TableInfo] = {}
    for table in relations_in_plan(parsed["all_nodes"]):
        try:
            tables[table] = inspect_table(conn, table)
        except Exception as e:
            warnings.append(f"Could not inspect table '{table}': {e}")

    # Step 4: run the deterministic rules (analyzer layer)
    diagnosis, candidate = analyze_bottleneck(parsed, tables)

    # EXPLAIN returns [ {"Plan": ..., "Planning Time": ..., "Execution Time": ...} ]
    raw = captured["plan"]
    outer = raw[0] if isinstance(raw, list) and raw else raw

    return AnalysisResult(
        sql=sql,
        query_type=captured["query_type"],
        raw_plan=raw,
        nodes=parsed["all_nodes"],
        bottleneck_summary=parsed["bottleneck_summary"],
        tables=tables,
        diagnosis=diagnosis,
        candidate=candidate,
        planning_time_ms=outer.get("Planning Time"),
        execution_time_ms=outer.get("Execution Time"),
        warnings=warnings,
        postgres_version=_format_version(conn.info.server_version),
    )


def _format_version(server_version: int) -> str:
    """PostgreSQL reports its version as one number: 160004 -> "16.4"."""
    return f"{server_version // 10000}.{server_version % 10000}"


def _first_line(error: Exception) -> str:
    text = str(error).strip()
    return text.splitlines()[0] if text else type(error).__name__


# ============================================================
# VALIDATE (Milestone 2)
# ============================================================

def validate_candidate(result: AnalysisResult, force_sync: bool = False) -> AnalysisResult:
    """Try the suggested fix in the sandbox; fills in result.validation.

    Never fails the run: if the sandbox can't be used, the diagnosis is
    still worth showing, so the reason goes into result.validation_skipped
    instead. Returns the same (updated) result, for convenience.

    force_sync: re-copy the lab even if the sandbox already holds a copy.
    Needed after the lab changes: ensure_sandbox_ready() only notices a
    sandbox that is empty or unlabelled (e.g. wiped by a restart).
    """
    if result.candidate is None:
        result.validation_skipped = "no fix was suggested, so there is nothing to validate"
        return result

    try:
        result.sync = sync_sandbox() if force_sync else ensure_sandbox_ready()
        with get_sandbox_connection() as conn:
            result.validation = validate_fix(conn, result.sql, result.candidate.sql)
    except (SandboxError, psycopg.OperationalError) as e:
        # Unsafe/missing config, Docker or container down, failed copy...
        result.validation_skipped = f"the sandbox is unavailable ({_first_line(e)})"
    except psycopg.Error as e:
        # The sandbox works, but PostgreSQL refused something during the test
        result.validation_skipped = f"the sandbox test failed ({_first_line(e)})"
    return result


# ============================================================
# RUN LOG
# ============================================================

def _git_state() -> Dict[str, Any]:
    """Which version of FlashQuery produced this run (None if git isn't available)."""
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=PROJECT_ROOT, capture_output=True,
            text=True, timeout=5, check=True,
        ).stdout.strip()

    try:
        return {
            "commit": git("rev-parse", "--short", "HEAD"),
            # True = code differs from that commit, so the commit alone doesn't reproduce it
            "uncommitted_changes": bool(git("status", "--porcelain", "--untracked-files=no")),
        }
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "uncommitted_changes": None}


def run_environment(result: AnalysisResult) -> Dict[str, Any]:
    """Everything needed to reproduce or compare this run later (and for the paper).

    Thresholds change as the project evolves (MAX_CV went 10% -> 25% in
    Ticket 7): without them, an old log can't be interpreted.
    """
    return {
        "flashquery": _git_state(),
        "postgres_version": result.postgres_version,
        "thresholds": {
            "min_improvement": MIN_IMPROVEMENT,
            "max_cv": MAX_CV,
            "noise_floor_ms": NOISE_FLOOR_MS,
            "benchmark_trials": config.benchmark_trials,
            "benchmark_warmup": config.benchmark_warmup,
            "benchmark_timeout_ms": config.benchmark_timeout_ms,
            "index_build_timeout_ms": config.index_build_timeout_ms,
        },
    }


def _validation_to_dict(validation: Optional[ValidationResult]) -> Optional[Dict[str, Any]]:
    """Every trial time is kept; the benchmarks' full plans are dropped (plan_shape
    already says which plan ran, and the main raw_plan is logged separately)."""
    if validation is None:
        return None
    data = asdict(validation)
    for side in ("before", "after"):
        if data[side] is not None:
            data[side].pop("raw_plan", None)
    return data

def result_to_dict(result: AnalysisResult) -> Dict[str, Any]:
    """Convert a result into plain JSON-friendly data.

    The parsed `nodes` are left out on purpose: `raw_plan` holds the same
    information in PostgreSQL's own format, and the nodes nest their
    children, which would repeat the tree many times over.
    """
    diagnosis = asdict(result.diagnosis)
    # bottleneck_node is a full PlanNode with nested children; a summary is enough
    diagnosis.pop("bottleneck_node", None)

    return {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "sql": result.sql,
        "query_type": result.query_type,
        "planning_time_ms": result.planning_time_ms,
        "execution_time_ms": result.execution_time_ms,
        "bottleneck": result.bottleneck_summary,
        "diagnosis": diagnosis,
        "candidate": asdict(result.candidate) if result.candidate else None,
        "validation": _validation_to_dict(result.validation),
        "validation_skipped": result.validation_skipped,
        "sandbox_sync": asdict(result.sync) if result.sync else None,
        "tables": {name: asdict(info) for name, info in result.tables.items()},
        "warnings": result.warnings,
        "environment": run_environment(result),
        "raw_plan": result.raw_plan,
    }


def save_run_log(result: AnalysisResult, log_dir: str) -> Path:
    """Write the result to <log_dir>/runs/<timestamp>.json and return the path.

    One file per run: lets you look back at why the tool suggested something,
    and later compare runs when changing rules or prompts.
    """
    runs_dir = Path(log_dir) / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)

    # Microseconds keep names unique; no colons, so the name is valid on Windows
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = runs_dir / f"{stamp}.json"
    path.write_text(json.dumps(result_to_dict(result), indent=2, default=str), encoding="utf-8")
    return path
