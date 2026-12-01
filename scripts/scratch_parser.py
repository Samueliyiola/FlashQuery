# scripts/scratch_parser.py
"""Throwaway script to eyeball the parser on a real query."""

from src.database.connection import get_connection
from src.database.explain import capture_plan
from src.database.plan_parser import analyze_plan
from src.analyzer.engine import analyze_bottleneck


sql = "SELECT * FROM orders WHERE customer_id = 9323"

with get_connection() as conn:
    result = capture_plan(conn, sql)

parsed = analyze_plan(result["plan"])
diagnosis, candidate = analyze_bottleneck(parsed)

print("=" * 60)
print(f"SQL Target:   {sql}")
print(f"Query Type:   {result['query_type']}")
print(f"Bottleneck:   {parsed['bottleneck_summary']}")
print("=" * 60)

print("\nPlan Nodes:")
for node in parsed["all_nodes"]:
    print(
        f"  - {node.node_type:18s} {node.relation_name or '':12s} "
        f"excl_time={node.exclusive_time_ms}ms ({node.time_pct or 0.0}%) "
        f"rows={node.actual_rows} loops={node.actual_loops}"
    )

print("\nDiagnosis:")
print(f"  Problem:    {diagnosis.problem}")
print(f"  Table:      {diagnosis.table}")
print(f"  Columns:    {diagnosis.columns}")
print(f"  Summary:    {diagnosis.current_plan_summary}")
print(f"  Fix Idea:   {diagnosis.suggested_fix_description}")

if candidate:
    print("\nProposed Candidate:")
    print(f"  Type:       {candidate.type}")
    print(f"  SQL:        {candidate.sql}")
    print(f"  Reasoning:  {candidate.reasoning}")
    print(f"  Confidence: {candidate.confidence * 100:.0f}%")
print("=" * 60)