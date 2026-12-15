# tests/test_pipeline.py
"""Tests for Ticket 4 (pipeline, reporter, run log, CLI) and Ticket 9
(sandbox validation wired into all of them)."""

import json
from contextlib import contextmanager

import psycopg
import pytest
from click.testing import CliRunner

from src.analyzer.reporter import format_report
from src.cli.main import main
from src.core import pipeline
from src.core.config import config
from src.core.models import (
    AnalysisResult,
    BenchmarkResult,
    Candidate,
    Diagnosis,
    HypotheticalResult,
    PlanNode,
    SyncResult,
    TableInfo,
    ValidationResult,
)
from src.core.pipeline import result_to_dict, run_analysis, save_run_log, validate_candidate


@pytest.fixture
def sample_result():
    """A hand-built result, so reporter/log tests don't need a database."""
    node = PlanNode(
        node_type="Seq Scan", relation_name="orders", plan_rows=100_000,
        actual_rows=14, actual_loops=1, exclusive_time_ms=20.0, time_pct=100.0,
        filter_condition="(customer_id = 4200)", rows_removed_by_filter=99_986,
    )
    return AnalysisResult(
        sql="SELECT * FROM orders WHERE customer_id = 4200",
        query_type="read",
        raw_plan=[{"Plan": {"Node Type": "Seq Scan"}, "Execution Time": 20.5}],
        nodes=[node],
        bottleneck_summary="Seq Scan on orders (14 rows, 20.00 ms exclusive, 100.0% of query)",
        tables={"orders": TableInfo("orders", 100_000, {"orders_pkey": ["id"]}, {"customer_id": 9855})},
        diagnosis=Diagnosis(
            problem="missing_index", table="orders", columns=["customer_id"],
            rows_estimated=100_000, current_plan_summary="Seq Scan on orders",
            suggested_fix_description="Create B-Tree index on orders(customer_id)",
            bottleneck_node=node,
        ),
        candidate=Candidate(
            type="index", sql="CREATE INDEX idx_orders_customer_id ON orders (customer_id);",
            reasoning="Seq scan filters out almost every row.", confidence=0.95,
        ),
        planning_time_ms=0.4,
        execution_time_ms=20.5,
    )


@pytest.fixture
def tmp_log_dir(tmp_path, monkeypatch):
    """Send run logs to a temp folder so tests don't fill the real logs/."""
    monkeypatch.setattr(config, "log_dir", str(tmp_path))
    return tmp_path


# ------------------------------------------------------------
# Reporter
# ------------------------------------------------------------

def test_report_shows_fix_and_validation_warning(sample_result):
    text = format_report(sample_result)
    assert "DIAGNOSIS: missing_index" in text
    assert "CREATE INDEX idx_orders_customer_id ON orders (customer_id);" in text
    assert "confidence 95%" in text
    assert "Not validated" in text          # must never present an untested fix as proven
    assert "RAW PLAN" not in text           # details only with --verbose


def test_report_without_candidate(sample_result):
    sample_result.candidate = None
    text = format_report(sample_result)
    assert "NO RULE-BASED FIX FOUND" in text
    assert "CREATE INDEX" not in text


def test_verbose_report_includes_details(sample_result):
    text = format_report(sample_result, verbose=True)
    assert "PLAN NODES" in text
    assert "TABLE FACTS" in text
    assert "RAW PLAN" in text


def test_report_is_plain_ascii(sample_result):
    """Emoji/box characters can crash output on some Windows consoles."""
    format_report(sample_result, verbose=True).encode("ascii")


# ------------------------------------------------------------
# Run log
# ------------------------------------------------------------

def test_run_log_is_valid_json(sample_result, tmp_path):
    path = save_run_log(sample_result, str(tmp_path))
    data = json.loads(path.read_text(encoding="utf-8"))

    assert path.parent.name == "runs"
    assert data["sql"] == sample_result.sql
    assert data["candidate"]["sql"].startswith("CREATE INDEX")
    assert data["tables"]["orders"]["row_count"] == 100_000
    assert "bottleneck_node" not in data["diagnosis"]   # summarized, not dumped


def test_run_logs_never_overwrite_each_other(sample_result, tmp_path):
    paths = {save_run_log(sample_result, str(tmp_path)) for _ in range(5)}
    assert len(paths) == 5


def test_result_to_dict_handles_missing_candidate(sample_result):
    sample_result.candidate = None
    assert result_to_dict(sample_result)["candidate"] is None


# ------------------------------------------------------------
# Ticket 9: validation in the report and the run log
# ------------------------------------------------------------

