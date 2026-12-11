# tests/test_benchmark.py
"""Ticket 7: the benchmark runner."""

import pytest

from src.database.plan_parser import plan_shape
from src.sandbox.benchmark import BenchmarkError, benchmark, coefficient_of_variation
from src.sandbox.manager import SANDBOX_MARKER, SandboxError, get_sandbox_connection
from src.sandbox.sync import ensure_sandbox_ready

SQL = "SELECT * FROM orders WHERE customer_id = 4200"


# ------------------------------------------------------------
# A fake connection with scripted run times (no timing noise)
# ------------------------------------------------------------

class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query, params=None):
        q = str(query)
        self.conn.executed.append((q, params))
        if "shobj_description" in q:                      # sandbox label check
            self._row = (SANDBOX_MARKER if self.conn.marked else None,)
        elif "current_setting" in q:                      # previous timeout
            self._row = ("0",)
        elif q.startswith("EXPLAIN"):
            node = next(self.conn.nodes)
            plan = {"Plan": {"Node Type": node, "Relation Name": "orders"},
                    "Execution Time": next(self.conn.times)}
            self._row = ([plan],)
        else:                                             # SAVEPOINT, set_config, ...
            self._row = None

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, times, marked=True, nodes=None):
        self.times = iter(times)
        self.nodes = iter(nodes or ["Seq Scan"] * len(times))
        self.marked = marked
        self.executed = []

    def cursor(self):
        return _FakeCursor(self)

    def statements(self):
        return [q for q, _ in self.executed]


# ------------------------------------------------------------
# Measuring
# ------------------------------------------------------------

def test_warmup_runs_are_excluded():
    conn = _FakeConn([100.0, 90.0, 10.0, 11.0, 12.0])     # first two = cold start
    r = benchmark(conn, SQL, trials=3, warmup=2)
    assert r.trials_ms == [10.0, 11.0, 12.0]
    assert r.median_ms == 11.0
    assert (r.min_ms, r.max_ms) == (10.0, 12.0)
    assert r.warmup_runs == 2


def test_median_ignores_one_odd_run():
    r = benchmark(_FakeConn([10.0, 10.0, 500.0, 10.0, 10.0]), SQL, trials=5, warmup=0)
    assert r.median_ms == 10.0


def test_uses_explain_analyze_with_timing_off():
    conn = _FakeConn([5.0])
    benchmark(conn, SQL, trials=1, warmup=0)
    explain = next(q for q in conn.statements() if q.startswith("EXPLAIN"))
    assert "ANALYZE" in explain and "TIMING OFF" in explain


def test_runs_inside_callers_transaction_without_ending_it():
    """Ticket 8 needs: create index -> benchmark -> undo, all in ONE transaction."""
    conn = _FakeConn([5.0, 5.0])
    benchmark(conn, SQL, trials=1, warmup=1)
    statements = conn.statements()
    assert any(q.startswith("SAVEPOINT") for q in statements)
    assert any(q.startswith("RELEASE SAVEPOINT") for q in statements)
    assert not any(q in ("COMMIT", "ROLLBACK") for q in statements)
    # timeout set for the benchmark, then the caller's value ("0") restored
    timeout_values = [p[0] for q, p in conn.executed if "set_config" in q]
    assert timeout_values[-1] == "0"


# ------------------------------------------------------------
# Noise
# ------------------------------------------------------------

def test_coefficient_of_variation():
    assert coefficient_of_variation([17.0, 17.1, 17.2, 16.9, 17.3]) < 0.01   # very stable
    assert coefficient_of_variation([9.0, 31.0, 17.1, 12.0, 25.0]) > 0.4     # very noisy
    assert coefficient_of_variation([5.0]) == 0.0                            # nothing to compare


def test_noisy_runs_are_flagged():
    r = benchmark(_FakeConn([10.0, 30.0, 10.0, 30.0, 10.0]), SQL, trials=5, warmup=0)
    assert r.stable is False
    assert any("Unstable measurement" in w for w in r.warnings)


