# How to Run — Broker Trades Reconciliation Engine

## Quick Start

| Scenario | Command | Time | Output |
|----------|---------|------|--------|
| **Batch with files** | `python main.py` | Minutes | Files only |
| **Batch with DB** | `docker compose run --rm reconciler-db` | Minutes | Files + DB |
| **Live with files** | `MODE=live python main.py` | ∞ (Ctrl-C) | Files + alarms |
| **Live with DB** | `MODE=live docker compose run --rm reconciler-db` | ∞ (Ctrl-C) | Files + DB + alarms |

---

## CLI Description (`main.py`)

`main.py` supports four runtime flags:

- `--trades` path to internal trades Excel file (default: `internal_trades.xlsx`)
- `--confirmations` path to broker confirmations Excel file (default: `external_confirmations.xlsx`)
- `--mode` run mode: `offline` (default) or `live`
- `--use-db` enable PostgreSQL mode (off by default; can also be enabled with `USE_DB=true`)

Equivalent environment variables:

- `MODE` = `offline` | `live` (default: `offline`)
- `USE_DB` = `1` / `true` / `yes` to enable DB mode
- `POLL_INTERVAL` poll frequency in live mode seconds (default: `10`)
- `HEARTBEAT_INTERVAL` heartbeat check interval seconds (default: `30`)
- `HEARTBEAT_STALE` stale threshold without ping seconds (default: `120`). In live mode this measures poll-loop liveness, not whether new trades happened to arrive.
- `REPORT_START` optional ISO datetime lower bound for `output/final_summary.json`
- `REPORT_END` optional ISO datetime upper bound for `output/final_summary.json`
- `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` (used only in DB mode)

Quick CLI examples:

```bash
# Offline + files (default)
python main.py

# Offline + DB
python main.py --use-db

# Live + files
python main.py --mode live

# Live + DB
python main.py --mode live --use-db

# Final-summary report for a specific triggered_at period
python main.py --report-start 2026-03-06T00:00:00 --report-end 2026-03-07T23:59:59
```

For the full CLI reference, see `documents/CLI_REFERENCE.md`.

---

## Running Modes Explained

| Mode | Polling | Alarms | Best for |
|------|---------|--------|----------|
| **Offline (batch)** | One-shot: read all data, process, exit | Silent (no-op) | Daily/weekly reports, ad-hoc analysis |
| **Live (continuous)** | Polling every N seconds until stopped; pending matches survive across polls | Active (fire alerts) | Real-time monitoring, production systems |

---

## Option A — Docker + PostgreSQL (recommended)

### Prerequisites

