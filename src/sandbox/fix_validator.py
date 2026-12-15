# src/sandbox/fix_validator.py
"""Prove (or disprove) that a candidate fix makes a query faster.

Until now FlashQuery only SUGGESTED fixes. This module tries one in the
sandbox and returns a verdict backed by measurements:

    1. Allow-list   is the fix SQL a shape we know how to try safely?
    2. Sandbox      labelled sandbox only, everything in ONE transaction
    2b. Pre-check   would the planner even use it? (HypoPG, nothing built;
                    hypothetical.py, Ticket 10) No -> reject right away
    3. Before       benchmark the query as it is            (benchmark.py)
    4. Apply        CREATE INDEX ...; ANALYZE <table>
    5. After        benchmark again; did the plan use the new index?
    6. Undo         ROLLBACK, always: the index disappears, even on a crash
    7. Decide       accepted / rejected / cannot_validate, with a reason

Why ROLLBACK and not CREATE INDEX + DROP INDEX: in PostgreSQL, CREATE INDEX
is part of the transaction. Never committed = never happened. If Python
dies halfway, the connection drops and PostgreSQL rolls back by itself;
"create then drop" would leave a stray index behind.

The caller should make sure the sandbox holds a fresh copy of the lab first
(sync.ensure_sandbox_ready); Ticket 9 wires that into the pipeline.
"""

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import psycopg
from psycopg import Connection
from psycopg.pq import TransactionStatus

from src.core.config import config
from src.core.models import BenchmarkResult, HypotheticalResult, ValidationResult
from src.database.explain import classify_query, validate_sql
from src.database.plan_parser import indexes_in_plan
from src.sandbox.benchmark import BenchmarkError, benchmark
from src.sandbox.hypothetical import hypopg_available, hypothetical_check
from src.sandbox.manager import require_marked_sandbox

# An index must make the median at least this much faster to be accepted.
# Every index costs disk space and slows down every INSERT/UPDATE on the
# table, so "technically faster by 0.01 ms" isn't good enough.
MIN_IMPROVEMENT = 0.20

# Index types PostgreSQL ships with. A wrong type for the column (e.g. GIN on
# an integer) just makes CREATE INDEX fail -> rejected as "fix_failed".
ALLOWED_METHODS = {"btree", "hash", "brin", "gin", "gist"}


# ============================================================
# ALLOW-LIST: which fix SQL we are willing to run
# ============================================================
# Deliberately strict: plain names only (no quotes), plain columns only.
# Anything else is refused with a reason, before any SQL runs. In
# Milestone 3 the fix comes from an LLM, which can produce anything.

_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
_TABLE = rf"{_IDENT}(?:\.{_IDENT})?"                      # orders or public.orders
_COLUMN = rf"{_IDENT}(?:\s+(?:ASC|DESC))?(?:\s+NULLS\s+(?:FIRST|LAST))?"

_CREATE_INDEX_RE = re.compile(
    rf"^CREATE\s+INDEX\s+(?P<name>{_IDENT})\s+ON\s+(?P<table>{_TABLE})"
    rf"(?:\s+USING\s+(?P<method>{_IDENT}))?"
    rf"\s*\((?P<columns>\s*{_COLUMN}(?:\s*,\s*{_COLUMN})*\s*)\)$",
    re.IGNORECASE,
)
_ANALYZE_RE = re.compile(rf"^ANALYZE\s+(?P<table>{_TABLE})$", re.IGNORECASE)


class FixNotAllowed(ValueError):
    """The fix SQL is not a shape the validator is willing to run."""


@dataclass
class ParsedFix:
    """A fix that passed the allow-list."""
    kind: str                       # "index" or "analyze"
    table: str
    sql: str                        # rebuilt by us from the parsed parts: THIS is what runs
    index_name: Optional[str] = None
    columns: List[str] = field(default_factory=list)


