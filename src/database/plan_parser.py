# src/database/plan_parser.py
"""Parse PostgreSQL EXPLAIN (FORMAT JSON) output into structured nodes."""

from typing import Any, Dict, List, Optional

from src.core.models import PlanNode

# ============================================================
# JSON FIELD MAPPING
# ============================================================
# PostgreSQL's JSON keys use spaces ("Node Type", "Actual Total Time").
# Our PlanNode dataclass uses snake_case ("node_type", "actual_total_time_ms").
# This dict maps one to the other so we don't hardcode strings everywhere.

_FIELD_MAP = {
    "node_type": "Node Type",
    "relation_name": "Relation Name",
    "startup_cost": "Startup Cost",
    "total_cost": "Total Cost",
    "plan_rows": "Plan Rows",
    "actual_startup_time_ms": "Actual Startup Time",
    "actual_total_time_ms": "Actual Total Time",
    "actual_rows": "Actual Rows",
    "actual_loops": "Actual Loops",
    "filter_condition": "Filter",
    "rows_removed_by_filter": "Rows Removed by Filter",
}


# ============================================================
# PARSING
# ============================================================

def _walk_plan(json_node: Dict[str, Any], nodes: List[PlanNode]) -> PlanNode:
    """
    Recursively walk one node of the JSON plan tree.

    Creates a PlanNode from this JSON node, recurses into each child,
    and appends the resulting PlanNode to the flat `nodes` list.

    Returns the PlanNode it created (so the parent can attach it as
    a child).
    """
    # Build the PlanNode, pulling each field from the JSON using
    # the field map. Default to None / 0 / [] if missing.
    node = PlanNode(
        node_type=json_node.get(_FIELD_MAP["node_type"], "Unknown"),
        relation_name=json_node.get(_FIELD_MAP["relation_name"]),
        startup_cost=json_node.get(_FIELD_MAP["startup_cost"], 0.0),
        total_cost=json_node.get(_FIELD_MAP["total_cost"], 0.0),
        plan_rows=json_node.get(_FIELD_MAP["plan_rows"], 0),
        actual_startup_time_ms=json_node.get(_FIELD_MAP["actual_startup_time_ms"]),
        actual_total_time_ms=json_node.get(_FIELD_MAP["actual_total_time_ms"]),
        actual_rows=json_node.get(_FIELD_MAP["actual_rows"]),
        actual_loops=json_node.get(_FIELD_MAP["actual_loops"]),
        filter_condition=json_node.get(_FIELD_MAP["filter_condition"]),
        rows_removed_by_filter=json_node.get(_FIELD_MAP["rows_removed_by_filter"]),
        child_nodes=[],
    )

    # Recurse into children. PostgreSQL nests children under "Plans".
    # Note: we create a fresh list per node — no shared mutable state.
    for child_json in json_node.get("Plans", []):
        child_node = _walk_plan(child_json, nodes)
        node.child_nodes.append(child_node)

    # Calculate exclusive time & cost:
    # In PostgreSQL, actual_total_time_ms is average time per loop.
    # Total elapsed time for this node + children = actual_total_time_ms * actual_loops.
    if node.actual_total_time_ms is not None:
        loops = node.actual_loops if node.actual_loops is not None else 1
        node_inclusive_time = node.actual_total_time_ms * loops
        children_inclusive_time = sum(
            (c.actual_total_time_ms or 0.0) * (c.actual_loops or 1)
            for c in node.child_nodes
            if c.actual_total_time_ms is not None
        )
        node.exclusive_time_ms = round(max(0.0, node_inclusive_time - children_inclusive_time), 3)

    children_cost = sum(c.total_cost for c in node.child_nodes)
    node.exclusive_cost = round(max(0.0, node.total_cost - children_cost), 2)

    # Add this node to the flat list AFTER its children.
    # Leaves end up earlier in the list, which matches the intuition
    # that leaves are where time is usually spent.
    nodes.append(node)
    return node


def parse_plan(raw_json: Any) -> List[PlanNode]:
    """
    Parse the JSON output from EXPLAIN (FORMAT JSON) into a flat
    list of PlanNode objects.

    PostgreSQL returns the plan as a single-element list:
        [ { "Plan": {...}, "Planning Time": ..., "Execution Time": ... } ]

    Raises:
        ValueError — if the JSON doesn't have the expected shape.
    """
    # Normalize: EXPLAIN returns a list of one element. If we already
    # got a dict (some drivers unwrap it), handle both.
    if isinstance(raw_json, list):
        if not raw_json:
            raise ValueError("Empty EXPLAIN output")
        outer = raw_json[0]
    elif isinstance(raw_json, dict):
        outer = raw_json
    else:
        raise ValueError(f"Unexpected EXPLAIN output type: {type(raw_json)}")

    root = outer.get("Plan")
    if not root:
        raise ValueError("EXPLAIN output missing 'Plan' key")

    nodes: List[PlanNode] = []
    root_node = _walk_plan(root, nodes)

    # Compute percentage of total query execution time across nodes
    if root_node.actual_total_time_ms is not None:
        root_loops = root_node.actual_loops if root_node.actual_loops is not None else 1
        total_query_time = root_node.actual_total_time_ms * root_loops
        if total_query_time > 0:
            for node in nodes:
                if node.exclusive_time_ms is not None:
                    node.time_pct = round((node.exclusive_time_ms / total_query_time) * 100.0, 1)

    return nodes


# ============================================================
# BOTTLENECK DETECTION
# ============================================================

