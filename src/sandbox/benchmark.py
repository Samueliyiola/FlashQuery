# src/sandbox/benchmark.py
"""Measure how long a query takes, reliably.

One run of a query is not a measurement: the first run is slow (data not
in memory yet) and later runs wobble with whatever else the machine is
doing. This module turns noisy runs into one trustworthy number:

    1. Safety       read queries only, sandbox only
    2. Warm-up      run a few times, throw the results away
    3. Measure      run N times, keep EVERY time
    4. Summarise    median (the headline number) + how much runs disagreed

Ticket 8 compares a "before" and "after" benchmark to decide whether an
index helps, so everything here is about making that comparison fair.
"""

import statistics
from typing import Any, List, Optional

import psycopg
from psycopg import Connection

from src.core.config import config
from src.core.models import BenchmarkResult
from src.database.explain import classify_query, validate_sql
from src.database.plan_parser import plan_shape
from src.sandbox.manager import require_marked_sandbox

# Runs that disagree by more than this (stdev / mean) make the median
# untrustworthy: e.g. 9, 31, 17, 12, 25 ms has the same median as
# 17.0, 17.1, 17.2, 16.9, 17.3 ms, but means far less.
#
# Calibrated on the dev machine (Docker Desktop on Windows): a ~10 ms seq
# scan typically varied 8-37% run to run (median ~20%) even after 10
# warm-up runs. 10% would flag nearly every measurement there, and a
# warning that always fires gets ignored. Tune for quieter hardware.
MAX_CV = 0.25

# Below this absolute spread (stdev, in ms) runs count as stable whatever
# the percentage: for a 0.05 ms query, a meaningless 0.01 ms wobble is
# already 20%.
NOISE_FLOOR_MS = 0.1

_SAVEPOINT = "flashquery_benchmark"


class BenchmarkError(Exception):
    """The query can't be benchmarked (not a read query, or too slow)."""


# ============================================================
# HELPERS
# ============================================================

def coefficient_of_variation(times: List[float]) -> float:
    """stdev / mean: how much runs disagree, as a fraction of the typical time.

    Dividing by the mean makes it fair across fast and slow queries: a 2 ms
    wobble is huge for a 4 ms query but tiny for a 2,000 ms one.
    Uses the sample standard deviation (n - 1), the usual choice for a
    handful of measurements. Fewer than 2 runs -> 0.0 (nothing to compare).
    """
    if len(times) < 2:
        return 0.0
    mean = statistics.mean(times)
    if mean == 0:
        return 0.0
    return statistics.stdev(times) / mean


def _explain_sql(sql: str) -> str:
    # ANALYZE: really run the query and report its Execution Time.
    # TIMING OFF: don't time every plan node. That per-node timing slows the
    #   query itself (sometimes noticeably); we only need the total time and
    #   the plan's shape, which TIMING OFF still provides.
    return f"EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) {sql.strip().rstrip(';')}"


def _run_once(cur: psycopg.Cursor, explain_sql: str) -> "tuple[float, Any]":
    """Run the query once. Returns (execution time in ms, raw plan JSON)."""
    cur.execute(explain_sql)
    raw_plan = cur.fetchone()[0]
    return float(raw_plan[0]["Execution Time"]), raw_plan


# ============================================================
# PUBLIC API
# ============================================================