def check_fix_sql(sql: str) -> ParsedFix:
    """Check a fix against the allow-list and return its parts.

    The SQL that later runs is REBUILT from the parsed pieces, never the
    original text: so we only ever execute exactly what we checked.
    Identifiers are lower-cased, as PostgreSQL does for unquoted names
    (and as they appear in EXPLAIN output).

    Raises:
        FixNotAllowed -- with a reason that can be shown to a user or an LLM
    """
    if not sql or not sql.strip():
        raise FixNotAllowed("The fix SQL is empty.")
    if "--" in sql or "/*" in sql:
        raise FixNotAllowed("Comments are not allowed in fix SQL.")

    text = " ".join(sql.split()).rstrip(";").strip()
    if ";" in text:
        raise FixNotAllowed("Only one statement is allowed.")

    upper = text.upper()
    # Specific reasons for common near-misses: better feedback than "not allowed"
    if upper.startswith("CREATE UNIQUE INDEX"):
        raise FixNotAllowed(
            "UNIQUE indexes change which data is allowed (duplicates get rejected), "
            "so they are not validated automatically. Propose a plain CREATE INDEX."
        )
    if "CONCURRENTLY" in upper:
        raise FixNotAllowed(
            "CREATE INDEX CONCURRENTLY can't run inside a transaction, which the "
            "sandbox test needs. Propose a plain CREATE INDEX; the final migration "
            "can add CONCURRENTLY."
        )
    if "IF NOT EXISTS" in upper:
        raise FixNotAllowed(
            "IF NOT EXISTS would silently skip creating the index if the name is "
            "taken, and we would then measure the wrong index."
        )

    match = _CREATE_INDEX_RE.match(text)
    if match:
        method = (match["method"] or "btree").lower()
        if method not in ALLOWED_METHODS:
            raise FixNotAllowed(
                f"Unknown index type '{method}'. Use one of: {', '.join(sorted(ALLOWED_METHODS))}."
            )
        name = match["name"].lower()
        table = match["table"].lower()
        # "Customer_ID desc" -> "customer_id DESC"
        column_parts = [c.split() for c in match["columns"].split(",")]
        column_sql = [" ".join([p[0].lower()] + [w.upper() for w in p[1:]]) for p in column_parts]
        return ParsedFix(
            kind="index",
            table=table,
            index_name=name,
            columns=[p[0].lower() for p in column_parts],
            sql=f"CREATE INDEX {name} ON {table} USING {method} ({', '.join(column_sql)})",
        )

    match = _ANALYZE_RE.match(text)
    if match:
        table = match["table"].lower()
        return ParsedFix(kind="analyze", table=table, sql=f"ANALYZE {table}")

    raise FixNotAllowed(
        "Only 'CREATE INDEX <name> ON <table> (<column>, ...)' and 'ANALYZE <table>' "
        "can be validated. Not supported yet: unnamed indexes, expression indexes "
        "like lower(email), partial indexes (WHERE ...), INCLUDE, and quoted names."
    )


# ============================================================
# THE DECISION (pure: no database, easy to test)
# ============================================================

def _improvement(before: BenchmarkResult, after: BenchmarkResult) -> float:
    """Fraction by which the median dropped: 0.25 = 25% faster, negative = slower."""
    if before.median_ms <= 0:
        return 0.0
    return (before.median_ms - after.median_ms) / before.median_ms


def _speedup(before: BenchmarkResult, after: BenchmarkResult) -> Optional[float]:
    """before / after: 224.0 = 224 times faster. None if "after" measured 0 ms."""
    if after.median_ms <= 0:
        return None
    return before.median_ms / after.median_ms


