# src/core/pipeline.py
"""The core pipeline: connects the layers into one run.

    SQL ─▶ capture_plan ─▶ analyze_plan ─▶ inspect_table ─▶ rules ─▶ AnalysisResult
          (explain.py)    (plan_parser)   (schema_inspector) (analyzer)

The CLI calls run_analysis(); later milestones extend this file:
  Milestone 2 adds sandbox validation after the rules,
  Milestone 3 adds the LLM propose -> validate -> retry loop.
"""

import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from psycopg import Connection

from src.analyzer.engine import analyze_bottleneck
from src.core.models import AnalysisResult, TableInfo
from src.database.connection import get_connection
from src.database.explain import capture_plan, validate_sql
from src.database.plan_parser import analyze_plan, relations_in_plan
from src.database.schema_inspector import inspect_table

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
    )


# ============================================================
# RUN LOG
# ============================================================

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
        "tables": {name: asdict(info) for name, info in result.tables.items()},
        "warnings": result.warnings,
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
