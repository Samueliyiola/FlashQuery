# tests/test_integration_db.py
"""Integration tests against the real lab database (skipped if it's down)."""

import pytest

from src.database.explain import capture_plan
from src.database.schema_inspector import absolute_distinct, inspect_table


# ------------------------------------------------------------
# explain.py safety, end to end
# ------------------------------------------------------------

def test_side_effect_function_blocked_by_read_only_transaction(db_conn):
    """A SELECT that calls a writing function looks like a read to the classifier.

    The read-only transaction is what stops it.
    """
    # A regular (not temp) table: temp tables are writable even in
    # read-only transactions, so they wouldn't prove anything.
    # The function lives in pg_temp, so it vanishes when the session ends.
    with db_conn.cursor() as cur:
        cur.execute("CREATE TABLE fq_probe_real (x int)")
        cur.execute(
            "CREATE FUNCTION pg_temp.fq_side_effect() RETURNS int LANGUAGE sql "
            "AS $$ INSERT INTO fq_probe_real VALUES (1) RETURNING x $$"
        )
    db_conn.commit()

    try:
        with pytest.raises(Exception, match="read-only transaction"):
            capture_plan(db_conn, "SELECT pg_temp.fq_side_effect()")
    finally:
        db_conn.rollback()
        with db_conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS fq_probe_real")
        db_conn.commit()


def test_normal_select_still_analyzed(db_conn):
    result = capture_plan(db_conn, "SELECT * FROM orders WHERE customer_id = 4200")
    assert result["query_type"] == "read"
    assert "Execution Time" in result["plan"][0]  # ANALYZE really ran


# ------------------------------------------------------------
# schema_inspector.py
# ------------------------------------------------------------

def test_inspect_orders_table(db_conn):
    info = inspect_table(db_conn, "orders")

    assert info.row_count and info.row_count > 0
    # Indexes created by data/generate_lab.sql
    assert info.is_indexed("status")
    assert info.is_indexed("created_at")
    # Deliberately left unindexed so FlashQuery has something to find
    assert not info.is_indexed("customer_id")
    # status has a handful of values (each matches a big slice of the table);
    # customer_id has thousands (each matches only a few rows)
    assert info.fraction_per_value("status") > 0.05
    assert info.fraction_per_value("customer_id") < 0.01


def test_inspect_accepts_schema_qualified_name(db_conn):
    assert inspect_table(db_conn, "public.orders").row_count == inspect_table(db_conn, "orders").row_count


def test_inspect_missing_table_raises(db_conn):
    with pytest.raises(ValueError, match="Table not found"):
        inspect_table(db_conn, "no_such_table")


# ------------------------------------------------------------
# Pure helpers (no DB needed)
# ------------------------------------------------------------

def test_absolute_distinct_handles_both_pg_formats():
    assert absolute_distinct(4, 100_000) == 4.0          # absolute count
    assert absolute_distinct(-1, 100_000) == 100_000.0   # every row unique
    assert absolute_distinct(-0.5, 1_000) == 500.0       # half the rows
    assert absolute_distinct(-1, None) is None           # never analyzed


# ------------------------------------------------------------
# Full analysis on real plans: EXPLAIN -> parse -> inspect -> rules
# ------------------------------------------------------------

def _analyze_live(conn, sql):
    from src.analyzer.engine import analyze_bottleneck
    from src.database.plan_parser import analyze_plan, relations_in_plan

    parsed = analyze_plan(capture_plan(conn, sql)["plan"])
    tables = {t: inspect_table(conn, t) for t in relations_in_plan(parsed["all_nodes"])}
    return analyze_bottleneck(parsed, tables)


def test_live_unindexed_column_gets_index(db_conn):
    diagnosis, candidate = _analyze_live(db_conn, "SELECT * FROM orders WHERE customer_id = 4200")
    assert candidate is not None
    assert candidate.sql == "CREATE INDEX idx_orders_customer_id ON orders (customer_id);"


def test_live_already_indexed_repetitive_column_gets_no_index(db_conn):
    """status is already indexed AND too repetitive: must not suggest anything on it."""
    _, candidate = _analyze_live(db_conn, "SELECT * FROM orders WHERE status = 'pending'")
    assert candidate is None or "status" not in candidate.sql
