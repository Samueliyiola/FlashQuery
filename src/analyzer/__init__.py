# src/analyzer/__init__.py
"""Deterministic analysis engine and optimization rules for FlashQuery."""

from src.analyzer.engine import AnalyzerEngine, analyze_bottleneck
from src.analyzer.rules import (
    OptimizationRule,
    SeqScanRule,
    NestedLoopUnindexedInnerRule,
    StaleStatisticsRule,
)
from src.analyzer.predicate_parser import extract_filter_columns, classify_predicate_columns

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
