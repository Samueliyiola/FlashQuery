# tests/test_hypothetical.py
"""Ticket 10: the HypoPG pre-check ("would the planner use this index?")."""

import psycopg
import pytest

from src.database.plan_parser import plan_total_cost
from src.sandbox.hypothetical import hypopg_available, hypothetical_check
from src.sandbox.manager import get_sandbox_connection

SQL = "SELECT * FROM orders WHERE customer_id = 4200"
GOOD_INDEX = "CREATE INDEX idx_orders_customer_id ON orders USING btree (customer_id)"


def _hypothetical_index_count(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM hypopg_list_indexes")
        return cur.fetchone()[0]


# ------------------------------------------------------------
# No database
# ------------------------------------------------------------

def test_plan_total_cost():
    assert plan_total_cost([{"Plan": {"Node Type": "Seq Scan", "Total Cost": 2053.0}}]) == 2053.0
    assert plan_total_cost([{"Plan": {"Node Type": "Seq Scan"}}]) is None
    assert plan_total_cost([{}]) is None


class _FailingCursor:
    """hypopg_create_index fails: records every statement."""
    def __init__(self, executed):
        self.executed = executed

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        self.executed.append(str(query))
        if "hypopg_create_index" in str(query):
            raise RuntimeError("column \"nope\" does not exist")

    def fetchone(self):
        return ([{"Plan": {"Node Type": "Seq Scan", "Total Cost": 1.0}}],)


class _FailingConn:
    def __init__(self):
        self.executed = []

    def cursor(self):
        return _FailingCursor(self.executed)


def test_cleanup_runs_even_when_hypopg_fails():
    """ROLLBACK doesn't remove hypothetical indexes, so hypopg_reset() must
    run on every path, AFTER the transaction is made usable again."""
    conn = _FailingConn()
    with pytest.raises(RuntimeError, match="does not exist"):
        hypothetical_check(conn, SQL, GOOD_INDEX)
    statements = conn.executed
    assert statements[-1] == "SELECT hypopg_reset()"
    assert statements.index("ROLLBACK TO SAVEPOINT flashquery_hypothetical") < len(statements) - 1
    assert not any(s in ("COMMIT", "ROLLBACK") for s in statements)   # caller's transaction untouched


# ------------------------------------------------------------
# Live: sandbox
# ------------------------------------------------------------

def test_live_hypopg_is_installed(ready_sandbox):
    with get_sandbox_connection() as conn:
        assert hypopg_available(conn)


def test_live_useful_index_would_be_used(ready_sandbox):
    with get_sandbox_connection() as conn:
        h = hypothetical_check(conn, SQL, GOOD_INDEX)
        left_over = _hypothetical_index_count(conn)
        conn.rollback()

    assert h.would_use
    assert "btree_orders_customer_id" in h.index_name
    assert h.index_name in h.plan_shape
    assert h.cost_after < h.cost_before               # the planner expects a big win
    assert h.estimated_size_bytes > 0
    assert left_over == 0                             # nothing left behind


def test_live_useless_index_would_not_be_used(ready_sandbox):
    """total > 10 matches ~98% of rows: a Seq Scan stays cheaper."""
    with get_sandbox_connection() as conn:
        h = hypothetical_check(
            conn, "SELECT * FROM orders WHERE total > 10",
            "CREATE INDEX idx_orders_total ON orders USING btree (total)",
        )
        conn.rollback()

    assert not h.would_use
    assert h.plan_shape == "Seq Scan on orders"
    assert h.cost_after == h.cost_before


def test_live_failure_leaves_connection_usable_and_clean(ready_sandbox):
    with get_sandbox_connection() as conn:
        with pytest.raises(psycopg.Error):
            hypothetical_check(conn, SQL, "CREATE INDEX idx_x ON orders USING btree (no_such_column)")
        assert _hypothetical_index_count(conn) == 0   # the transaction still works, and is clean
        conn.rollback()


# ------------------------------------------------------------
# Live: lab, read-only (the finding that makes production use possible later)
# ------------------------------------------------------------

def test_live_works_in_a_read_only_transaction_on_the_lab(db_conn):
    with db_conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
    h = hypothetical_check(db_conn, SQL, GOOD_INDEX)
    assert h.would_use
    assert _hypothetical_index_count(db_conn) == 0
    with db_conn.cursor() as cur:                     # and no real index appeared
        cur.execute("SELECT to_regclass('idx_orders_customer_id')")
        assert cur.fetchone()[0] is None
