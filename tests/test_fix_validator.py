# tests/test_fix_validator.py
"""Ticket 8: the fix validator."""

import statistics

import pytest
from psycopg.pq import TransactionStatus

from src.core.config import config
from src.core.models import BenchmarkResult
from src.database.plan_parser import indexes_in_plan
from src.sandbox import fix_validator
from src.sandbox.fix_validator import (
    FixNotAllowed,
    check_fix_sql,
    decide,
    validate_fix,
)
from src.sandbox.manager import SandboxError, get_sandbox_connection

SQL = "SELECT * FROM orders WHERE customer_id = 4200"
GOOD_FIX = "CREATE INDEX fq_val_customer ON orders (customer_id)"


# ------------------------------------------------------------
# Allow-list (no database)
# ------------------------------------------------------------

def test_plain_create_index_is_allowed_and_rebuilt():
    fix = check_fix_sql("create   index Idx_Orders_Customer_ID on Orders (Customer_ID);")
    assert fix.kind == "index"
    assert fix.index_name == "idx_orders_customer_id"     # lower-cased, like PostgreSQL does
    assert fix.table == "orders"
    assert fix.columns == ["customer_id"]
    # What runs is OUR canonical SQL, not the original text
    assert fix.sql == "CREATE INDEX idx_orders_customer_id ON orders USING btree (customer_id)"


def test_multi_column_schema_and_method_are_allowed():
    fix = check_fix_sql(
        "CREATE INDEX idx_o ON public.orders USING hash (status)"
    )
    assert (fix.table, fix.columns) == ("public.orders", ["status"])
    fix = check_fix_sql("CREATE INDEX idx_o2 ON orders (customer_id, created_at desc nulls last)")
    assert fix.columns == ["customer_id", "created_at"]
    assert fix.sql.endswith("(customer_id, created_at DESC NULLS LAST)")


def test_analyze_is_recognised():
    fix = check_fix_sql("ANALYZE orders;")
    assert (fix.kind, fix.table, fix.sql) == ("analyze", "orders", "ANALYZE orders")


@pytest.mark.parametrize("sql, reason", [
    ("", "empty"),
    ("DROP TABLE orders", "Only 'CREATE INDEX"),
    ("DELETE FROM orders WHERE id = 1", "Only 'CREATE INDEX"),
    ("CREATE UNIQUE INDEX u ON orders (customer_id)", "UNIQUE"),
    ("CREATE INDEX CONCURRENTLY c ON orders (customer_id)", "CONCURRENTLY"),
    ("CREATE INDEX IF NOT EXISTS c ON orders (customer_id)", "IF NOT EXISTS"),
    ("CREATE INDEX a ON orders (customer_id); DROP TABLE orders", "one statement"),
    ("CREATE INDEX a ON orders (customer_id) -- sneaky", "Comments"),
    ("CREATE INDEX a ON orders (customer_id) /* sneaky */", "Comments"),
    ("CREATE INDEX ON orders (customer_id)", "unnamed"),               # no name to look for
    ("CREATE INDEX a ON orders (lower(status))", "expression"),
    ("CREATE INDEX a ON orders (customer_id) WHERE total > 10", "partial"),
    ('CREATE INDEX "A" ON orders (customer_id)', "quoted"),
    ("CREATE INDEX a ON orders USING magic (customer_id)", "Unknown index type"),
])
def test_disallowed_fixes_are_refused_with_a_reason(sql, reason):
    with pytest.raises(FixNotAllowed, match=reason):
        check_fix_sql(sql)


# ------------------------------------------------------------
# The decision (no database)
# ------------------------------------------------------------

def _bench(times, shape="Seq Scan on orders"):
    return BenchmarkResult(
        sql=SQL, trials_ms=times, median_ms=statistics.median(times),
        min_ms=min(times), max_ms=max(times), cv=0.0, stable=True,
        plan_shape=shape, plan_changed=False, warmup_runs=0,
    )


BEFORE = _bench([7.0, 10.8, 11.0, 11.1, 8.9])


