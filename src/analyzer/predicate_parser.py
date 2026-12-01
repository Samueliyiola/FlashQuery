# src/analyzer/predicate_parser.py
"""Utilities for parsing PostgreSQL plan filter and join predicates."""

import re
from typing import List, Set, Tuple

# Common SQL keywords and functions to exclude from column candidate matches
SQL_RESERVED = {
    "AND", "OR", "NOT", "NULL", "TRUE", "FALSE", "IS", "IN", "LIKE", "ILIKE",
    "BETWEEN", "CASE", "WHEN", "THEN", "ELSE", "END", "COALESCE", "NULLIF",
    "NOW", "CURRENT_DATE", "CURRENT_TIMESTAMP", "INTERVAL", "ANY", "ALL",
    "DATE", "TEXT", "NUMERIC", "INTEGER", "DECIMAL", "TIMESTAMP", "TIME",
}


def extract_filter_columns(predicate: str) -> List[str]:
    """
    Extract column names from a PostgreSQL EXPLAIN filter condition.

    Examples:
        '(customer_id = 50000)' -> ['customer_id']
        '((customer_id = 50000) AND (status = ''pending''::text))' -> ['customer_id', 'status']
        '((created_at >= ''2026-01-01''::date) AND (total > 50))' -> ['created_at', 'total']
    """
    if not predicate:
        return []

    # Strip PostgreSQL explicit type casts like ::text, ::timestamp, ::numeric
    cleaned = re.sub(r"::[a-zA-Z0-9_\s]+", "", predicate)

    # Strip quoted strings to prevent string contents from being parsed as columns
    cleaned = re.sub(r"'[^']*'", "", cleaned)

    # Match identifiers immediately preceding comparison operators
    # Supports: =, !=, <>, <, <=, >, >=, ~~ (LIKE), !~~ (NOT LIKE), IN, IS NULL
    pattern = (
        r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*"
        r"(?:=|!=|<>|<=|>=|<|>|~~|!~~|\bIN\b|\bIS\s+NULL\b|\bIS\s+NOT\s+NULL\b)"
    )

    found = re.findall(pattern, cleaned, flags=re.IGNORECASE)
    columns: List[str] = []
    seen: Set[str] = set()

    for col in found:
        col_clean = col.lower().strip()
        if col_clean.upper() not in SQL_RESERVED and col_clean not in seen:
            seen.add(col_clean)
            columns.append(col_clean)

    return columns


def classify_predicate_columns(predicate: str) -> Tuple[List[str], List[str]]:
    """
    Classify filter columns into equality columns and range/inequality columns.
    Useful for multi-column index ordering (equality columns first, range columns last).

    Returns:
        (equality_columns, range_columns)
    """
    if not predicate:
        return [], []

    cleaned = re.sub(r"::[a-zA-Z0-9_\s]+", "", predicate)
    cleaned = re.sub(r"'[^']*'", "", cleaned)

    eq_pattern = r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*="
    range_pattern = r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:!=|<>|<=|>=|<|>|\bBETWEEN\b)"

    eq_found = [c.lower() for c in re.findall(eq_pattern, cleaned, flags=re.IGNORECASE)
                if c.upper() not in SQL_RESERVED]
    range_found = [c.lower() for c in re.findall(range_pattern, cleaned, flags=re.IGNORECASE)
                   if c.upper() not in SQL_RESERVED]

    # Deduplicate while preserving order
    eq_cols: List[str] = []
    for c in eq_found:
        if c not in eq_cols:
            eq_cols.append(c)

    range_cols: List[str] = []
    for c in range_found:
        if c not in eq_cols and c not in range_cols:
            range_cols.append(c)

    return eq_cols, range_cols
