# tests/test_explain_safety.py
"""Unit tests for query safety and classification."""

import pytest

from src.database.explain import _classify_query, capture_plan


class _FakeCursor:
    """Records executed SQL instead of talking to PostgreSQL."""

    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql):
        self.log.append(sql)

    def fetchone(self):
        return ([{"Plan": {"Node Type": "Result"}}],)


class _FakeConnection:
    def __init__(self):
        self.executed = []

    def cursor(self):
        return _FakeCursor(self.executed)


def test_read_query_runs_in_read_only_transaction():
    """EXPLAIN ANALYZE executes the query, so the transaction itself must be read-only."""
    conn = _FakeConnection()
    capture_plan(conn, "SELECT * FROM orders WHERE customer_id = 1")

    assert conn.executed[0] == "SET LOCAL transaction_read_only = on;"
    assert conn.executed[1].startswith("EXPLAIN (ANALYZE")
    # default_transaction_read_only only affects future transactions: never rely on it
    assert not any("default_transaction_read_only" in s for s in conn.executed)


def test_write_query_is_never_analyzed():
    conn = _FakeConnection()
    result = capture_plan(conn, "DELETE FROM orders WHERE id = 1")

    assert result["query_type"] == "write"
    assert all("ANALYZE" not in s for s in conn.executed)
    assert "warning" in result


def test_classify_standard_select():
    assert _classify_query("SELECT * FROM orders WHERE customer_id = 1;") == "read"
    assert _classify_query("  \n-- comment\nSELECT id FROM customers") == "read"
    assert _classify_query("(SELECT * FROM orders)") == "read"


def test_classify_mutations_as_write():
    assert _classify_query("INSERT INTO orders (customer_id) VALUES (1);") == "write"
    assert _classify_query("UPDATE orders SET status = 'completed' WHERE id = 1;") == "write"
    assert _classify_query("DELETE FROM orders WHERE id = 1;") == "write"
    assert _classify_query("DROP TABLE orders;") == "write"


def test_classify_cte_with_mutation_as_write():
    """Ensure data-modifying CTEs starting with WITH are strictly identified as write."""
    cte_sql = """
    WITH deleted_orders AS (
        DELETE FROM orders WHERE status = 'cancelled' RETURNING id
    )
    SELECT COUNT(*) FROM deleted_orders;
    """
    assert _classify_query(cte_sql) == "write"


def test_classify_cte_pure_read():
    cte_sql = """
    WITH high_spenders AS (
        SELECT customer_id, SUM(total) as spend FROM orders GROUP BY customer_id
    )
    SELECT * FROM high_spenders WHERE spend > 1000;
    """
    assert _classify_query(cte_sql) == "read"


def test_select_into_classified_as_write():
    """SELECT INTO creates a table, and EXPLAIN ANALYZE bypasses the read-only check for it."""
    assert _classify_query("SELECT * INTO orders_copy FROM orders") == "write"
    assert _classify_query("select id into temp t from orders") == "write"


def test_multiple_statements_rejected():
    with pytest.raises(ValueError, match="Multiple SQL statements"):
        _classify_query("SELECT 1; DROP TABLE customers;")
