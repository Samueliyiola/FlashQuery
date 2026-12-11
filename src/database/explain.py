# src/database/explain.py
"""Capture PostgreSQL execution plans via EXPLAIN."""

from typing import Literal

import sqlparse
from psycopg import Connection
from sqlparse.tokens import DDL, DML, Keyword
from sqlparse.tokens import Literal as LiteralToken

# ============================================================
# CONSTANTS
# ============================================================

MUTATION_KEYWORDS = {
    "INSERT", "UPDATE", "DELETE", "MERGE", "TRUNCATE",
    "DROP", "ALTER", "CREATE", "GRANT", "REVOKE",
    # `SELECT ... INTO new_table` creates a table. PostgreSQL's read-only
    # transaction check is SKIPPED for it when wrapped in EXPLAIN ANALYZE
    # (verified on PG 16), so the classifier must catch it here.
    "INTO",
}

READ_KEYWORDS = {"SELECT", "TABLE", "VALUES", "WITH", "SHOW", "EXPLAIN"}


# ============================================================
# QUERY CLASSIFICATION
# ============================================================

def _classify_query(sql: str) -> Literal["read", "write", "unknown"]:
    """
    Decide whether a SQL statement is safe to run with EXPLAIN ANALYZE.

    Safety Rules:
      1. Empty or whitespace-only -> "unknown"
      2. Multiple statements -> rejected by caller (capture_plan)
      3. Contains any DML/DDL mutation keyword (even inside CTEs/subqueries) -> "write"
      4. Starts with a recognized read operation (SELECT, WITH, TABLE, etc.) -> "read"
      5. Otherwise -> "unknown"
    """
    if not sql or not sql.strip():
        return "unknown"

    parsed = sqlparse.parse(sql)
    statements = [stmt for stmt in parsed if stmt.get_type() != "UNKNOWN" or stmt.tokens]
    if not statements:
        return "unknown"

    # Multiple statements cannot be safely analyzed together
    if len(statements) > 1:
        raise ValueError("Multiple SQL statements detected. FlashQuery only analyzes one query at a time for safety.")

    stmt = statements[0]

    # Check all flattened tokens for mutation keywords
    # Ignore string literals, comments, and identifiers
    for token in stmt.flatten():
        # Skip string/number literals and comments
        if token.ttype in (LiteralToken.String.Single, LiteralToken.String.Symbol,
                           LiteralToken.Number.Integer, LiteralToken.Number.Float):
            continue
        if token.is_whitespace or "Comment" in str(token.ttype):
            continue

        token_upper = token.value.upper()
        # If token is a keyword or DML/DDL token matching a mutation
        if (token.is_keyword or token.ttype in (DML, DDL, Keyword)) and token_upper in MUTATION_KEYWORDS:
            return "write"

    # Identify the primary statement command (skip parentheses / whitespace / comments)
    first_keyword = None
    for token in stmt.flatten():
        if token.is_whitespace or "Comment" in str(token.ttype):
            continue
        if token.value in ("(", ")", ";"):
            continue
        if token.is_keyword or token.ttype in (Keyword, DML):
            first_keyword = token.value.upper()
            break

    if first_keyword in READ_KEYWORDS:
        return "read"

    return "unknown"


# ============================================================
# SQL BUILDING
# ============================================================

def _build_explain_sql(sql: str, query_type: Literal["read", "write", "unknown"]) -> str:
    """
    Build the final EXPLAIN statement.

    Read queries get ANALYZE (which runs them).
    Write queries and unknown queries do NOT — estimates only.
    """
    if query_type == "read":
        options = "ANALYZE, BUFFERS, FORMAT JSON"
    else:
        # write or unknown -> estimates only, never execute
        options = "BUFFERS, FORMAT JSON"

    # Ensure the original SQL ends without a trailing semicolon
    trimmed = sql.strip().rstrip(";")
    return f"EXPLAIN ({options}) {trimmed}"


# ============================================================
# PUBLIC API
# ============================================================

def validate_sql(sql: str) -> None:
    """Reject input FlashQuery will never analyze, without touching the database.

    Call this before opening a connection: unsafe input should fail fast
    with a clear message, even when the database is down.

    Raises:
        ValueError -- if the SQL is empty or contains multiple statements
    """
    if not sql or not sql.strip():
        raise ValueError("Empty SQL statement")
    _classify_query(sql)  # raises ValueError on multiple statements


def classify_query(sql: str) -> Literal["read", "write", "unknown"]:
    """Public entry point to the read/write classifier (see _classify_query).

    Used by other modules (e.g. the sandbox benchmark) that must refuse
    anything that isn't a plain read.

    Raises:
        ValueError -- if the SQL contains multiple statements
    """
    return _classify_query(sql)


def capture_plan(conn: Connection, sql: str) -> dict:
    """
    Run EXPLAIN on `sql` and return the parsed plan.

    The returned dict has this shape:
        {
            "query_type": "read" | "write" | "unknown",
            "explain_sql": "<the full EXPLAIN statement>",
            "plan": [ ... the raw JSON plan from PostgreSQL ... ],
            "warning": "<optional string if ANALYZE was skipped>"
        }

    Raises:
        psycopg.Error  — if PostgreSQL rejects the EXPLAIN statement
        ValueError     — if the SQL is empty or contains multiple statements
    """
    if not sql or not sql.strip():
        raise ValueError("Empty SQL statement")

    query_type = _classify_query(sql)
    explain_sql = _build_explain_sql(sql, query_type)

    with conn.cursor() as cur:
        # Defense-in-depth: EXPLAIN ANALYZE really executes the query, so make
        # the *current* transaction read-only. This catches writes the
        # classifier can't see (e.g. SELECT INTO, or functions with side effects).
        # Note: `default_transaction_read_only` would only affect FUTURE
        # transactions, which is why it must be `transaction_read_only` here.
        if query_type == "read":
            cur.execute("SET LOCAL transaction_read_only = on;")

        cur.execute(explain_sql)
        row = cur.fetchone()

    if not row or not row[0]:
        raise ValueError("PostgreSQL returned an empty EXPLAIN plan.")

    raw_plan = row[0]

    result = {
        "query_type": query_type,
        "explain_sql": explain_sql,
        "plan": raw_plan,
    }

    if query_type != "read":
        result["warning"] = (
            f"Query was classified as '{query_type}'. "
            "EXPLAIN ANALYZE was skipped for safety; timings are estimates only."
        )

    return result