# FlashQuery

[![CI](https://github.com/Samueliyiola/FlashQuery/actions/workflows/ci.yml/badge.svg)](https://github.com/Samueliyiola/FlashQuery/actions/workflows/ci.yml)

Automated PostgreSQL Query Optimization & Validation Agent

FlashQuery takes a slow SQL query, finds out why it is slow, suggests a fix
(an index), and then **proves** whether the fix works: it tries it on a
disposable copy of the database, measures the query before and after, and
undoes everything. You get a verdict backed by measurements, not a guess.

```
$ flashquery -q "SELECT * FROM orders WHERE customer_id = 4200"

  DIAGNOSIS: missing_index
    Seq Scan on orders (14 rows, 30.76 ms (100.0% of query time))

  SUGGESTED FIX (rule-based, confidence 95%)
    CREATE INDEX idx_orders_customer_id ON orders (customer_id);

  VALIDATION (sandbox): ACCEPTED
    221.5x faster (median 18.162 -> 0.082 ms). PostgreSQL used
    idx_orders_customer_id, and every run after the fix beat every run before
    it. Index size: 920.0 kB.
    Planner check (HypoPG): would use the index; est. cost 2,090 -> 41; est.
    size 2.2 MB.

    Before  median 18.16 ms  (range 9.03 ms - 32.22 ms, 5 runs)
            plan: Seq Scan on orders
    After   median 0.082 ms  (range 0.054 ms - 0.104 ms, 5 runs)
            plan: Bitmap Heap Scan on orders -> Bitmap Index Scan using idx_orders_customer_id
    WARNING: Before: Unstable measurement: runs varied by 50% (limit 25%,
    stdev 8.93 ms). The median may not be reliable.
```

(Output shortened. Timings vary from run to run; the verdict is designed not to.)

## How it works

```mermaid
flowchart LR
    Q(["Slow SQL query"])

    subgraph LAB["1 · DIAGNOSE (lab database, read-only)"]
        direction TB
        E["EXPLAIN ANALYZE<br/>in a read-only transaction"]
        B["Find the slowest step<br/>in the plan"]
        S["Read table statistics<br/>rows · indexes · distinct values"]
        R["Rules suggest a fix<br/>CREATE INDEX ..."]
        E --> B --> S --> R
    end

    subgraph SANDBOX["2 · VERIFY (sandbox, a disposable verified copy)"]
        direction TB
        H{{"Planner check (HypoPG)<br/>would it use the index?"}}
        M["Benchmark before<br/>build the index<br/>benchmark after<br/>one transaction, always rolled back"]
        D{{"Index used?<br/>At least 20% faster?<br/>Ranges separated?"}}
        A(["ACCEPTED"])
        X(["REJECTED<br/>+ reason code"])
        H -->|yes| M --> D
        D -->|all yes| A
        D -->|any no| X
        H -->|"no (nothing built)"| X
    end

    L[("3 · Report<br/>+ JSON run log")]

    Q --> LAB --> SANDBOX --> L

    classDef lab fill:#dbeafe,stroke:#2563eb,color:#0f172a
    classDef sand fill:#dcfce7,stroke:#16a34a,color:#0f172a
    classDef check fill:#fef9c3,stroke:#ca8a04,color:#0f172a
    classDef ok fill:#bbf7d0,stroke:#15803d,color:#14532d,font-weight:bold
    classDef bad fill:#fecaca,stroke:#dc2626,color:#7f1d1d,font-weight:bold
    classDef io fill:#f1f5f9,stroke:#475569,color:#0f172a
    class E,B,S,R lab
    class M sand
    class H,D check
    class A ok
    class X bad
    class Q,L io
    style LAB fill:#eff6ff,stroke:#2563eb,color:#1e3a8a
    style SANDBOX fill:#f0fdf4,stroke:#16a34a,color:#14532d
```

1. **Diagnose (lab, read-only).** FlashQuery asks PostgreSQL how it runs the
   query, finds the most expensive step, and checks facts about the tables
   (row counts, existing indexes, distinct values) so it doesn't suggest an
   index that already exists or wouldn't help.
2. **Verify (sandbox).** The suggested fix is tried on a separate database
   that holds a verified copy of the lab:
   - **Planner check:** a [HypoPG](https://github.com/HypoPG/hypopg)
     hypothetical index asks PostgreSQL "would you use this index?" in
     milliseconds, without building it. If not, the fix is rejected right away.
   - **Real measurement:** warm-up runs, then 5 timed runs before and after
     building the index, all inside one transaction that is always rolled back.
   - **Decision:** accepted only if PostgreSQL actually used the index, the
     median improved by at least 20%, and every run after the fix beat every
     run before it.
3. **Report.** The verdict comes with a reason code (`index_not_used`,
   `not_faster`, `ranges_overlap`, ...) and is saved, with every measurement,
   to a JSON run log.

### Safety

FlashQuery runs SQL, so it is built to never harm the database you point it at:

- The lab is only ever **read**: queries run in a read-only transaction, and
  anything classified as a write is only planned (`EXPLAIN`), never executed.
- Fixes only run in the sandbox, which must pass a **config check** (not the
  lab) and carry a **database label** that only a verified sandbox copy has.
- Fix SQL must match a strict **allow-list** (plain `CREATE INDEX`), and the
  statement that runs is rebuilt from the parsed parts.
- Every test happens in a transaction that is **always rolled back**.

## Status

| Milestone | What it adds | Status |
|---|---|---|
| M1 | Diagnose a query and suggest a fix (rule-based) | Done |
| M2 | Prove each fix in a sandbox with real benchmarks | Done |
| M3 | Agent loop: an LLM proposes fixes, rejections are fed back, retries | Next |
| M4 | Regression checks, migration file, GitHub pull request with the fix | Planned |

## Quick start

Requirements: Docker, Python 3.11+.

```bash
git clone https://github.com/Samueliyiola/FlashQuery.git
cd FlashQuery
cp .env.example .env

docker compose up -d --wait        # start the lab + sandbox databases (PostgreSQL 16 + HypoPG)
docker exec pg_optimizer_lab psql -U postgres -d testdb -f /data/generate_lab.sql   # demo data: 100k orders

python -m venv venv
source venv/bin/activate           # Windows: venv\Scripts\activate
pip install -e ".[dev]"

flashquery -q "SELECT * FROM orders WHERE customer_id = 4200"
```

The first validation copies the lab into the sandbox automatically (a few seconds).

**Port 5432 already in use?** Set `POSTGRES_PORT=5434` and `DB_PORT=5434` in `.env`.

## Usage

```bash
flashquery -q "SELECT ..."             # analyze a query string
flashquery -f slow_query.sql           # ...or a file
cat slow_query.sql | flashquery        # ...or stdin
```

| Option | Effect |
|---|---|
| `-v`, `--verbose` | Also print plan nodes, table facts and the raw plan JSON |
| `--no-validate` | Diagnose only; skip the sandbox (faster) |
| `--sync-sandbox` | Re-copy the lab into the sandbox first (after you change the lab) |
| `--use-llm` | LLM-proposed fixes (coming in M3) |
| `--pr` | Open a GitHub pull request with the validated migration (coming in M4) |

Each run is saved to `logs/runs/<timestamp>.json`: the diagnosis, the fix,
the verdict, every benchmark run, and the environment needed to reproduce
it (FlashQuery commit, PostgreSQL version, all thresholds).

## Configuration

Settings are read from `.env` (see `.env.example`). The most useful ones:

| Setting | Default | Meaning |
|---|---|---|
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | `localhost`, `5432`, `testdb`, ... | The lab database (read-only) |
| `SANDBOX_HOST`, `SANDBOX_PORT`, `SANDBOX_DB`, ... | `localhost`, `5433`, `sandboxdb`, ... | The sandbox database |
| `BENCHMARK_TRIALS` / `BENCHMARK_WARMUP` | `5` / `2` | Timed runs / discarded warm-up runs per measurement |
| `BENCHMARK_TIMEOUT_MS` | `30000` | Max time for one run of the query |
| `INDEX_BUILD_TIMEOUT_MS` | `120000` | Max time to build the candidate index |
| `HYPOPG_PRECHECK` | `true` | Ask the planner before building the index |

## Limitations

- Fixes are rule-based for now (LLM proposals arrive in M3) and limited to
  plain single- or multi-column indexes; expression, partial and `UNIQUE`
  indexes are not validated.
- Only read queries (`SELECT`) can be benchmarked.
- The sandbox holds a full copy of the lab, which doesn't scale to very
  large databases.
- Timings are measured on one machine, and they vary between runs. The
  accept/reject decision is designed to be robust to that noise, but the
  exact speed-up figure varies from run to run.

## Development

```bash
pip install -e ".[dev]"
ruff check .        # lint
pytest              # tests; database tests are skipped if the databases are down
```

CI runs lint and the full test suite (including the database tests) on
Python 3.11 and 3.14 for every push and pull request.

```
src/
  cli/        command line (thin: calls the pipeline, prints the report)
  core/       pipeline, data models, configuration
  database/   connections, safe EXPLAIN, plan parsing, table statistics
  analyzer/   rules (diagnosis + fix) and the text report
  sandbox/    sandbox safety, lab copy, benchmark, HypoPG check, fix validator
tests/        unit tests (fakes) + live database tests
docker/       PostgreSQL 16 image with HypoPG and pg_stat_statements
```

## License

MIT