def _bench(times, shape):
    return BenchmarkResult(
        sql="q", trials_ms=times, median_ms=sorted(times)[len(times) // 2],
        min_ms=min(times), max_ms=max(times), cv=0.1, stable=True,
        plan_shape=shape, plan_changed=False, warmup_runs=2,
        raw_plan=[{"Plan": {"Node Type": "big plan"}}],
    )


def _accepted():
    return ValidationResult(
        fix_sql="CREATE INDEX idx_orders_customer_id ON orders (customer_id);",
        status="accepted", reason_code=None,
        message="122.3x faster (median 11.739 -> 0.096 ms). Index size: 920.0 kB.",
        before=_bench([11.6, 17.8, 12.6, 8.1, 11.7], "Seq Scan on orders"),
        after=_bench([0.171, 0.091, 0.094, 0.13, 0.096],
                     "Bitmap Heap Scan on orders -> Bitmap Index Scan using idx_orders_customer_id"),
        improvement_pct=99.2, speedup=122.3, index_used=True, index_size_bytes=942_080,
    )


def test_report_shows_accepted_validation(sample_result):
    sample_result.validation = _accepted()
    text = format_report(sample_result)
    assert "VALIDATION (sandbox): ACCEPTED" in text
    assert "122.3x faster" in text
    assert "Before  median 11.70 ms" in text           # >= 1 ms: 2 decimals
    assert "After   median 0.096 ms" in text           # < 1 ms: 3 decimals
    assert "Bitmap Index Scan using idx_orders_customer_id" in text
    assert "Not validated" not in text
    assert "Do not apply" not in text


def test_report_shows_rejection_with_reason_and_warning(sample_result):
    sample_result.validation = ValidationResult(
        fix_sql="CREATE INDEX idx_orders_total ON orders (total)",
        status="rejected", reason_code="index_not_used",
        message="PostgreSQL did not use idx_orders_total.",
        before=_bench([15.0, 16.0, 17.0], "Seq Scan on orders"),
        after=_bench([18.0, 20.0, 27.0], "Seq Scan on orders"),
    )
    text = format_report(sample_result)
    assert "VALIDATION (sandbox): REJECTED (index_not_used)" in text
    assert "Do not apply this fix" in text


def test_report_shows_planner_check(sample_result):
    sample_result.validation = ValidationResult(
        fix_sql="CREATE INDEX idx_orders_total ON orders (total)",
        status="rejected", reason_code="index_not_used",
        message="PostgreSQL's planner would not use this index (no real index was built).",
        hypothetical=HypotheticalResult(
            would_use=False, index_name="<13625>btree_orders_total",
            cost_before=2053.0, cost_after=2053.0, plan_shape="Seq Scan on orders",
            estimated_size_bytes=2_318_336,
        ),
    )
    text = format_report(sample_result)
    assert "Planner check (HypoPG): would NOT use the index" in text
    assert "est. cost 2,053 -> 2,053" in text
    assert "est. size 2.2 MB" in text
    assert "Before" not in text                         # nothing was built or measured
    assert "Do not apply this fix" in text


def test_report_shows_cannot_validate_without_benchmarks(sample_result):
    sample_result.validation = ValidationResult(
        fix_sql="ANALYZE orders", status="cannot_validate",
        reason_code="analyze_not_measurable", message="Stats are always fresh in the sandbox.",
    )
    text = format_report(sample_result)
    assert "COULD NOT VALIDATE (analyze_not_measurable)" in text
    assert "Before" not in text                         # nothing was measured
    assert "before applying it" in text                 # still warns


def test_report_explains_why_validation_was_skipped(sample_result):
    sample_result.validation_skipped = "the sandbox is unavailable (connection refused)"
    text = format_report(sample_result)
    assert "Not validated: the sandbox is unavailable (connection refused)." in text


def test_report_mentions_a_fresh_sandbox_copy(sample_result):
    sample_result.validation = _accepted()
    sample_result.sync = SyncResult(tables={"public.orders": 100_000, "public.customers": 10_000},
                                    index_count=5, duration_s=1.84)
    assert "re-copied from the lab: 2 tables in 1.8 s" in format_report(sample_result)


def test_report_with_validation_is_plain_ascii(sample_result):
    sample_result.validation = _accepted()
    format_report(sample_result, verbose=True).encode("ascii")


def test_run_log_records_validation_without_benchmark_plans(sample_result):
    sample_result.validation = _accepted()
    data = result_to_dict(sample_result)
    v = data["validation"]
    assert v["status"] == "accepted"
    assert v["before"]["trials_ms"] == [11.6, 17.8, 12.6, 8.1, 11.7]   # every trial kept
    assert "raw_plan" not in v["before"] and "raw_plan" not in v["after"]
    assert data["validation_skipped"] is None
    json.dumps(data)                                                  # JSON-friendly


def test_run_log_records_environment_for_reproducibility(sample_result):
    sample_result.postgres_version = "16.4"
    env = result_to_dict(sample_result)["environment"]
    assert env["postgres_version"] == "16.4"
    assert set(env["flashquery"]) == {"commit", "uncommitted_changes"}
    assert env["thresholds"]["min_improvement"] == 0.20
    assert env["thresholds"]["max_cv"] == 0.25
    assert env["thresholds"]["benchmark_trials"] == config.benchmark_trials


# ------------------------------------------------------------
# Ticket 9: validate_candidate (sandbox replaced by fakes)
# ------------------------------------------------------------

def test_no_candidate_means_nothing_to_validate(sample_result, monkeypatch):
    monkeypatch.setattr(pipeline, "ensure_sandbox_ready",
                        lambda: pytest.fail("sandbox used without a candidate"))
    sample_result.candidate = None
    validate_candidate(sample_result)
    assert sample_result.validation is None
    assert "nothing to validate" in sample_result.validation_skipped


def test_sandbox_down_is_a_note_not_a_crash(sample_result, monkeypatch):
    def down():
        raise psycopg.OperationalError("connection refused\nIs the server running?")
    monkeypatch.setattr(pipeline, "ensure_sandbox_ready", down)

    validate_candidate(sample_result)
    assert sample_result.validation is None
    assert sample_result.validation_skipped == "the sandbox is unavailable (connection refused)"


def _fake_sandbox(monkeypatch, calls):
    """Replace sync + connection + validator with recorders."""
    synced = SyncResult(tables={"public.orders": 100_000}, index_count=3, duration_s=1.0)

    def fake_ensure():
        calls.append("ensure")
        return None                                    # already ready: no copy made

    def fake_sync():
        calls.append("sync")
        return synced

    @contextmanager
    def fake_connection():
        yield "sandbox-conn"

    def fake_validate(conn, query_sql, fix_sql):
        calls.append(("validate", conn, query_sql, fix_sql))
        return _accepted()

    monkeypatch.setattr(pipeline, "ensure_sandbox_ready", fake_ensure)
    monkeypatch.setattr(pipeline, "sync_sandbox", fake_sync)
    monkeypatch.setattr(pipeline, "get_sandbox_connection", fake_connection)
    monkeypatch.setattr(pipeline, "validate_fix", fake_validate)
    return synced


def test_validate_candidate_passes_query_and_fix_to_the_validator(sample_result, monkeypatch):
    calls = []
    _fake_sandbox(monkeypatch, calls)
    validate_candidate(sample_result)

    assert calls[0] == "ensure"                         # copy only if needed
    assert calls[1] == ("validate", "sandbox-conn", sample_result.sql, sample_result.candidate.sql)
    assert sample_result.validation.accepted
    assert sample_result.sync is None


def test_force_sync_always_recopies(sample_result, monkeypatch):
    calls = []
    synced = _fake_sandbox(monkeypatch, calls)
    validate_candidate(sample_result, force_sync=True)

    assert calls[0] == "sync" and "ensure" not in calls
    assert sample_result.sync is synced


# ------------------------------------------------------------
# CLI input handling (no database needed)
# ------------------------------------------------------------

def test_cli_without_query_fails_with_help():
    result = CliRunner().invoke(main, [], input="")
    assert result.exit_code == 1
    assert "no SQL query provided" in result.output


def test_cli_rejects_contradictory_sandbox_flags():
    result = CliRunner().invoke(main, ["-q", "SELECT 1", "--no-validate", "--sync-sandbox"])
    assert result.exit_code == 1
    assert "--sync-sandbox has no effect with --no-validate" in result.output


def test_cli_rejects_multiple_statements(tmp_log_dir):
    result = CliRunner().invoke(main, ["-q", "SELECT 1; DROP TABLE orders"])
    assert result.exit_code == 1
    assert "Multiple SQL statements" in result.output


# ------------------------------------------------------------
# Live database: the full pipeline
# ------------------------------------------------------------

def test_pipeline_live(db_conn):
    result = run_analysis("SELECT * FROM orders WHERE customer_id = 4200", conn=db_conn)

    assert result.query_type == "read"
    assert result.execution_time_ms is not None
    assert "orders" in result.tables
    assert result.diagnosis.problem == "missing_index"
    assert result.candidate.sql == "CREATE INDEX idx_orders_customer_id ON orders (customer_id);"
    assert result.postgres_version.startswith("16")


def test_cli_live_end_to_end(ready_sandbox, tmp_log_dir):
    """The whole Milestone 2 flow: diagnose in the lab, prove the fix in the sandbox."""
    result = CliRunner().invoke(main, ["-q", "SELECT * FROM orders WHERE customer_id = 4200"])

    assert result.exit_code == 0, result.output
    assert "CREATE INDEX idx_orders_customer_id" in result.output
    assert "VALIDATION (sandbox): ACCEPTED" in result.output
    logs = list((tmp_log_dir / "runs").glob("*.json"))
    assert len(logs) == 1
    data = json.loads(logs[0].read_text(encoding="utf-8"))
    assert data["validation"]["status"] == "accepted"
    assert data["environment"]["postgres_version"].startswith("16")


def test_cli_live_no_validate_skips_the_sandbox(db_conn, tmp_log_dir, monkeypatch):
    def must_not_run(*args, **kwargs):
        raise AssertionError("the sandbox was used despite --no-validate")
    monkeypatch.setattr(pipeline, "ensure_sandbox_ready", must_not_run)

    result = CliRunner().invoke(
        main, ["-q", "SELECT * FROM orders WHERE customer_id = 4200", "--no-validate"]
    )
    assert result.exit_code == 0, result.output
    assert "Not validated: validation was turned off (--no-validate)" in result.output


def test_cli_live_reports_unknown_table(db_conn, tmp_log_dir):
    result = CliRunner().invoke(main, ["-q", "SELECT * FROM no_such_table"])
    assert result.exit_code == 1
    assert "PostgreSQL rejected the query" in result.output
