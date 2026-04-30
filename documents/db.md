# `src/db.py` — PostgreSQL Integration

## Plain-English Summary

`db.py` is the **database layer**. It handles everything related to PostgreSQL: connecting, creating tables, loading data from Excel files, reading events back out, and saving reconciliation results. Think of it as the library catalogue system — it knows how to store books (trades and confirmations), find them again in the right order, and record what was decided about each one.

This module is only used when the `--use-db` flag is set (or `USE_DB=true`). In file-only mode it is never imported.

---

## Connection

```python
from src.db import get_connection

conn = get_connection()
```

Reads connection parameters from environment variables:

| Variable | Default |
|----------|---------|
| `POSTGRES_HOST` | `localhost` |
| `POSTGRES_PORT` | `5432` |
| `POSTGRES_DB` | `recon` |
| `POSTGRES_USER` | `recon` |
| `POSTGRES_PASSWORD` | `recon` |

**Practical example for Docker:**
```bash
docker compose run --rm reconciler-db
# The docker-compose.yml sets all POSTGRES_* variables automatically
```

**Practical example for direct Python:**
```bash
POSTGRES_HOST=my-db-server.internal \
POSTGRES_PORT=5432 \
POSTGRES_DB=recon \
POSTGRES_USER=recon \
POSTGRES_PASSWORD=secret \
python main.py --use-db
```

---

## Schema — Three Tables

### `internal_trades`

```sql
CREATE TABLE IF NOT EXISTS internal_trades (
    trade_id     BIGINT PRIMARY KEY,
    inserted_at  TIMESTAMPTZ NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL,
    instrument   TEXT        NOT NULL,
    price        NUMERIC     NOT NULL,
    volume       INTEGER     NOT NULL,
    fee          NUMERIC     NOT NULL,
    currency     TEXT        NOT NULL,
    trader       TEXT        NOT NULL,
    broker       TEXT        NOT NULL
);
```

Stores every internal trade. `trade_id` is the primary key — running the loader twice will not create duplicate rows.

### `external_confirmations`

Same structure, keyed by `confirmation_id`. Stores every broker confirmation received.

### `reconciliation_results`

```sql
CREATE TABLE IF NOT EXISTS reconciliation_results (
    id               SERIAL PRIMARY KEY,
    run_id           UUID        NOT NULL,   -- unique per engine run
    run_at           TIMESTAMPTZ NOT NULL,
    status           TEXT        NOT NULL,   -- PROCESSED, SLA_BREACH, etc.
    trade_id         BIGINT,
    confirmation_id  BIGINT,
    triggered_at     TIMESTAMPTZ,
    reason           TEXT,
    instrument       TEXT,
    currency         TEXT,
    price            NUMERIC,
    volume           INTEGER,
    fee              NUMERIC,
    trader           TEXT,
    broker           TEXT
);
```

One row per reconciliation outcome per run. Multiple runs accumulate here — each tagged with a unique `run_id` UUID. This provides a full historical audit trail.

**Useful queries:**
```sql
-- All results from the latest run
SELECT status, count(*)
FROM   reconciliation_results
WHERE  run_id = (SELECT run_id FROM reconciliation_results ORDER BY run_at DESC LIMIT 1)
GROUP  BY status
ORDER  BY count(*) DESC;

-- All SLA breaches across all runs
SELECT run_at, trade_id, instrument, reason
FROM   reconciliation_results
WHERE  status = 'SLA_BREACH'
ORDER  BY run_at DESC;
```

---

## Data Loading — Idempotent Ingestion

```python
from src.db import load_trades_from_excel, load_confirmations_from_excel

new_trades = load_trades_from_excel("internal_trades.xlsx", conn)
new_confs  = load_confirmations_from_excel("external_confirmations.xlsx", conn)
print(f"Inserted: {new_trades} trades, {new_confs} confirmations")
```

Both functions use `ON CONFLICT DO NOTHING`:

```sql
INSERT INTO internal_trades (...) VALUES (...)
ON CONFLICT (trade_id) DO NOTHING
```

This means:
- You can run the loader as many times as you want without duplicating data
- If you add new rows to the Excel file and re-run, only the new rows are inserted
- Existing rows are never updated or overwritten

---

