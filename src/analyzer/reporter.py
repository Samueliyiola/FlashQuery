# src/analyzer/reporter.py
"""Format an AnalysisResult as human-readable text.

Kept separate from the CLI so the formatting can be tested on its own and
reused later (e.g. the publisher's benchmark_report.md).
Plain ASCII only: emoji can crash output on some Windows consoles.
"""

import json
import textwrap
from typing import List

from src.core.models import AnalysisResult

_WIDTH = 78
_INDENT = "    "


def _wrap(text: str) -> str:
    return textwrap.fill(text, width=_WIDTH, initial_indent=_INDENT, subsequent_indent=_INDENT)


def _preview(sql: str, limit: int = 70) -> str:
    one_line = " ".join(sql.split())
    return one_line if len(one_line) <= limit else one_line[: limit - 3] + "..."


def format_report(result: AnalysisResult, verbose: bool = False) -> str:
    """Build the full report shown by `flashquery`."""
    lines: List[str] = []
    rule = "-" * _WIDTH

    # --- Header -------------------------------------------------
    lines.append(rule)
    lines.append(f"  Query:      {_preview(result.sql)}")
    mode = "EXPLAIN ANALYZE (measured)" if result.query_type == "read" else "EXPLAIN only (estimated)"
    lines.append(f"  Type:       {result.query_type} -> {mode}")
    if result.execution_time_ms is not None:
        lines.append(
            f"  Time:       {result.execution_time_ms:.2f} ms execution, "
            f"{(result.planning_time_ms or 0):.2f} ms planning"
        )
    lines.append(rule)

    for warning in result.warnings:
        lines.append(f"  WARNING: {warning}")
    if result.warnings:
        lines.append("")

    # --- Bottleneck + diagnosis ---------------------------------
    lines.append("  BOTTLENECK")
    lines.append(f"{_INDENT}{result.bottleneck_summary or '(none found)'}")
    lines.append("")

    d = result.diagnosis
    lines.append(f"  DIAGNOSIS: {d.problem}")
    lines.append(_wrap(d.current_plan_summary))
    lines.append("")

    # --- Suggestion ---------------------------------------------
    c = result.candidate
    if c is not None:
        confidence = f", confidence {c.confidence:.0%}" if c.confidence is not None else ""
        lines.append(f"  SUGGESTED FIX ({c.source}-based{confidence})")
        lines.append(f"{_INDENT}{c.sql}")
        lines.append("")
        lines.append("  WHY")
        lines.append(_wrap(c.reasoning))
        lines.append("")
        lines.append("  NOTE: Not validated yet. Benchmark this on a copy of the database")
        lines.append("        before applying it (sandbox validation arrives in Milestone 2).")
    else:
        lines.append("  NO RULE-BASED FIX FOUND")
        lines.append(_wrap(d.suggested_fix_description))

    # --- Verbose details ----------------------------------------
    if verbose:
        lines.append("")
        lines.append(rule)
        lines.append("  PLAN NODES (exclusive time = time spent in the node itself)")
        for node in result.nodes:
            excl = f"{node.exclusive_time_ms:.2f} ms" if node.exclusive_time_ms is not None else "-"
            pct = f"{node.time_pct:.1f}%" if node.time_pct is not None else "-"
            rows = node.actual_rows if node.actual_rows is not None else f"~{node.plan_rows}"
            lines.append(
                f"{_INDENT}{node.node_type:<22} {(node.relation_name or ''):<14} "
                f"excl={excl:<10} {pct:>6}  rows={rows}"
            )

        if result.tables:
            lines.append("")
            lines.append("  TABLE FACTS (from PostgreSQL statistics)")
            for name, info in result.tables.items():
                rows = f"{info.row_count:,}" if info.row_count is not None else "unknown (never ANALYZEd)"
                lines.append(f"{_INDENT}{name}: {rows} rows")
                for index_name, cols in info.indexes.items():
                    lines.append(f"{_INDENT}  index {index_name} ({', '.join(cols)})")

        lines.append("")
        lines.append("  RAW PLAN (EXPLAIN FORMAT JSON)")
        lines.append(textwrap.indent(json.dumps(result.raw_plan, indent=2), _INDENT))

    lines.append(rule)
    return "\n".join(lines)
