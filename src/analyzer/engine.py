# src/analyzer/engine.py
"""Rule-based analysis engine orchestrating deterministic optimization rules."""

from typing import Any, Dict, List, Optional, Tuple

from src.analyzer.rules import (
    NestedLoopUnindexedInnerRule,
    OptimizationRule,
    SeqScanRule,
    StaleStatisticsRule,
)
from src.core.models import Candidate, Diagnosis, PlanNode, TableInfo


class AnalyzerEngine:
    """Orchestrates deterministic rule-based plan analysis."""

    def __init__(self, rules: Optional[List[OptimizationRule]] = None):
        # Default priority order for deterministic rules
        self.rules = rules or [
            SeqScanRule(),
            NestedLoopUnindexedInnerRule(),
            StaleStatisticsRule(),
        ]

    def diagnose(
        self,
        bottleneck: Optional[PlanNode],
        all_nodes: List[PlanNode],
        tables: Optional[Dict[str, TableInfo]] = None,
    ) -> Tuple[Diagnosis, Optional[Candidate]]:
        """
        Evaluate the parsed execution plan against registered rules.

        `tables` maps table name -> TableInfo (from schema_inspector). It is
        optional, but without it rules can't avoid duplicate/useless indexes.

        Returns (Diagnosis, Candidate) if a rule matches.
        Otherwise returns an 'unknown' Diagnosis with no Candidate (signaling LLM handoff).
        """
        if not bottleneck and not all_nodes:
            return (
                Diagnosis(
                    problem="unknown",
                    table="",
                    columns=[],
                    rows_estimated=0,
                    current_plan_summary="Empty execution plan",
                    suggested_fix_description="No actionable nodes found in plan.",
                ),
                None,
            )

        # Evaluate rules in priority order
        for rule in self.rules:
            result = rule.evaluate(bottleneck=bottleneck, all_nodes=all_nodes, tables=tables)
            if result is not None:
                diagnosis, candidate = result
                return diagnosis, candidate

        # No deterministic rule matched: construct fallback diagnosis for LLM handoff
        bottleneck_summary = bottleneck.node_type if bottleneck else "Unknown"
        target_table = (bottleneck.relation_name or "") if bottleneck else ""

        diagnosis = Diagnosis(
            problem="unknown",
            table=target_table,
            columns=[],
            rows_estimated=bottleneck.plan_rows if bottleneck else 0,
            rows_actual=bottleneck.actual_rows if bottleneck else None,
            current_plan_summary=f"Bottleneck node: {bottleneck_summary} on table '{target_table}'",
            suggested_fix_description="No standard index rule matched. Query rewrite or LLM reasoning recommended.",
            bottleneck_node=bottleneck,
        )

        return diagnosis, None


def analyze_bottleneck(
    parsed_plan: Dict[str, Any],
    tables: Optional[Dict[str, TableInfo]] = None,
) -> Tuple[Diagnosis, Optional[Candidate]]:
    """
    Convenience function taking the output of `src.database.plan_parser.analyze_plan`
    (plus optional table facts) and executing rule analysis.
    """
    engine = AnalyzerEngine()
    bottleneck = parsed_plan.get("bottleneck")
    all_nodes = parsed_plan.get("all_nodes", [])
    return engine.diagnose(bottleneck=bottleneck, all_nodes=all_nodes, tables=tables)
