# src/analyzer/rules.py
"""Deterministic optimization rules for PostgreSQL execution plans."""

from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Tuple

from src.core.models import Candidate, Diagnosis, PlanNode, TableInfo
from src.analyzer.predicate_parser import classify_predicate_columns, extract_filter_columns


# Table name -> facts from src.database.schema_inspector.inspect_table().
# Optional everywhere: without it, rules still work but can't rule out
# duplicate or useless indexes.
Tables = Optional[Dict[str, TableInfo]]


# ============================================================
# TUNABLE THRESHOLDS
# ============================================================

# Plan node types that read every row of a table.
# On larger tables PostgreSQL splits the scan across workers and calls it
# "Parallel Seq Scan" (under a Gather node).
SEQ_SCAN_TYPES = {"Seq Scan", "Parallel Seq Scan"}

# If the filter keeps more than this share of the rows it scans, an index
# won't beat a sequential scan (PostgreSQL would ignore the index anyway).
MAX_FILTER_SELECTIVITY = 0.10

# If one value of a column matches more than this share of the table
# (e.g. status with 3 values -> ~33%), indexing that column won't help.
MAX_VALUE_FRACTION = 0.05


# ============================================================
# HELPERS
# ============================================================

def measured_selectivity(node: PlanNode) -> Optional[float]:
    """Share of scanned rows that passed the filter, as measured by EXPLAIN ANALYZE.

    0.0001 = the filter kept almost nothing (great index candidate)
    0.6    = the filter kept most rows (an index won't help)
    None   = not measured (plain EXPLAIN, or no filter)
    """
    if node.actual_rows is None or node.rows_removed_by_filter is None:
        return None
    scanned = node.actual_rows + node.rows_removed_by_filter
    if scanned == 0:
        return None
    return node.actual_rows / scanned


def split_by_selectivity(
    columns: List[str], info: Optional[TableInfo]
) -> Tuple[List[str], List[str]]:
    """Split columns into (selective_enough, too_repetitive).

    Columns without statistics are kept: we only drop a column when we
    have evidence it's useless.
    """
    if info is None:
        return list(columns), []

    kept: List[str] = []
    dropped: List[str] = []
    for col in columns:
        fraction = info.fraction_per_value(col)
        if fraction is not None and fraction > MAX_VALUE_FRACTION:
            dropped.append(col)
        else:
            kept.append(col)
    return kept, dropped


def _lookup(tables: Tables, table: str) -> Optional[TableInfo]:
    return tables.get(table) if tables else None


# ============================================================
# RULES
# ============================================================

class OptimizationRule(ABC):
    """Base class for deterministic rule-based analysis."""

    name: str = "base_rule"

    @abstractmethod
    def evaluate(
        self,
        bottleneck: PlanNode,
        all_nodes: List[PlanNode],
        tables: Tables = None,
    ) -> Optional[Tuple[Diagnosis, Candidate]]:
        """
        Evaluate the execution plan. If rule applies, return (Diagnosis, Candidate).
        Otherwise return None.
        """
        pass


class SeqScanRule(OptimizationRule):
    """
    Detects sequential scans that filter out most of a table.
    Proposes a B-Tree index: equality columns first, range columns last.

    Skips (returns None) when an index would NOT help:
      - the filter keeps a large share of the rows anyway
      - every filter column is too repetitive (e.g. status)
      - an index on the leading column already exists (the real problem
        lies elsewhere: type mismatch, function on the column, etc.)
    """

    name = "seq_scan_unindexed_filter"

    def evaluate(
        self,
        bottleneck: PlanNode,
        all_nodes: List[PlanNode],
        tables: Tables = None,
    ) -> Optional[Tuple[Diagnosis, Candidate]]:
        # Match if the bottleneck itself is a seq scan, or if any seq scan is taking >30% of query
        target_node = None
        if bottleneck and bottleneck.node_type in SEQ_SCAN_TYPES:
            target_node = bottleneck
        else:
            for node in all_nodes:
                if node.node_type in SEQ_SCAN_TYPES and node.time_pct and node.time_pct > 30.0:
                    target_node = node
                    break

        if not target_node or not target_node.relation_name:
            return None

        # Check 1: does the filter actually discard most rows?
        selectivity = measured_selectivity(target_node)
        if selectivity is not None and selectivity > MAX_FILTER_SELECTIVITY:
            return None

        table = target_node.relation_name
        info = _lookup(tables, table)
        filter_cond = target_node.filter_condition or ""
        eq_cols, range_cols = classify_predicate_columns(filter_cond)

        if not eq_cols and not range_cols:
            # Fallback column extraction (e.g. LIKE, IN, IS NULL)
            eq_cols = extract_filter_columns(filter_cond)

        # Check 2: drop equality columns too repetitive to be worth indexing.
        # (Range columns are kept: distinct counts say nothing about how
        # much of the table `created_at > X` matches.)
        eq_cols, dropped_cols = split_by_selectivity(eq_cols, info)
        all_cols = eq_cols + range_cols

        if not all_cols:
            # No filter at all, or only unselective columns
            return None

        # Check 3: never propose a duplicate of an existing index
        if info is not None and info.is_indexed(all_cols[0]):
            return None

        # Build index statement (equality columns first, range columns last)
        col_list_str = ", ".join(all_cols)
        clean_name_suffix = "_".join(all_cols[:3])
        index_name = f"idx_{table}_{clean_name_suffix}"
        index_sql = f"CREATE INDEX {index_name} ON {table} ({col_list_str});"

        loops = target_node.actual_loops or 1
        total_rows = (target_node.actual_rows or target_node.plan_rows or 0) * loops

        # Build explanation
        time_info = (
            f"{target_node.exclusive_time_ms:.2f} ms ({target_node.time_pct:.1f}% of query time)"
            if target_node.exclusive_time_ms is not None and target_node.time_pct is not None
            else f"estimated cost {target_node.total_cost:.1f}"
        )
        removed_info = (
            f", removing {target_node.rows_removed_by_filter:,} non-matching rows"
            if target_node.rows_removed_by_filter
            else ""
        )
        dropped_info = (
            f" Skipped {', '.join(dropped_cols)}: too few distinct values for an index to help."
            if dropped_cols
            else ""
        )

        reasoning = (
            f"{target_node.node_type} on table '{table}' consumed {time_info}{removed_info} "
            f"evaluating filter `{filter_cond}`. "
            f"Adding a B-Tree index on ({col_list_str}) allows PostgreSQL to use an Index Scan or Bitmap Index Scan, "
            f"reading only matching tuples directly.{dropped_info}"
        )

        diagnosis = Diagnosis(
            problem="seq_scan" if not target_node.rows_removed_by_filter else "missing_index",
            table=table,
            columns=all_cols,
            rows_estimated=target_node.plan_rows,
            rows_actual=target_node.actual_rows,
            current_plan_summary=f"{target_node.node_type} on {table} ({total_rows:,} rows, {time_info})",
            suggested_fix_description=f"Create B-Tree index on {table}({col_list_str})",
            bottleneck_node=target_node,
        )

        candidate = Candidate(
            type="index",
            sql=index_sql,
            reasoning=reasoning,
            confidence=0.95 if eq_cols else 0.85,
            source="rule",
        )

        return diagnosis, candidate


