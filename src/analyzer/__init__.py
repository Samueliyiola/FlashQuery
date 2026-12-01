# src/analyzer/__init__.py
"""Deterministic analysis engine and optimization rules for FlashQuery."""

from src.analyzer.engine import AnalyzerEngine, analyze_bottleneck
from src.analyzer.predicate_parser import classify_predicate_columns, extract_filter_columns
from src.analyzer.rules import (
    NestedLoopUnindexedInnerRule,
    OptimizationRule,
    SeqScanRule,
    StaleStatisticsRule,
)

__all__ = [
    "AnalyzerEngine",
    "analyze_bottleneck",
    "OptimizationRule",
    "SeqScanRule",
    "NestedLoopUnindexedInnerRule",
    "StaleStatisticsRule",
    "extract_filter_columns",
    "classify_predicate_columns",
]