def decide(
    before: BenchmarkResult,
    after: BenchmarkResult,
    index_used: bool,
    index_name: str,
) -> Tuple[str, Optional[str], str]:
    """Accept only if ALL three hold; otherwise reject with the first failed reason.

      1. The plan uses the new index. If PostgreSQL ignored it, any timing
         change is noise or coincidence, not the fix.
      2. The median improved by at least MIN_IMPROVEMENT.
      3. The ranges don't overlap: every "after" run beat every "before" run.
         Robust to noise (Ticket 7 measured 8-37% run-to-run variation on
         the dev machine): one median can wobble, separated ranges can't
         happen by luck.

    Returns (status, reason_code, message).
    """
    if not index_used:
        return (
            "rejected", "index_not_used",
            f"PostgreSQL did not use {index_name}; it still chose: {after.plan_shape}. "
            "Any timing difference is noise, not the fix.",
        )

    improvement = _improvement(before, after)
    if improvement < MIN_IMPROVEMENT:
        direction = "faster" if improvement >= 0 else "slower"
        return (
            "rejected", "not_faster",
            f"Median went {before.median_ms:g} -> {after.median_ms:g} ms "
            f"({abs(improvement):.0%} {direction}), below the {MIN_IMPROVEMENT:.0%} minimum. "
            "Not worth the index's disk space and extra write cost.",
        )

    if after.max_ms >= before.min_ms:
        return (
            "rejected", "ranges_overlap",
            f"Before {before.min_ms:g}-{before.max_ms:g} ms vs after "
            f"{after.min_ms:g}-{after.max_ms:g} ms: the runs overlap, so the "
            "difference could be noise.",
        )

    speedup = _speedup(before, after)
    speed_text = f"{speedup:,.1f}x faster" if speedup else "much faster"
    return (
        "accepted", None,
        f"{speed_text} (median {before.median_ms:g} -> {after.median_ms:g} ms). "
        f"PostgreSQL used {index_name}, and every run after the fix beat every run before it.",
    )


# ============================================================
# PUBLIC API
# ============================================================

def validate_fix(conn: Connection, query_sql: str, fix_sql: str) -> ValidationResult:
    """Try `fix_sql` in the sandbox and report whether it speeds up `query_sql`.

    `conn` must be a sandbox connection with autocommit OFF and no
    transaction in progress: this function owns the transaction and
    always rolls it back, so nothing it does is ever kept.

    Verdicts (accepted / rejected / cannot_validate) come back as a
    ValidationResult; they are not errors. Exceptions mean misuse:

    Raises:
        ValueError    -- bad query SQL (empty / several statements), or a
                         connection in autocommit mode / mid-transaction
        SandboxError  -- `conn` is not the labelled sandbox
    """
    # Checks that need no database, cheapest first
    validate_sql(query_sql)
    if classify_query(query_sql) != "read":
        return ValidationResult(
            fix_sql=fix_sql, status="cannot_validate", reason_code="not_a_read_query",
            message="Only read queries can be benchmarked, so fixes for write "
                    "queries can't be validated yet.",
        )

    try:
        fix = check_fix_sql(fix_sql)
    except FixNotAllowed as e:
        return ValidationResult(
            fix_sql=fix_sql, status="rejected", reason_code="not_allowed", message=str(e),
        )

    if fix.kind == "analyze":
        # Every sync (Ticket 6) ends with ANALYZE, so the sandbox's statistics
        # are always fresh: the stale-statistics problem can't be reproduced
        # there. Better to say so than to fake a verdict.
        return ValidationResult(
            fix_sql=fix_sql, status="cannot_validate", reason_code="analyze_not_measurable",
            message=f"The sandbox's statistics are refreshed on every sync, so stale "
                    f"statistics can't be reproduced there. Run {fix.sql} on the real "
                    "database and compare the plan before and after.",
        )

    _require_fresh_transaction(conn)
    try:
        return _try_fix(conn, query_sql, fix_sql, fix)
    finally:
        # The whole point: undo EVERYTHING, success or failure
        if not conn.closed:
            conn.rollback()


# ============================================================
# INTERNALS
# ============================================================

def _require_fresh_transaction(conn: Connection) -> None:
    if conn.autocommit:
        raise ValueError(
            "validate_fix needs autocommit OFF: with autocommit on, CREATE INDEX "
            "would be saved immediately instead of rolled back."
        )
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise ValueError(
            "validate_fix needs a connection with no transaction in progress: it "
            "rolls back at the end, which would also throw away the caller's work."
        )


def _first_line(error: Exception) -> str:
    text = str(error).strip()
    return text.splitlines()[0] if text else type(error).__name__


def _format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "kB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"  # unreachable, keeps type checkers happy


