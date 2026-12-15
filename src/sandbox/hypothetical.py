# src/sandbox/hypothetical.py
"""Ask the planner "would you use this index?" without building it (HypoPG).

Building a real index to test it (fix_validator.py) reads the whole table:
1-3 s here, hours on a huge table. HypoPG creates a HYPOTHETICAL index
instead: it exists only in this session's memory, no data is read or
written, and plain EXPLAIN plans as if it were real. Milliseconds.

Facts verified on PostgreSQL 16 + HypoPG 1.4.3 (Ticket 10):
  * Plain EXPLAIN sees hypothetical indexes; EXPLAIN ANALYZE IGNORES them
    (it really runs the query, and a fake index holds no data). So this
    gives ESTIMATES only: a filter in front of the real test, not a
    replacement for it.
  * ROLLBACK does NOT remove hypothetical indexes (they aren't stored in
    the database). Only hypopg_reset() / disconnecting does, so we ALWAYS
    call it in a `finally`.
  * It works inside a READ ONLY transaction and is invisible to other
    sessions: safe even on the lab (not used there yet; see TICKETS T10).
"""

from typing import Any

from psycopg import Connection, Cursor

from src.core.models import HypotheticalResult
from src.database.plan_parser import indexes_in_plan, plan_shape, plan_total_cost

_SAVEPOINT = "flashquery_hypothetical"


def hypopg_available(conn: Connection) -> bool:
    """True if the HypoPG extension is installed in this database."""
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'hypopg'")
        return cur.fetchone() is not None


def _explain(cur: Cursor, sql: str) -> Any:
    # Plain EXPLAIN: plans the query WITHOUT running it (and is the only
    # kind that can see hypothetical indexes)
    cur.execute(f"EXPLAIN (FORMAT JSON) {sql.strip().rstrip(';')}")
    return cur.fetchone()[0]


def hypothetical_check(conn: Connection, query_sql: str, index_sql: str) -> HypotheticalResult:
    """Plan `query_sql` without and with a hypothetical `index_sql`.

    `index_sql` must already have passed the allow-list
    (fix_validator.check_fix_sql); this function does not re-check it.

    Never leaves a hypothetical index behind, even on error. Works inside
    the caller's transaction (a savepoint keeps it usable if HypoPG
    rejects the index, e.g. an unknown column) and never ends it.

    Raises:
        psycopg.Error -- HypoPG or PostgreSQL rejected the index or query
    """
    with conn.cursor() as cur:
        cur.execute(f"SAVEPOINT {_SAVEPOINT}")
        try:
            before = _explain(cur, query_sql)

            cur.execute("SELECT indexrelid, indexname FROM hypopg_create_index(%s)", (index_sql,))
            index_oid, hypo_name = cur.fetchone()

            after = _explain(cur, query_sql)

            cur.execute("SELECT hypopg_relation_size(%s)", (index_oid,))
            estimated_size = cur.fetchone()[0]

            cur.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")
        except Exception:
            # Make the transaction usable again so the clean-up below can run
            cur.execute(f"ROLLBACK TO SAVEPOINT {_SAVEPOINT}")
            cur.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")
            raise
        finally:
            # ROLLBACK doesn't remove hypothetical indexes: this does
            cur.execute("SELECT hypopg_reset()")

    return HypotheticalResult(
        would_use=hypo_name in indexes_in_plan(after),
        index_name=hypo_name,
        cost_before=plan_total_cost(before),
        cost_after=plan_total_cost(after),
        plan_shape=plan_shape(after),
        estimated_size_bytes=estimated_size,
    )
