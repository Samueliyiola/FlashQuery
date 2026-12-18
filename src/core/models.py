# src/core/models.py
"""Data models (dataclasses) used throughout the application."""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional


@dataclass
class PlanNode:
    """A single node from a PostgreSQL execution plan."""
    node_type: str
    relation_name: Optional[str] = None
    startup_cost: float = 0.0
    total_cost: float = 0.0
    plan_rows: int = 0
    actual_startup_time_ms: Optional[float] = None
    actual_total_time_ms: Optional[float] = None
    actual_rows: Optional[int] = None
    actual_loops: Optional[int] = None
    filter_condition: Optional[str] = None
    rows_removed_by_filter: Optional[int] = None
    child_nodes: List["PlanNode"] = field(default_factory=list)
    exclusive_time_ms: Optional[float] = None
    exclusive_cost: float = 0.0
    time_pct: Optional[float] = None


@dataclass
class TableInfo:
    """Facts about a table, read from PostgreSQL's system catalogs.

    Used to ground suggestions in reality: don't propose an index that
    already exists, or one on a column too repetitive to benefit.
    """
    table: str
    # Planner's row estimate (pg_class.reltuples). None = never ANALYZEd.
    row_count: Optional[int]
    # Valid, non-partial indexes -> their columns in order, e.g.
    # {"idx_orders_status": ["status"]}. Expression columns appear as "<expr>".
    indexes: Dict[str, List[str]] = field(default_factory=dict)
    # Estimated number of distinct values per column (always absolute,
    # already converted from pg_stats' negative "fraction of rows" form).
    distinct_values: Dict[str, float] = field(default_factory=dict)

    def is_indexed(self, column: str) -> bool:
        """True if some index has `column` as its FIRST column.

        A B-Tree on (a, b) can serve lookups on `a`, but not on `b` alone,
        so only the leading column counts.
        """
        return any(cols and cols[0] == column for cols in self.indexes.values())

    def fraction_per_value(self, column: str) -> Optional[float]:
        """Estimated fraction of the table matched by `column = <one value>`.

        Computed as 1 / distinct values, assuming values are spread evenly:
          status      (3 distinct)      -> 0.33   each value hits 1/3 of rows
          customer_id (10,000 distinct) -> 0.0001 each value hits a few rows

        This is what decides whether an index helps: an index is only
        worth it when a lookup returns a SMALL slice of the table.
        None if PostgreSQL has no statistics for the column yet.
        """
        distinct = self.distinct_values.get(column)
        if not distinct:
            return None
        return min(1.0, 1.0 / distinct)


@dataclass
class Diagnosis:
    """Result of deterministic analysis."""
    problem: Literal[
        "seq_scan", "missing_index", "bad_join", "nested_loop",
        "hash_join", "sort_expensive", "aggregate_expensive",
        "statistics_off", "unknown"
    ]
    table: str
    columns: List[str]
    rows_estimated: int
    current_plan_summary: str
    suggested_fix_description: str
    rows_actual: Optional[int] = None
    bottleneck_node: Optional[PlanNode] = None


@dataclass
class Candidate:
    """LLM-generated or rule-generated candidate fix."""
    type: Literal["index", "rewrite"]
    sql: str
    reasoning: str
    confidence: Optional[float] = None
    source: Literal["rule", "llm"] = "rule"


@dataclass
class LLMResponse:
    """One reply from the LLM, plus the evidence the paper needs (Ticket 11).

    Produced by src.llm.client (or the fake in src.llm.fake); the agent loop
    (M3) stores one per attempt in the run log.

    Timing is split on purpose:
      latency_s = how long the successful request took (FlashQuery's real cost)
      wait_s    = everything before it: pauses for rate limits and provider
                  errors, plus failed attempts. Caused by the provider, so it
                  must not be counted as the cost of the method (RQ4).
    """
    text: str                        # the reply ("" if the model returned nothing)
    model: str                       # the model that answered, as reported by the provider
    provider: str
    input_tokens: Optional[int]
    output_tokens: Optional[int]     # includes reasoning tokens on reasoning models
    latency_s: float
    wait_s: float = 0.0
    retries: int = 0
    finish_reason: Optional[str] = None   # "stop" = finished, "length" = cut off at max_tokens
    reasoning_tokens: Optional[int] = None
    # The optional settings actually sent (max_tokens, temperature, seed,
    # reasoning_effort): needed to reproduce the call.
    settings: Dict[str, Any] = field(default_factory=dict)
    # Rate-limit headers from the reply (e.g. x-ratelimit-remaining-tokens),
    # when the provider sends them.
    rate_limits: Dict[str, str] = field(default_factory=dict)

    @property
    def truncated(self) -> bool:
        """True if the reply was cut off by max_tokens (so it's incomplete)."""
        return self.finish_reason == "length"