class StaleStatisticsRule(OptimizationRule):
    """
    Detects severe discrepancy between PostgreSQL planner estimated rows and actual rows.
    Suggests ANALYZE to update pg_statistic.
    """

    name = "stale_statistics"

    def evaluate(
        self,
        bottleneck: PlanNode,
        all_nodes: List[PlanNode],
        tables: Tables = None,
    ) -> Optional[Tuple[Diagnosis, Candidate]]:
        for node in [bottleneck] + all_nodes:
            if not node or not node.relation_name:
                continue
            if node.actual_rows is None or node.plan_rows <= 0:
                continue

            est = float(node.plan_rows)
            act = float(node.actual_rows * (node.actual_loops or 1))

            if act < 500:
                # Don't trigger on tiny row counts where divergence is normal
                continue

            ratio = max(act / est, est / act) if est > 0 else 0
            if ratio >= 10.0:  # 10x divergence
                table = node.relation_name
                sql = f"ANALYZE {table};"
                reasoning = (
                    f"Severe cardinality estimation error detected on table '{table}': "
                    f"planner estimated {int(est):,} rows, but actual execution returned {int(act):,} rows "
                    f"({ratio:.1f}x divergence). Stale statistics cause the query planner to choose suboptimal "
                    f"join orders and scan algorithms."
                )

                diagnosis = Diagnosis(
                    problem="statistics_off",
                    table=table,
                    columns=[],
                    rows_estimated=int(est),
                    rows_actual=int(act),
                    current_plan_summary=f"{node.node_type} on {table}: estimated {int(est):,}, actual {int(act):,}",
                    suggested_fix_description=f"Update table statistics by running ANALYZE {table};",
                    bottleneck_node=node,
                )

                candidate = Candidate(
                    type="rewrite",
                    sql=sql,
                    reasoning=reasoning,
                    confidence=0.90,
                    source="rule",
                )

                return diagnosis, candidate

        return None


class NestedLoopUnindexedInnerRule(OptimizationRule):
    """
    Detects expensive Nested Loops where the inner relation performs repeated Seq Scans.
    """

    name = "nested_loop_unindexed_inner"

    def evaluate(
        self,
        bottleneck: PlanNode,
        all_nodes: List[PlanNode],
        tables: Tables = None,
    ) -> Optional[Tuple[Diagnosis, Candidate]]:
        if not bottleneck or bottleneck.node_type != "Nested Loop":
            return None

        # Check children: Nested loop has outer and inner child nodes
        if len(bottleneck.child_nodes) < 2:
            return None

        inner_node = bottleneck.child_nodes[1]
        if inner_node.node_type in SEQ_SCAN_TYPES and inner_node.relation_name:
            table = inner_node.relation_name
            filter_cond = inner_node.filter_condition or ""
            cols = extract_filter_columns(filter_cond)

            # Never propose a duplicate of an existing index
            info = _lookup(tables, table)
            if cols and info is not None and info.is_indexed(cols[0]):
                return None

            if cols:
                col_str = ", ".join(cols)
                index_sql = f"CREATE INDEX idx_{table}_{'_'.join(cols[:2])} ON {table} ({col_str});"
                loops = inner_node.actual_loops or 1
                reasoning = (
                    f"Nested Loop bottleneck is executing sequential scans on inner table '{table}' "
                    f"repeatedly across {loops:,} loops. Creating an index on '{table}({col_str})' "
                    f"converts the inner scan into a fast index lookup per loop."
                )

                diagnosis = Diagnosis(
                    problem="nested_loop",
                    table=table,
                    columns=cols,
                    rows_estimated=inner_node.plan_rows,
                    rows_actual=(inner_node.actual_rows or 0) * loops,
                    current_plan_summary=f"Nested Loop inner Seq Scan on {table} ({loops:,} loops)",
                    suggested_fix_description=f"Index inner relation {table}({col_str})",
                    bottleneck_node=inner_node,
                )

                candidate = Candidate(
                    type="index",
                    sql=index_sql,
                    reasoning=reasoning,
                    confidence=0.92,
                    source="rule",
                )

                return diagnosis, candidate

        return None