def test_tiny_absolute_wobble_counts_as_stable():
    """0.01 vs 0.03 ms is ~50% relative noise but meaningless in absolute terms."""
    r = benchmark(_FakeConn([0.01, 0.03, 0.01, 0.03, 0.01]), SQL, trials=5, warmup=0)
    assert r.cv > 0.25
    assert r.stable is True


def test_plan_change_between_runs_is_flagged():
    conn = _FakeConn([5.0, 5.0, 5.0], nodes=["Seq Scan", "Index Scan", "Seq Scan"])
    r = benchmark(conn, SQL, trials=3, warmup=0)
    assert r.plan_changed is True
    assert any("different plans" in w for w in r.warnings)


# ------------------------------------------------------------
# Safety: refused BEFORE the query runs
# ------------------------------------------------------------

def test_write_query_refused_before_anything_runs():
    conn = _FakeConn([5.0])
    with pytest.raises(BenchmarkError, match="Only read queries"):
        benchmark(conn, "DELETE FROM orders WHERE id = 1")
    assert conn.executed == []


def test_non_sandbox_connection_refused():
    conn = _FakeConn([5.0], marked=False)
    with pytest.raises(SandboxError, match="not labelled"):
        benchmark(conn, SQL)
    assert not any(q.startswith("EXPLAIN") for q in conn.statements())


def test_invalid_trial_counts_rejected():
    with pytest.raises(ValueError):
        benchmark(_FakeConn([]), SQL, trials=0)


# ------------------------------------------------------------
# plan_shape
# ------------------------------------------------------------

def test_plan_shape_summarizes_structure():
    raw = [{"Plan": {
        "Node Type": "Bitmap Heap Scan", "Relation Name": "orders",
        "Plans": [{"Node Type": "Bitmap Index Scan", "Index Name": "idx_orders_status"}],
    }}]
    assert plan_shape(raw) == (
        "Bitmap Heap Scan on orders -> Bitmap Index Scan using idx_orders_status"
    )
    assert plan_shape([{}]) == ""


# ------------------------------------------------------------
# Live: the real sandbox
# ------------------------------------------------------------

@pytest.fixture
def ready_sandbox(both_dbs):
    """Sandbox holding a verified copy of the lab (copies it if needed)."""
    ensure_sandbox_ready()


def test_live_benchmark(ready_sandbox):
    with get_sandbox_connection() as conn:
        r = benchmark(conn, SQL, trials=5, warmup=2)
        conn.rollback()
    assert len(r.trials_ms) == 5
    assert r.min_ms <= r.median_ms <= r.max_ms
    assert r.plan_shape == "Seq Scan on orders"


def test_live_index_speeds_up_query_and_is_undone(ready_sandbox):
    """Preview of Ticket 8: before -> CREATE INDEX -> after, then roll back."""
    with get_sandbox_connection() as conn:
        before = benchmark(conn, SQL)
        with conn.cursor() as cur:
            cur.execute("CREATE INDEX fq_test_idx ON orders (customer_id)")
            cur.execute("ANALYZE orders")
        after = benchmark(conn, SQL)
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('fq_test_idx')")
            index_left_behind = cur.fetchone()[0]

    assert after.max_ms < before.min_ms          # every "after" run beat every "before" run
    assert "fq_test_idx" in after.plan_shape     # and the plan really used the new index
    assert index_left_behind is None             # rollback undid it


def test_live_lab_connection_refused(db_conn):
    with pytest.raises(SandboxError, match="not labelled"):
        benchmark(db_conn, SQL)


def test_live_timeout_leaves_transaction_usable(ready_sandbox):
    with get_sandbox_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT current_setting('statement_timeout')")
            original_timeout = cur.fetchone()[0]

        with pytest.raises(BenchmarkError, match="too slow to benchmark"):
            benchmark(conn, "SELECT pg_sleep(1)", trials=1, warmup=0, timeout_ms=100)

        # Thanks to the savepoint, the transaction still works...
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone()[0] == 1
            # ...and our temporary timeout was undone
            cur.execute("SELECT current_setting('statement_timeout')")
            assert cur.fetchone()[0] == original_timeout
        conn.rollback()