- [Docker Desktop](https://www.docker.com/products/docker-desktop/) installed and running
- `internal_trades.xlsx` and `external_confirmations.xlsx` in the project root

### 1. Build the image

```bash
docker compose build
```

### 2. Start PostgreSQL

```bash
docker compose up postgres -d
```

### 3. Run the reconciler (DB mode)

**Offline mode (batch)** — process all data once, exit:

```bash
docker compose run --rm reconciler-db
```

**Live mode** — continuous polling, runs until Ctrl-C:

```bash
MODE=live docker compose run --rm reconciler-db
```

**Live mode with custom poll interval:**

```bash
MODE=live POLL_INTERVAL=5 docker compose run --rm reconciler-db
```

On first run the engine will:
1. Create the database schema (tables + indexes)
2. Load both Excel files into `internal_trades` and `external_confirmations` *(idempotent — safe to re-run)*
3. Stream events from PostgreSQL in `inserted_at` order
4. Write all reconciliation results to `reconciliation_results` with a unique `run_id` per run

Live-mode behavior:
- pending trades and confirmations remain matchable across poll cycles
- SLA breaches are emitted during runtime, but the breached records remain matchable
- a later valid match emits a later `PROCESSED` result, so `SLA_BREACH` can be updated to `PROCESSED`
- after `PROCESSED`, the trade ID and confirmation ID are terminal; later duplicate rows with those IDs emit `POST_PROCESSED_UPDATE`, print an error, update logs/results, and trigger a live alarm without changing the terminal status
- final `UNMATCHED` / `UNCONFIRMED_CONFIRMATION` statuses are emitted only on graceful shutdown for records that did not already breach SLA
- DB polling advances with a composite checkpoint `(inserted_at, sort_order, id)` so same-timestamp rows are not skipped

### 4. Inspect the database

Connect with any PostgreSQL client (psql, DBeaver, pgAdmin) on **localhost:5432**:

```
Host:     localhost
Port:     5432
Database: recon
User:     recon
Password: recon
```

Or use `psql` via Docker:

```bash
docker exec -it recon_postgres psql -U recon -d recon
```

Useful queries:

```sql
-- Row counts
SELECT 'internal_trades' AS t, count(*) FROM internal_trades
UNION ALL SELECT 'external_confirmations', count(*) FROM external_confirmations
UNION ALL SELECT 'reconciliation_results', count(*) FROM reconciliation_results;

-- Results by status for the latest run
SELECT status, count(*)
FROM   reconciliation_results
WHERE  run_id = (SELECT run_id FROM reconciliation_results ORDER BY run_at DESC LIMIT 1)
GROUP  BY status
ORDER  BY count(*) DESC;

-- All unresolved issues (latest run)
SELECT status, trade_id, confirmation_id, instrument, currency, price, volume, reason
FROM   reconciliation_results
WHERE  status != 'PROCESSED'
  AND  run_id = (SELECT run_id FROM reconciliation_results ORDER BY run_at DESC LIMIT 1)
ORDER  BY status, trade_id;
```

### 5. Stop everything

```bash
docker compose down          # stops containers, keeps the pgdata volume
docker compose down -v       # stops containers AND deletes the database volume
```

---

## Option B — Docker (file-only mode)

**Offline mode (batch):**

```bash
docker compose build
docker compose run --rm reconciler
```

**Live mode (continuous):**

```bash
MODE=live docker compose run --rm reconciler
```

No PostgreSQL required. Output files are written to `./output/`.

---

## Option C — Python directly

### Prerequisites

- Python 3.9 or higher
- Virtual environment (`.venv`) activated

### Setup

```bash
source .venv/bin/activate
pip install -r requirements.txt
```

### Offline mode (batch) — file source

```bash
python main.py
```

### Offline mode (batch) — DB source

Requires PostgreSQL running on localhost:

```bash
POSTGRES_HOST=localhost POSTGRES_PORT=5432 \
POSTGRES_DB=recon POSTGRES_USER=recon POSTGRES_PASSWORD=recon \
python main.py --use-db
```

### Live mode (continuous) — file source

```bash
MODE=live python main.py
```

### Live mode (continuous) — DB source

```bash
MODE=live \
POSTGRES_HOST=localhost POSTGRES_PORT=5432 \
POSTGRES_DB=recon POSTGRES_USER=recon POSTGRES_PASSWORD=recon \
python main.py --use-db
```

### Custom file paths (offline or live)

```bash
# Offline with custom files
python main.py \
  --trades path/to/internal_trades.xlsx \
  --confirmations path/to/external_confirmations.xlsx

# Live with custom files
MODE=live python main.py \
  --trades path/to/internal_trades.xlsx \
  --confirmations path/to/external_confirmations.xlsx \
  POLL_INTERVAL=5
```

---

## Output

| File / Table | Description |
|---|---|
| `output/run.log` | Human-readable reconciliation report |
| `output/results.json` | Machine-readable JSON array of all results |
| `output/final_summary.json` | Final/current outcome summary for the configured report period; `PROCESSED` is counted as matched pairs |
| `output/events.log` | Structured event log — append-only, survives restarts |
| `output/alarms.log` | JSON-line alarm log — written **only in live mode** (append-only) |
| `output/heartbeat.log` | Heartbeat log — written **only in live mode** |
| `internal_trades` *(DB)* | 50 internal trade records loaded from Excel |
| `external_confirmations` *(DB)* | 48 broker confirmation records loaded from Excel |
| `reconciliation_results` *(DB)* | One row per result per run, tagged with `run_id` |

### Event log categories

| Category | Level | When it appears |
|----------|-------|----------------|
| `[ENGINE_START]` | INFO | Engine begins a run |
| `[ENGINE_STOP]` | INFO | Engine finishes cleanly |
| `[ENGINE_RESTART]` | WARNING | Previous `events.log` detected on startup |
| `[ENGINE_INTERRUPT]` | WARNING | Ctrl-C received |
| `[ENGINE_TERMINATE]` | WARNING | SIGTERM received |
| `[ENGINE_CRASH]` | CRITICAL | Unhandled exception |
| `[TRADE_INGESTED]` | INFO | Trade entered the stream |
| `[CONF_INGESTED]` | INFO | Confirmation entered the stream |
| `[TRADE_DUPLICATE_ECONOMICS]` | WARNING | A valid trade has the same economics as an earlier valid trade within 24 hours |
| `[DATA_QUALITY]` | WARNING | A loaded event has `created_at > inserted_at` |
| `[DB_CONNECT]` | INFO | Connected to PostgreSQL |
| `[DB_SCHEMA]` | INFO | Tables ensured |
| `[DB_LOAD_TRADES]` | INFO/WARNING | Trades loaded into DB; warning includes invalid timestamp rows if present |
| `[DB_LOAD_CONFS]` | INFO/WARNING | Confirmations loaded into DB; warning includes invalid timestamp rows if present |
| `[DB_RUN_ID]` | INFO | Unique run ID assigned |
| `[DB_RESULTS_SAVED]` | INFO | Results written to DB |
| `[RECON_PROCESSED]` | INFO | Trade matched with confirmation |
| `[RECON_SLA_BREACH]` | WARNING | Trade exceeded 2-hour SLA |
| `[RECON_SLA_BREACH_CONF]` | WARNING | Confirmation exceeded 2-hour SLA |
| `[RECON_AMBIGUOUS]` | WARNING | Multiple match candidates found |
| `[RECON_POST_PROCESSED_UPDATE]` | ERROR | Update arrived after an entity already reached `PROCESSED` |
| `[RECON_UNMATCHED]` | ERROR | Trade unmatched at end of stream |
| `[RECON_ORPHAN_CONF]` | ERROR | Confirmation unmatched at end of stream |

---

## Project Structure

```
webb_traders/
├── Dockerfile                  ← Multi-stage container build
├── docker-compose.yml          ← postgres + reconciler + reconciler-db services
├── .dockerignore
├── main.py                     ← Entry point (--use-db flag, MODE env var)
├── requirements.txt            ← pandas, openpyxl, psycopg2-binary
├── internal_trades.xlsx
├── external_confirmations.xlsx
├── src/
│   ├── loader.py               ← Excel → event stream
│   ├── db.py                   ← PostgreSQL: schema, ingestion, event stream, result persistence
│   ├── reconciler.py           ← Core matching engine
│   ├── reporter.py             ← Human-readable output + JSON; reconciliation alarms (live only)
│   ├── alarm.py                ← AlarmManager singleton; no-op in offline mode, active in live mode
│   ├── live_engine.py          ← Continuous polling loop; enables/disables alarm firing
│   ├── heartbeat.py            ← Background liveness monitor (live mode only)
│   └── event_logger.py         ← Structured logger
├── output/
│   ├── events.log              ← Append-only structured log
│   ├── run.log                 ← Human-readable report
│   ├── results.json            ← Machine-readable report
│   ├── final_summary.json      ← Terminal/current outcome summary
│   ├── alarms.log              ← Alarm log — live mode only (append-only)
│   └── heartbeat.log           ← Heartbeat log — live mode only
├── DESIGN.md
└── HOW_TO_RUN.md
```