def test_clear_win_is_accepted():
    after = _bench([0.06, 0.05, 0.048, 0.044, 0.046], "Bitmap Index Scan using idx")
    status, code, message = decide(BEFORE, after, index_used=True, index_name="idx")
    assert (status, code) == ("accepted", None)
    assert "faster" in message


def test_unused_index_is_rejected_even_if_timing_improved():
    """Faster but the index wasn't used: the speed-up is noise, not the fix."""
    after = _bench([1.0, 1.1, 1.2])
    status, code, _ = decide(BEFORE, after, index_used=False, index_name="idx")
    assert (status, code) == ("rejected", "index_not_used")


def test_small_gain_is_rejected():
    after = _bench([9.0, 9.5, 9.8])                      # ~12% faster
    assert decide(BEFORE, after, True, "idx")[:2] == ("rejected", "not_faster")


def test_slower_is_rejected():
    after = _bench([14.0, 15.0, 16.0])
    status, code, message = decide(BEFORE, after, True, "idx")
    assert (status, code) == ("rejected", "not_faster")
    assert "slower" in message


def test_overlapping_ranges_are_rejected():
    """Median 40% better, but one 'after' run was slower than a 'before' run."""
    after = _bench([6.0, 6.2, 6.5, 6.6, 7.5])
    assert decide(BEFORE, after, True, "idx")[:2] == ("rejected", "ranges_overlap")


def test_indexes_in_plan_finds_nested_index_nodes():
    raw = [{"Plan": {
        "Node Type": "Bitmap Heap Scan", "Relation Name": "orders",
        "Plans": [{"Node Type": "Bitmap Index Scan", "Index Name": "idx_a"}],
    }}]
    assert indexes_in_plan(raw) == ["idx_a"]
    assert indexes_in_plan([{"Plan": {"Node Type": "Seq Scan"}}]) == []
    assert indexes_in_plan([{}]) == []


# ------------------------------------------------------------
# Verdicts that need no database at all
# ------------------------------------------------------------

class _Untouchable:
    """A 'connection' that fails the test if anything uses it."""
    def __getattr__(self, name):
        raise AssertionError(f"connection was used ({name}) but shouldn't have been")


def test_disallowed_fix_is_rejected_without_touching_the_database():
    r = validate_fix(_Untouchable(), SQL, "DROP TABLE orders")
    assert (r.status, r.reason_code) == ("rejected", "not_allowed")
    assert r.before is None and not r.accepted


def test_analyze_fix_cannot_be_validated():
    r = validate_fix(_Untouchable(), SQL, "ANALYZE orders")
    assert (r.status, r.reason_code) == ("cannot_validate", "analyze_not_measurable")


def test_write_query_cannot_be_validated():
    r = validate_fix(_Untouchable(), "DELETE FROM orders WHERE customer_id = 1", GOOD_FIX)
    assert (r.status, r.reason_code) == ("cannot_validate", "not_a_read_query")


class _Info:
    def __init__(self, status):
        self.transaction_status = status


class _ConnState:
    def __init__(self, autocommit=False, status=TransactionStatus.IDLE):
        self.autocommit = autocommit
        self.info = _Info(status)


def test_autocommit_connection_is_refused():
    """With autocommit on, CREATE INDEX would be saved instead of rolled back."""
    with pytest.raises(ValueError, match="autocommit OFF"):
        validate_fix(_ConnState(autocommit=True), SQL, GOOD_FIX)


def test_connection_mid_transaction_is_refused():
    """Our final rollback would throw away the caller's work."""
    with pytest.raises(ValueError, match="no transaction in progress"):
        validate_fix(_ConnState(status=TransactionStatus.INTRANS), SQL, GOOD_FIX)


# ------------------------------------------------------------
# Live: the real sandbox
# ------------------------------------------------------------

def _index_exists(conn, name):
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)", (name,))
        exists = cur.fetchone()[0] is not None
    conn.rollback()
    return exists


