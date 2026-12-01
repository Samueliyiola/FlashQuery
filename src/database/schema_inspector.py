# src/database/schema_inspector.py
"""Read table facts (row count, indexes, column statistics) from PostgreSQL.

Everything here comes from system catalogs, so it is cheap and never
touches the table's actual data:

    pg_class    -> estimated row count (reltuples)
    pg_index    -> which indexes exist, and on which columns
    pg_stats    -> how many distinct values each column has (n_distinct)

These numbers are only as fresh as the last ANALYZE (autovacuum runs it
periodically). That is fine for deciding *whether* an index is worth
testing; the sandbox benchmark is what proves it.
"""

from typing import Dict, List, Optional

from psycopg import Connection

from src.core.models import TableInfo


_ROW_COUNT_SQL = """
SELECT c.reltuples::bigint
FROM pg_class c
WHERE c.oid = to_regclass(%s)
"""

# One row per index: its name and its columns in index order.
# - indkey lists column numbers; 0 means an expression (e.g. lower(email)),
#   which has no pg_attribute row, so the LEFT JOIN yields NULL.
# - Partial indexes (WHERE ...) and invalid ones (failed CONCURRENTLY build)
#   can't serve general lookups, so they are excluded.
_INDEXES_SQL = """
SELECT i.relname AS index_name,
       array_agg(a.attname ORDER BY k.ord) AS columns
FROM pg_index x
JOIN pg_class i ON i.oid = x.indexrelid
CROSS JOIN LATERAL unnest(x.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
LEFT JOIN pg_attribute a ON a.attrelid = x.indrelid AND a.attnum = k.attnum
WHERE x.indrelid = to_regclass(%s)
  AND x.indisvalid
  AND x.indpred IS NULL
GROUP BY i.relname
ORDER BY i.relname
"""

# Join through pg_class so "orders" and "public.orders" both resolve the
# same way PostgreSQL itself would (via search_path).
_STATS_SQL = """
SELECT s.attname, s.n_distinct
FROM pg_stats s
JOIN pg_class c ON c.relname = s.tablename
JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = s.schemaname
WHERE c.oid = to_regclass(%s)
"""


def absolute_distinct(n_distinct: float, row_count: Optional[int]) -> Optional[float]:
    """Convert pg_stats.n_distinct to an absolute count.

    PostgreSQL stores it two ways:
      positive -> an absolute count       (e.g.  4    = 4 distinct values)
      negative -> a fraction of the rows  (e.g. -1    = every row unique,
                                                -0.5  = half the row count)
    """
    if n_distinct >= 0:
        return float(n_distinct)
    if row_count is None:
        return None
    return -n_distinct * row_count


def inspect_table(conn: Connection, table: str) -> TableInfo:
    """Collect row count, indexes and column statistics for `table`.

    `table` may be schema-qualified ("public.orders") or bare ("orders").

    Raises:
        ValueError -- if the table does not exist.
    """
    with conn.cursor() as cur:
        cur.execute(_ROW_COUNT_SQL, (table,))
        row = cur.fetchone()
        if row is None:
            raise ValueError(f"Table not found: {table!r}")

        # reltuples is -1 for a table that has never been ANALYZEd (PG 14+).
        row_count: Optional[int] = row[0] if row[0] >= 0 else None

        cur.execute(_INDEXES_SQL, (table,))
        indexes: Dict[str, List[str]] = {
            name: [col if col is not None else "<expr>" for col in columns]
            for name, columns in cur.fetchall()
        }

        cur.execute(_STATS_SQL, (table,))
        distinct_values: Dict[str, float] = {}
        for column, n_distinct in cur.fetchall():
            if n_distinct is None:
                continue
            value = absolute_distinct(n_distinct, row_count)
            if value is not None:
                distinct_values[column] = value

    return TableInfo(
        table=table,
        row_count=row_count,
        indexes=indexes,
        distinct_values=distinct_values,
    )