def benchmark(
    conn: Connection,
    sql: str,
    trials: Optional[int] = None,
    warmup: Optional[int] = None,
    timeout_ms: Optional[int] = None,
) -> BenchmarkResult:
    """Benchmark a read query on the sandbox.

    Works INSIDE the caller's transaction and never commits or rolls it
    back: Ticket 8 wraps "create index -> benchmark -> undo" in one
    transaction. A savepoint keeps that transaction usable even if the
    query times out.

    Defaults come from config (BENCHMARK_TRIALS, BENCHMARK_WARMUP,
    BENCHMARK_TIMEOUT_MS).

    Raises:
        ValueError     -- empty SQL, multiple statements, or bad trial counts
        BenchmarkError -- not a read query, or a run exceeded the timeout
        SandboxError   -- `conn` is not the labelled sandbox
    """
    trials = config.benchmark_trials if trials is None else trials
    warmup = config.benchmark_warmup if warmup is None else warmup
    timeout_ms = config.benchmark_timeout_ms if timeout_ms is None else timeout_ms
    if trials < 1 or warmup < 0 or timeout_ms < 1:
        raise ValueError("Need trials >= 1, warmup >= 0 and timeout_ms >= 1")

    # 1. Safety, cheapest checks first
    validate_sql(sql)
    query_type = classify_query(sql)
    if query_type != "read":
        raise BenchmarkError(
            f"Only read queries can be benchmarked (this one is classified '{query_type}')."
        )
    require_marked_sandbox(conn)     # runs the query many times: sandbox only

    explain_sql = _explain_sql(sql)
    times: List[float] = []
    shapes: List[str] = []
    raw_plan: Any = None

    with conn.cursor() as cur:
        # Remember the current timeout so we can restore it afterwards
        cur.execute("SELECT current_setting('statement_timeout')")
        previous_timeout = cur.fetchone()[0]

        # Checkpoint inside the caller's transaction
        cur.execute(f"SAVEPOINT {_SAVEPOINT}")
        try:
            # set_config(..., true) = like SET LOCAL: only for this transaction
            cur.execute(
                "SELECT set_config('statement_timeout', %s, true)", (f"{timeout_ms}ms",)
            )

            # 2. Warm-up: load data into memory; results thrown away
            for _ in range(warmup):
                _run_once(cur, explain_sql)

            # 3. Measure
            for _ in range(trials):
                elapsed_ms, raw_plan = _run_once(cur, explain_sql)
                times.append(elapsed_ms)
                shapes.append(plan_shape(raw_plan))

            # Put the caller's timeout back, then drop the checkpoint
            cur.execute("SELECT set_config('statement_timeout', %s, true)", (previous_timeout,))
            cur.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")

        except psycopg.errors.QueryCanceled:
            # Timeout: undo back to the checkpoint so the caller's transaction
            # is usable again (this also undoes our timeout setting)
            cur.execute(f"ROLLBACK TO SAVEPOINT {_SAVEPOINT}")
            cur.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")
            raise BenchmarkError(
                f"Query exceeded the benchmark timeout of {timeout_ms:,} ms per run: "
                "too slow to benchmark."
            ) from None
        except Exception:
            cur.execute(f"ROLLBACK TO SAVEPOINT {_SAVEPOINT}")
            cur.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")
            raise

    # 4. Summarise
    cv = coefficient_of_variation(times)
    spread_ms = statistics.stdev(times) if len(times) >= 2 else 0.0
    # Stable if the runs agree in relative terms OR the absolute wobble is tiny
    stable = cv <= MAX_CV or spread_ms <= NOISE_FLOOR_MS
    plan_changed = len(set(shapes)) > 1

    warnings: List[str] = []
    if not stable:
        warnings.append(
            f"Unstable measurement: runs varied by {cv:.0%} (limit {MAX_CV:.0%}, "
            f"stdev {spread_ms:.2f} ms). The median may not be reliable."
        )
    if plan_changed:
        warnings.append(
            "PostgreSQL used different plans across runs: "
            + " | ".join(sorted(set(shapes)))
        )

    return BenchmarkResult(
        sql=sql,
        trials_ms=[round(t, 3) for t in times],
        median_ms=round(statistics.median(times), 3),
        min_ms=round(min(times), 3),
        max_ms=round(max(times), 3),
        cv=round(cv, 4),
        stable=stable,
        plan_shape=shapes[-1],
        plan_changed=plan_changed,
        warmup_runs=warmup,
        raw_plan=raw_plan,
        warnings=warnings,
    )