def test_live_good_index_is_accepted_and_undone(ready_sandbox):
    with get_sandbox_connection() as conn:
        r = validate_fix(conn, SQL, GOOD_FIX)
        left_behind = _index_exists(conn, "fq_val_customer")

    assert r.status == "accepted", r.message
    assert r.index_used
    assert r.before.plan_shape == "Seq Scan on orders"
    assert "fq_val_customer" in r.after.plan_shape
    assert r.after.max_ms < r.before.min_ms
    assert r.speedup > 1 and r.improvement_pct >= 20
    assert r.index_size_bytes > 0
    assert not left_behind                       # the rollback removed it
    assert r.hypothetical is not None and r.hypothetical.would_use   # T10 pre-check passed first


USELESS_QUERY = "SELECT * FROM orders WHERE total > 10"      # ~98% of rows: Seq Scan stays cheaper
USELESS_FIX = "CREATE INDEX fq_val_total ON orders (total)"


def test_live_useless_index_is_rejected_by_the_planner_check(ready_sandbox):
    """Ticket 10: rejected in milliseconds, before any real index is built."""
    with get_sandbox_connection() as conn:
        r = validate_fix(conn, USELESS_QUERY, USELESS_FIX)
        left_behind = _index_exists(conn, "fq_val_total")

    assert (r.status, r.reason_code) == ("rejected", "index_not_used"), r.message
    assert "no real index was built" in r.message
    assert r.hypothetical is not None and not r.hypothetical.would_use
    assert r.before is None and r.after is None  # the expensive part never ran
    assert not r.index_used
    assert not left_behind


def test_live_useless_index_rejected_by_measurement_when_precheck_off(ready_sandbox, monkeypatch):
    """With the pre-check off, the Ticket 8 path (build + measure) still catches it."""
    monkeypatch.setattr(config, "hypopg_precheck", False)
    with get_sandbox_connection() as conn:
        r = validate_fix(conn, USELESS_QUERY, USELESS_FIX)

    assert (r.status, r.reason_code) == ("rejected", "index_not_used"), r.message
    assert r.hypothetical is None
    assert r.before is not None and r.after is not None


def test_live_missing_hypopg_skips_precheck_with_warning(ready_sandbox, monkeypatch):
    monkeypatch.setattr(fix_validator, "hypopg_available", lambda conn: False)
    with get_sandbox_connection() as conn:
        r = validate_fix(conn, SQL, GOOD_FIX)

    assert r.status == "accepted", r.message     # the real test still runs
    assert r.hypothetical is None
    assert any("HypoPG is not installed" in w for w in r.warnings)


def test_live_unknown_column_fails_at_the_planner_check(ready_sandbox):
    with get_sandbox_connection() as conn:
        r = validate_fix(conn, SQL, "CREATE INDEX fq_val_bad ON orders (no_such_column)")
        with conn.cursor() as cur:               # connection still healthy
            cur.execute("SELECT 1")
            assert cur.fetchone()[0] == 1

    assert (r.status, r.reason_code) == ("rejected", "fix_failed")
    assert "planner check" in r.message and "no_such_column" in r.message
    assert r.before is None


def test_live_failing_fix_is_rejected_and_connection_stays_usable(ready_sandbox):
    """idx_orders_status already exists in the lab copy -> CREATE INDEX fails."""
    with get_sandbox_connection() as conn:
        r = validate_fix(conn, SQL, "CREATE INDEX idx_orders_status ON orders (customer_id)")
        assert (r.status, r.reason_code) == ("rejected", "fix_failed")
        assert "already exists" in r.message
        assert r.before is not None              # we measured before the failure
        with conn.cursor() as cur:               # the rollback left the connection healthy
            cur.execute("SELECT 1")
            assert cur.fetchone()[0] == 1


def test_live_lab_connection_refused(db_conn):
    with pytest.raises(SandboxError, match="not labelled"):
        validate_fix(db_conn, SQL, GOOD_FIX)
    assert not _index_exists(db_conn, "fq_val_customer")
