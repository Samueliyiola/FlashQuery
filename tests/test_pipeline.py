# tests/test_pipeline.py
"""Tests for Ticket 4: pipeline, reporter, run log and CLI."""

import json

import pytest
from click.testing import CliRunner

from src.analyzer.reporter import format_report
from src.cli.main import main
from src.core.config import config
from src.core.models import AnalysisResult, Candidate, Diagnosis, PlanNode, TableInfo
from src.core.pipeline import result_to_dict, run_analysis, save_run_log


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
    assert "Not validated yet" in text      # must never present an untested fix as proven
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
# CLI input handling (no database needed)
# ------------------------------------------------------------

def test_cli_without_query_fails_with_help():
    result = CliRunner().invoke(main, [], input="")
    assert result.exit_code == 1
    assert "no SQL query provided" in result.output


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


def test_cli_live_end_to_end(db_conn, tmp_log_dir):
    result = CliRunner().invoke(main, ["-q", "SELECT * FROM orders WHERE customer_id = 4200"])

    assert result.exit_code == 0, result.output
    assert "CREATE INDEX idx_orders_customer_id" in result.output
    assert len(list((tmp_log_dir / "runs").glob("*.json"))) == 1


def test_cli_live_reports_unknown_table(db_conn, tmp_log_dir):
    result = CliRunner().invoke(main, ["-q", "SELECT * FROM no_such_table"])
    assert result.exit_code == 1
    assert "PostgreSQL rejected the query" in result.output