@dataclass
class AnalysisResult:
    """Everything one run produces: diagnose + suggest (M1), validate (M2).

    Created by src.core.pipeline.run_analysis(), completed by
    validate_candidate(), displayed by the reporter, and saved as a JSON
    run log. Lives in memory only; nothing is stored in a database.
    """
    sql: str
    query_type: Literal["read", "write", "unknown"]
    raw_plan: Any                           # EXPLAIN JSON exactly as PostgreSQL returned it
    nodes: List[PlanNode]                   # parsed plan, flat list
    bottleneck_summary: str
    tables: Dict[str, TableInfo]            # facts for every table the plan touches
    diagnosis: Diagnosis
    candidate: Optional[Candidate]          # None = no rule-based fix found
    planning_time_ms: Optional[float] = None
    execution_time_ms: Optional[float] = None  # None when ANALYZE was skipped
    warnings: List[str] = field(default_factory=list)
    postgres_version: Optional[str] = None     # e.g. "16.4" (lab server), for reproducibility

    # Filled in by validate_candidate() (Milestone 2). Exactly one of
    # `validation` / `validation_skipped` is set once it has run.
    # (Quoted names: those classes are defined further down this file.)
    validation: Optional["ValidationResult"] = None
    validation_skipped: Optional[str] = None   # WHY no validation ran, e.g. "sandbox unavailable: ..."
    sync: Optional["SyncResult"] = None        # set if the sandbox was (re)copied first


@dataclass
class SyncResult:
    """Outcome of copying the lab into the sandbox (src/sandbox/sync.py)."""
    tables: Dict[str, int]      # "public.orders" -> exact row count (verified equal to the lab)
    index_count: int            # indexes copied, across all tables
    duration_s: float           # wall-clock time for copy + ANALYZE + verification


@dataclass
class BenchmarkResult:
    """How long a query takes, measured reliably (src/sandbox/benchmark.py).

    All times are PostgreSQL's own "Execution Time" (inside the server, no
    network/Python overhead), from warm runs only: warm-up runs are excluded.
    """
    sql: str
    trials_ms: List[float]      # EVERY measured run, in order (kept for analysis / the paper)
    median_ms: float            # the headline number: robust to one odd run
    min_ms: float
    max_ms: float
    cv: float                   # coefficient of variation = stdev / mean (0.05 = runs vary ~5%)
    stable: bool                # cv within the limit -> safe to compare
    plan_shape: str             # e.g. "Seq Scan on orders" (from the last run)
    plan_changed: bool          # True if PostgreSQL used different plans across runs
    warmup_runs: int            # how many runs were discarded before measuring
    raw_plan: Any = None        # last run's full EXPLAIN JSON (Ticket 8 checks index usage)
    warnings: List[str] = field(default_factory=list)


@dataclass
class HypotheticalResult:
    """The planner's opinion of an index that was never built (src/sandbox/hypothetical.py).

    From HypoPG + plain EXPLAIN: ESTIMATES only (costs are the planner's
    abstract units, not milliseconds). A cheap filter in front of the real
    build-and-benchmark, never a replacement for it.
    """
    would_use: bool                         # did the hypothetical index appear in the plan?
    index_name: str                         # HypoPG's name for it, e.g. "<13625>btree_orders_customer_id"
    cost_before: Optional[float]            # plan's total estimated cost without the index
    cost_after: Optional[float]             # ...and with it
    plan_shape: str                         # plan chosen WITH the hypothetical index
    estimated_size_bytes: Optional[int]     # HypoPG's size estimate (was 2.5x too high in testing)


@dataclass
class ValidationResult:
    """Verdict on one candidate fix, tried in the sandbox (src/sandbox/fix_validator.py).

    status:
      "accepted"        -- proven faster: index used, clear win, ranges separated
      "rejected"        -- tried (or refused) and NOT good enough; reason_code says why
      "cannot_validate" -- this fix/query can't be measured here; not a judgement on it

    reason_code (None when accepted) is stable and machine-readable: the
    Milestone 3 LLM gets it back as feedback, and the paper counts by it.
      not_allowed, fix_failed, index_not_used, not_faster, ranges_overlap,
      not_a_read_query, query_too_slow, analyze_not_measurable
    """
    fix_sql: str
    status: Literal["accepted", "rejected", "cannot_validate"]
    reason_code: Optional[str]
    message: str                                # human-readable explanation
    before: Optional[BenchmarkResult] = None    # None if we never got to measure
    after: Optional[BenchmarkResult] = None
    improvement_pct: Optional[float] = None     # median: (before - after) / before * 100
    speedup: Optional[float] = None             # median: before / after, e.g. 224.0
    index_used: bool = False
    index_size_bytes: Optional[int] = None      # disk space the index would take
    hypothetical: Optional[HypotheticalResult] = None   # HypoPG pre-check (Ticket 10), if it ran
    warnings: List[str] = field(default_factory=list)

    @property
    def accepted(self) -> bool:
        return self.status == "accepted"


@dataclass
class RegressionCheck:
    """Result of HypoPG regression check."""
    passed: bool
    affected_queries: List[Dict[str, Any]]
    warnings: List[str]


@dataclass
class OptimizationResult:
    """Final output of the optimizer."""
    query: str
    diagnosis: Diagnosis
    candidate: Candidate
    before: BenchmarkResult
    after: BenchmarkResult
    regression_check: Optional[RegressionCheck] = None
    improvement_pct: float = 0.0
    accepted: bool = False
    migration_sql: Optional[str] = None
    pr_url: Optional[str] = None