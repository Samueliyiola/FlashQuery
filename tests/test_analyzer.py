# tests/test_analyzer.py
"""Unit tests for deterministic rule-based analysis engine."""

from src.analyzer.engine import AnalyzerEngine
from src.analyzer.predicate_parser import classify_predicate_columns, extract_filter_columns
from src.core.models import PlanNode, TableInfo


def test_predicate_column_extraction():
    assert extract_filter_columns("(customer_id = 50000)") == ["customer_id"]
    assert extract_filter_columns("((total > 500.0) AND (status = 'pending'::text))") == ["total", "status"]


def test_classify_predicate_columns_orders_equality_first():
    predicate = "((created_at > '2026-01-01'::date) AND (status = 'completed'::text))"
    eq_cols, range_cols = classify_predicate_columns(predicate)
    assert eq_cols == ["status"]
    assert range_cols == ["created_at"]


def test_seq_scan_rule_generates_index_candidate():
    engine = AnalyzerEngine()

    bottleneck = PlanNode(
        node_type="Seq Scan",
        relation_name="orders",
        plan_rows=100000,
        actual_rows=1,
        actual_total_time_ms=45.0,
        exclusive_time_ms=45.0,
        time_pct=95.0,
        filter_condition="(customer_id = 50000)",
        rows_removed_by_filter=99999,
    )

    diagnosis, candidate = engine.diagnose(bottleneck=bottleneck, all_nodes=[bottleneck])

    assert diagnosis.problem in ("seq_scan", "missing_index")
    assert diagnosis.table == "orders"
    assert diagnosis.columns == ["customer_id"]

    assert candidate is not None
    assert candidate.type == "index"
    assert "CREATE INDEX idx_orders_customer_id ON orders (customer_id);" in candidate.sql
    assert candidate.confidence >= 0.9


# ============================================================
# Rules + schema inspector (Ticket 3)
# ============================================================

# Mirrors the real lab `orders` table: status/created_at indexed, customer_id not.
ORDERS_INFO = TableInfo(
    table="orders",
    row_count=100_000,
    indexes={
        "orders_pkey": ["id"],
        "idx_orders_status": ["status"],
        "idx_orders_created_at": ["created_at"],
    },
    distinct_values={"id": 100_000, "customer_id": 9_855, "status": 3, "created_at": 100_000},
)
TABLES = {"orders": ORDERS_INFO}


def _seq_scan(filter_condition, actual_rows=10, removed=99_990, node_type="Seq Scan"):
    return PlanNode(
        node_type=node_type,
        relation_name="orders",
        plan_rows=100_000,
        actual_rows=actual_rows,
        actual_loops=1,
        exclusive_time_ms=40.0,
        time_pct=95.0,
        filter_condition=filter_condition,
        rows_removed_by_filter=removed,
    )


def _diagnose(node):
    return AnalyzerEngine().diagnose(bottleneck=node, all_nodes=[node], tables=TABLES)


def test_unindexed_selective_column_gets_index():
    _, candidate = _diagnose(_seq_scan("(customer_id = 4200)"))
    assert candidate is not None
    assert candidate.sql == "CREATE INDEX idx_orders_customer_id ON orders (customer_id);"


def test_repetitive_column_gets_no_index():
    """status has 3 values: each matches ~1/3 of the table, an index won't help."""
    diagnosis, candidate = _diagnose(_seq_scan("(status = 'pending'::text)", actual_rows=10, removed=99_990))
    assert candidate is None
    assert diagnosis.problem == "unknown"


def test_repetitive_column_dropped_from_composite_index():
    _, candidate = _diagnose(_seq_scan("((status = 'pending'::text) AND (customer_id = 4200))"))
    assert candidate is not None
    assert "(customer_id)" in candidate.sql
    assert "status" not in candidate.sql
    assert "Skipped status" in candidate.reasoning


def test_already_indexed_column_not_duplicated():
    info = TableInfo(
        table="orders", row_count=100_000,
        indexes={"idx_orders_customer_id": ["customer_id", "created_at"]},
        distinct_values={"customer_id": 9_855},
    )
    node = _seq_scan("(customer_id = 4200)")
    _, candidate = AnalyzerEngine().diagnose(node, [node], tables={"orders": info})
    assert candidate is None


def test_unselective_filter_gets_no_index():
    """Filter keeps 60% of scanned rows: a seq scan is already the right plan."""
    _, candidate = _diagnose(_seq_scan("(total > 10)", actual_rows=60_000, removed=40_000))
    assert candidate is None


def test_parallel_seq_scan_is_matched():
    _, candidate = _diagnose(_seq_scan("(customer_id = 4200)", node_type="Parallel Seq Scan"))
    assert candidate is not None
    assert "customer_id" in candidate.sql


def test_rules_still_work_without_table_info():
    """No inspector data: fall back to plan-only behaviour."""
    node = _seq_scan("(customer_id = 4200)")
    _, candidate = AnalyzerEngine().diagnose(node, [node])
    assert candidate is not None


def test_fraction_per_value():
    assert ORDERS_INFO.fraction_per_value("status") > 0.3
    assert ORDERS_INFO.fraction_per_value("customer_id") < 0.001
    assert ORDERS_INFO.fraction_per_value("no_stats_column") is None