def identify_bottleneck(nodes: List[PlanNode]) -> Optional[PlanNode]:
    """
    Return the node that consumed the most exclusive time (or cost if unmeasured).

    In PostgreSQL plans, parent time is cumulative (includes all children).
    Therefore, the true bottleneck is the node with the highest *exclusive* time,
    or highest *exclusive* cost.
    """
    if not nodes:
        return None

    # Prefer measured exclusive time.
    with_time = [n for n in nodes if n.exclusive_time_ms is not None]
    if with_time:
        return max(with_time, key=lambda n: n.exclusive_time_ms or 0.0)

    # Fall back to exclusive cost estimates.
    with_cost = [n for n in nodes if n.exclusive_cost > 0]
    if with_cost:
        return max(with_cost, key=lambda n: n.exclusive_cost)

    return max(nodes, key=lambda n: n.total_cost)


def plan_shape(raw_json: Any) -> str:
    """A short text summary of a plan's structure, ignoring timings and costs.

    Two runs with the same shape used the same strategy; different shapes
    mean PostgreSQL switched plans. Examples:
        "Seq Scan on orders"
        "Bitmap Heap Scan on orders -> Bitmap Index Scan using idx_orders_status"
        "Gather -> Parallel Seq Scan on orders"

    Nodes are listed parent-first (pre-order), joined by " -> ".
    """
    outer = raw_json[0] if isinstance(raw_json, list) and raw_json else raw_json
    root = (outer or {}).get("Plan")
    if not root:
        return ""

    parts: List[str] = []

    def walk(node: Dict[str, Any]) -> None:
        label = node.get("Node Type", "Unknown")
        if node.get("Relation Name"):
            label += f" on {node['Relation Name']}"
        if node.get("Index Name"):
            label += f" using {node['Index Name']}"
        parts.append(label)
        for child in node.get("Plans", []):
            walk(child)

    walk(root)
    return " -> ".join(parts)


def plan_total_cost(raw_json: Any) -> Optional[float]:
    """The planner's total estimated cost for the whole query (the root node's
    "Total Cost"). Abstract units, not milliseconds: only meaningful when
    comparing two plans of the same query. None if the plan has no root."""
    outer = raw_json[0] if isinstance(raw_json, list) and raw_json else raw_json
    root = (outer or {}).get("Plan")
    if not root or root.get("Total Cost") is None:
        return None
    return float(root["Total Cost"])


def indexes_in_plan(raw_json: Any) -> List[str]:
    """Names of every index the plan uses, in first-seen order.

    Answers "did PostgreSQL actually use the index we just created?"
    (src/sandbox/fix_validator.py). Works on the raw EXPLAIN JSON, so it
    sees nodes the parsed PlanNode doesn't keep, like Bitmap Index Scan.
    """
    outer = raw_json[0] if isinstance(raw_json, list) and raw_json else raw_json
    root = (outer or {}).get("Plan")
    found: List[str] = []

    def walk(node: Dict[str, Any]) -> None:
        name = node.get("Index Name")
        if name and name not in found:
            found.append(name)
        for child in node.get("Plans", []):
            walk(child)

    if root:
        walk(root)
    return found


def relations_in_plan(nodes: List[PlanNode]) -> List[str]:
    """Names of all tables the plan touches, in first-seen order.

    Tells the pipeline which tables to run the schema inspector on.
    """
    seen: List[str] = []
    for node in nodes:
        if node.relation_name and node.relation_name not in seen:
            seen.append(node.relation_name)
    return seen


# ============================================================
# SUMMARY FORMATTING
# ============================================================

def summarize_node(node: PlanNode) -> str:
    """
    Produce a one-line human-readable summary of a plan node.

    Example: "Seq Scan on orders (100,000 rows, 45.79 ms exclusive, 94.2% of query)"
    """
    parts = [node.node_type]
    if node.relation_name:
        parts.append(f"on {node.relation_name}")

    details = []
    if node.actual_rows is not None:
        loops = node.actual_loops or 1
        total_rows = node.actual_rows * loops
        if loops > 1:
            details.append(f"{total_rows:,} rows across {loops} loops")
        else:
            details.append(f"{total_rows:,} rows")
    elif node.plan_rows:
        details.append(f"~{node.plan_rows:,} rows estimated")

    if node.exclusive_time_ms is not None:
        time_str = f"{node.exclusive_time_ms:.2f} ms exclusive"
        if node.time_pct is not None:
            time_str += f", {node.time_pct:.1f}% of query"
        details.append(time_str)
    elif node.actual_total_time_ms is not None:
        details.append(f"{node.actual_total_time_ms:.2f} ms")
    elif node.exclusive_cost > 0:
        details.append(f"cost={node.exclusive_cost:.1f}")

    if details:
        return f"{' '.join(parts)} ({', '.join(details)})"
    return " ".join(parts)


def analyze_plan(raw_json: Any) -> Dict[str, Any]:
    """
    Main entry point. Parses the plan, identifies the bottleneck, and
    returns a structured summary.

    The returned dict is what the analyzer layer consumes next.

    Shape:
        {
            "all_nodes": List[PlanNode],
            "bottleneck": PlanNode | None,
            "bottleneck_summary": str,
            "node_count": int,
        }
    """
    nodes = parse_plan(raw_json)
    bottleneck = identify_bottleneck(nodes)

    return {
        "all_nodes": nodes,
        "bottleneck": bottleneck,
        "bottleneck_summary": summarize_node(bottleneck) if bottleneck else "",
        "node_count": len(nodes),
    }