def _try_fix(conn: Connection, query_sql: str, fix_sql: str, fix: ParsedFix) -> ValidationResult:
    """Steps 2-7. Runs inside the transaction validate_fix will roll back."""
    require_marked_sandbox(conn)

    # 2b. Quick planner check (Ticket 10): would PostgreSQL even use this
    # index? Milliseconds, nothing built. If not, skip the expensive part.
    hypothetical: Optional[HypotheticalResult] = None
    warnings: List[str] = []
    if config.hypopg_precheck:
        if hypopg_available(conn):
            try:
                hypothetical = hypothetical_check(conn, query_sql, fix.sql)
            except psycopg.Error as e:
                # e.g. unknown column: the real CREATE INDEX would fail the same way
                return ValidationResult(
                    fix_sql=fix_sql, status="rejected", reason_code="fix_failed",
                    message=f"The fix failed in the sandbox (planner check): {_first_line(e)}",
                )
            if not hypothetical.would_use:
                return ValidationResult(
                    fix_sql=fix_sql, status="rejected", reason_code="index_not_used",
                    hypothetical=hypothetical,
                    message="PostgreSQL's planner would not use this index (checked with a "
                            "hypothetical index; no real index was built). It would still "
                            f"choose: {hypothetical.plan_shape}.",
                )
        else:
            warnings.append(
                "HypoPG is not installed in the sandbox, so the quick planner check "
                "was skipped (the index was built and measured directly)."
            )

    result = _measure_fix(conn, query_sql, fix_sql, fix)
    result.hypothetical = hypothetical
    result.warnings = warnings + result.warnings
    return result


def _measure_fix(conn: Connection, query_sql: str, fix_sql: str, fix: ParsedFix) -> ValidationResult:
    """The real test (Ticket 8): before -> build -> after -> decide."""
    # 3. Before
    try:
        before = benchmark(conn, query_sql)
    except BenchmarkError as e:
        return ValidationResult(
            fix_sql=fix_sql, status="cannot_validate", reason_code="query_too_slow",
            message=f"Could not measure the query before the fix: {e}",
        )

    # 4. Apply the fix (inside the transaction: undone by the final rollback)
    timeout_ms = config.index_build_timeout_ms
    # Same schema as the table: CREATE INDEX puts the index there
    schema = fix.table.split(".")[0] + "." if "." in fix.table else ""
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_setting('statement_timeout')")
            previous_timeout = cur.fetchone()[0]
            cur.execute("SELECT set_config('statement_timeout', %s, true)", (f"{timeout_ms}ms",))

            cur.execute(fix.sql)
            cur.execute(f"ANALYZE {fix.table}")   # safe: table name passed the allow-list

            cur.execute("SELECT set_config('statement_timeout', %s, true)", (previous_timeout,))
            cur.execute("SELECT pg_relation_size(to_regclass(%s))", (schema + fix.index_name,))
            index_size = cur.fetchone()[0]
    except psycopg.errors.QueryCanceled:
        return ValidationResult(
            fix_sql=fix_sql, status="rejected", reason_code="fix_failed", before=before,
            message=f"Building the index took longer than {timeout_ms:,} ms "
                    "(INDEX_BUILD_TIMEOUT_MS).",
        )
    except psycopg.Error as e:
        # e.g. index name already taken, unknown column, wrong index type
        return ValidationResult(
            fix_sql=fix_sql, status="rejected", reason_code="fix_failed", before=before,
            message=f"The fix failed in the sandbox: {_first_line(e)}",
        )

    # 5. After
    try:
        after = benchmark(conn, query_sql)
    except BenchmarkError as e:
        return ValidationResult(
            fix_sql=fix_sql, status="rejected", reason_code="not_faster", before=before,
            index_size_bytes=index_size,
            message=f"After the fix the query became too slow to measure: {e}",
        )

    index_used = fix.index_name in indexes_in_plan(after.raw_plan)

    # 7. Decide
    status, reason_code, message = decide(before, after, index_used, fix.index_name)
    if status == "accepted" and index_size:
        message += f" Index size: {_format_bytes(index_size)}."

    speedup = _speedup(before, after)
    return ValidationResult(
        fix_sql=fix_sql,
        status=status,
        reason_code=reason_code,
        message=message,
        before=before,
        after=after,
        improvement_pct=round(_improvement(before, after) * 100, 1),
        speedup=round(speedup, 1) if speedup is not None else None,
        index_used=index_used,
        index_size_bytes=index_size,
        warnings=[f"Before: {w}" for w in before.warnings]
                 + [f"After: {w}" for w in after.warnings],
    )
