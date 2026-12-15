# src/analyzer/reporter.py
"""Format an AnalysisResult as human-readable text.

Kept separate from the CLI so the formatting can be tested on its own and
reused later (e.g. the publisher's benchmark_report.md).
Plain ASCII only: emoji can crash output on some Windows consoles.
"""

import json
import textwrap
from typing import List

from src.core.models import AnalysisResult, BenchmarkResult, HypotheticalResult

_WIDTH = 78
_INDENT = "    "

_VERDICTS = {
    "accepted": "ACCEPTED",
    "rejected": "REJECTED",
    "cannot_validate": "COULD NOT VALIDATE",
}


def _wrap(text: str) -> str:
    return textwrap.fill(text, width=_WIDTH, initial_indent=_INDENT, subsequent_indent=_INDENT)


def _preview(sql: str, limit: int = 70) -> str:
    one_line = " ".join(sql.split())
    return one_line if len(one_line) <= limit else one_line[: limit - 3] + "..."


def _ms(value: float) -> str:
    # Sub-millisecond times need the extra digit: 0.048 ms, not 0.05 ms
    return f"{value:.2f} ms" if value >= 1 else f"{value:.3f} ms"


def _size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / 1024:.0f} kB"


def _hypothetical_text(h: HypotheticalResult) -> str:
    """One line on the HypoPG pre-check. Costs are planner units, not ms."""
    verdict = "would use the index" if h.would_use else "would NOT use the index"
    parts = [f"Planner check (HypoPG): {verdict}"]
    if h.cost_before is not None and h.cost_after is not None:
        parts.append(f"est. cost {h.cost_before:,.0f} -> {h.cost_after:,.0f}")
    if h.estimated_size_bytes:
        parts.append(f"est. size {_size(h.estimated_size_bytes)}")
    return "; ".join(parts) + "."


def _benchmark_lines(label: str, b: BenchmarkResult) -> List[str]:
    return [
        f"{_INDENT}{label:<8}median {_ms(b.median_ms)}  "
        f"(range {_ms(b.min_ms)} - {_ms(b.max_ms)}, {len(b.trials_ms)} runs)",
        f"{_INDENT}{'':<8}plan: {b.plan_shape}",
    ]


def _validation_lines(result: AnalysisResult) -> List[str]:
    """The verdict on the suggested fix, or WHY there isn't one.

    An unproven fix must never look proven: anything short of ACCEPTED
    ends with advice not to apply it blindly.
    """
    v = result.validation
    if v is None:
        reason = result.validation_skipped or "validation did not run"
        return [
            textwrap.fill(
                f"NOTE: Not validated: {reason}.", width=_WIDTH,
                initial_indent="  ", subsequent_indent="        ",
            ),
            "        Benchmark this on a copy of the database before applying it.",
        ]

    code = f" ({v.reason_code})" if v.reason_code else ""
    lines = [f"  VALIDATION (sandbox): {_VERDICTS.get(v.status, v.status.upper())}{code}"]
    lines.append(_wrap(v.message))
    if v.hypothetical is not None:
        lines.append(_wrap(_hypothetical_text(v.hypothetical)))
    if v.before is not None or v.after is not None:
        lines.append("")
    if v.before is not None:
        lines.extend(_benchmark_lines("Before", v.before))
    if v.after is not None:
        lines.extend(_benchmark_lines("After", v.after))
    for warning in v.warnings:
        lines.append(_wrap(f"WARNING: {warning}"))
    if result.sync is not None:
        lines.append(
            f"{_INDENT}(The sandbox was first re-copied from the lab: "
            f"{len(result.sync.tables)} tables in {result.sync.duration_s:.1f} s.)"
        )

    if v.status == "rejected":
        lines.append("")
        lines.append(_wrap("Do not apply this fix: it did not prove itself in the sandbox."))
    elif v.status == "cannot_validate":
        lines.append("")
        lines.append(_wrap("Benchmark this on a copy of the database before applying it."))
    return lines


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
        lines.extend(_validation_lines(result))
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