## Event Stream from DB — `event_stream_from_db(conn)`

Returns events in the same format as `loader.event_stream` so the Reconciler can consume either source transparently.

```python
from src.db import event_stream_from_db

for event in event_stream_from_db(conn):
    print(event["kind"], event["id"], event["instrument"])
```

The underlying SQL uses `UNION ALL` to merge trades and confirmations, sorted by `inserted_at` with confirmations winning ties (via `sort_order = -1`):

```sql
SELECT 'trade' AS kind, trade_id AS id, ..., 0 AS sort_order
FROM internal_trades

UNION ALL

SELECT 'confirmation' AS kind, confirmation_id AS id, ..., -1 AS sort_order
FROM external_confirmations

ORDER BY inserted_at ASC, sort_order ASC
```

---

## Incremental Poll — `poll_new_events(conn, since)`

Used by `LiveEngine` in DB mode. Returns only events after a composite checkpoint `(inserted_at, sort_order, id)`:

```python
from src.db import poll_new_events
from datetime import datetime, timezone

checkpoint = (datetime(2026, 4, 22, 14, 0, tzinfo=timezone.utc), -1, 101)
new_events = poll_new_events(conn, since=checkpoint)
# Returns rows strictly after that composite position in the event stream
```

The checkpoint starts at `(_epoch(), -2, -1)` and advances using the tuple `(inserted_at, sort_order, id)`. This is important because multiple records can share the same `inserted_at`; using only a timestamp would risk skipping same-timestamp rows that arrive later in the batch order.

---

## Result Persistence — `ResultPersister`

Buffers reconciliation results in memory and writes them to the database in a single batch on `flush()`.

```python
from src.db import ResultPersister

persister = ResultPersister(conn)
print(f"Run ID: {persister.run_id}")   # UUID, unique per run

# Accumulate results during the run
persister.save(result_dict)   # called for each reconciliation outcome

# Write everything at once
rows_saved = persister.flush()
print(f"Saved {rows_saved} results to DB")
```

**Why batch instead of row-by-row?** Batching dramatically reduces the number of round-trips to the database. For a run with 100 results, batching means 1 DB call instead of 100.

**Failure behavior:** if `flush()` raises because the DB connection failed, the in-memory buffer is not discarded. The live engine reconnects, updates the persister with the new connection, and retries the flush once.

### What's stored per result

```python
{
    "run_id":          "a1b2c3d4-...",       # UUID — groups this run's results
    "run_at":          datetime(...),          # when this run started
    "status":          "SLA_BREACH",
    "trade_id":        2596,
    "confirmation_id": None,
    "triggered_at":    datetime(...),
    "reason":          "Trade 2596 has been pending...",
    "instrument":      "AMAZON",
    "currency":        "USD",
    "price":           320.0,
    "volume":          50,
    "fee":             10.0,
    "trader":          "Donald Duck",
    "broker":          "MegaBroker",
}
```

---

## `count_rows(conn)` — Convenience Helper

```python
from src.db import count_rows

counts = count_rows(conn)
# {"internal_trades": 50, "external_confirmations": 48, "reconciliation_results": 61}
```

Useful for quickly verifying that data was loaded correctly after ingestion.

---

## `ensure_schema(conn)` — Idempotent DDL

```python
from src.db import ensure_schema

ensure_schema(conn)
# Creates all tables and indexes if they don't exist
# Safe to call on every startup — no error if tables already exist
```

Uses `CREATE TABLE IF NOT EXISTS` and `CREATE INDEX IF NOT EXISTS` throughout.

---

## Technical Notes

- **`psycopg2.extras.execute_batch`** is used for bulk inserts. This is significantly faster than individual `execute()` calls for large datasets.
- **`psycopg2.extras.RealDictCursor`** is used for SELECT queries, returning rows as dictionaries instead of tuples — making the code cleaner and less error-prone.
- **Pandas Timestamps** are converted to native Python `datetime` objects before passing to psycopg2, because psycopg2 does not understand pandas `Timestamp` types.
- **`conn.commit()`** is called explicitly after every write operation. There is no auto-commit mode.
- **Connection lifecycle:** The connection is opened in `main.py` and passed down. It is closed in `main.py` after the run completes. `db.py` never opens or closes connections on its own.
