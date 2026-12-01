# tests/test_plan_parser.py
"""Unit tests for plan parsing and bottleneck detection using mock EXPLAIN plans."""

import pytest
from src.database.plan_parser import parse_plan, identify_bottleneck, analyze_plan


MOCK_PLAN_SIMPLE_SEQ_SCAN = [
    {
        "Plan": {
            "Node Type": "Seq Scan",
            "Relation Name": "orders",
            "Startup Cost": 0.0,
            "Total Cost": 2500.0,
            "Plan Rows": 100000,
            "Actual Startup Time": 0.05,
            "Actual Total Time": 45.2,
            "Actual Rows": 1,
            "Actual Loops": 1,
            "Filter": "(customer_id = 50000)",
            "Rows Removed by Filter": 99999,
        }
    }
]

MOCK_PLAN_AGGREGATE_OVER_SEQ_SCAN = [
    {
        "Plan": {
            "Node Type": "Aggregate",
            "Startup Cost": 2750.0,
            "Total Cost": 2750.0,
            "Plan Rows": 1,
            "Actual Startup Time": 48.0,
            "Actual Total Time": 48.5,
            "Actual Rows": 1,
            "Actual Loops": 1,
            "Plans": [
                {
                    "Node Type": "Seq Scan",
                    "Relation Name": "orders",
                    "Startup Cost": 0.0,
                    "Total Cost": 2500.0,
                    "Plan Rows": 100000,
                    "Actual Startup Time": 0.05,
                    "Actual Total Time": 45.0,
                    "Actual Rows": 100000,
                    "Actual Loops": 1,
                }
            ],
        }
    }
]


def test_parse_simple_seq_scan():
    nodes = parse_plan(MOCK_PLAN_SIMPLE_SEQ_SCAN)
    assert len(nodes) == 1
    node = nodes[0]
    assert node.node_type == "Seq Scan"
    assert node.relation_name == "orders"
    assert node.exclusive_time_ms == 45.2
    assert node.time_pct == 100.0
    assert node.filter_condition == "(customer_id = 50000)"


def test_bottleneck_picks_leaf_with_highest_exclusive_time():
    """
    Crucial test: In Aggregate (48.5ms) -> Seq Scan (45.0ms),
    the bottleneck is the Seq Scan (45.0ms exclusive), NOT the Aggregate (3.5ms exclusive).
    """
    result = analyze_plan(MOCK_PLAN_AGGREGATE_OVER_SEQ_SCAN)
    bottleneck = result["bottleneck"]
    assert bottleneck is not None
    assert bottleneck.node_type == "Seq Scan"
    assert bottleneck.exclusive_time_ms == 45.0
    assert bottleneck.relation_name == "orders"

    # Verify Aggregate exclusive time is computed as (48.5 - 45.0) = 3.5ms
    aggregate_node = [n for n in result["all_nodes"] if n.node_type == "Aggregate"][0]
    assert aggregate_node.exclusive_time_ms == 3.5
    assert aggregate_node.time_pct == pytest.approx(7.2, abs=0.2)
