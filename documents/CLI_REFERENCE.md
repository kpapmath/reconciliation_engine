# main.py — CLI Reference

## Basic Usage

```bash
python main.py [OPTIONS]
```

---

## CLI Arguments

### `--mode`
**Type:** `offline` | `live`  
**Default:** `offline`  
**Environment:** `MODE`

Controls whether the engine runs once or continuously.

```bash
# Offline mode (batch) — default
python main.py

# Offline mode — explicit
python main.py --mode offline

# Live mode (continuous polling)
python main.py --mode live

# Final-summary report period
python main.py --report-start 2026-03-06T00:00:00 --report-end 2026-03-07T23:59:59

# Using environment variable
MODE=live python main.py
```

### `--use-db`
**Type:** Boolean flag (no value needed)  
**Default:** `false`  
**Environment:** `USE_DB=true|1|yes`

Enables PostgreSQL integration instead of file-only mode.

```bash
# File mode (default)
python main.py

# DB mode
python main.py --use-db

# Using environment variable
USE_DB=true python main.py
```

### `--trades`
**Type:** File path  
**Default:** `internal_trades.xlsx`

Path to the internal trades Excel file.

```bash
# Default file in current directory
python main.py

# Custom file path
python main.py --trades /path/to/my_trades.xlsx

# With other options
python main.py --trades /data/trades.xlsx --confirmations /data/confs.xlsx
```

### `--confirmations`
**Type:** File path  
**Default:** `external_confirmations.xlsx`

Path to the broker confirmations Excel file.

```bash
# Default file in current directory
python main.py

# Custom file path
python main.py --confirmations /path/to/my_confirmations.xlsx

# With trades
python main.py \
  --trades /data/trades.xlsx \
  --confirmations /data/confs.xlsx
```

---

## Common Examples

### Offline Mode — Files (Batch Report)
```bash
python main.py
```
✅ Reads from `internal_trades.xlsx` and `external_confirmations.xlsx`  
✅ Processes all data once  
✅ Writes `output/run.log`, `output/results.json`, and `output/final_summary.json`  
✅ Exits when done

### Offline Mode — Database
```bash
python main.py --use-db
```
✅ Connects to PostgreSQL (localhost:5432 by default)  
✅ Loads Excel files into DB  
✅ Processes and writes results  
✅ Exits when done

### Live Mode — Files (Continuous)
```bash
MODE=live python main.py
```
✅ Polls Excel files every 10 seconds  
✅ Processes new data in real-time  
✅ Fires alarms if issues detected  
✅ Runs until Ctrl-C

### Live Mode — Database (Production)
```bash
MODE=live python main.py --use-db
```
✅ Connects to PostgreSQL  
✅ Polls for new data every 10 seconds  
✅ Processes incrementally  
✅ Fires alarms to Slack/PagerDuty/Email  
✅ Runs until Ctrl-C

### Custom Files — Offline Batch
```bash
python main.py \
  --trades /data/desk_trades.xlsx \
  --confirmations /data/broker_confirmations.xlsx
```

### Custom Files — Live Mode
```bash
MODE=live python main.py \
  --trades /data/desk_trades.xlsx \
  --confirmations /data/broker_confirmations.xlsx
```

---

## Environment Variables

All CLI flags have corresponding environment variable equivalents:

| CLI Flag | Environment Variable | Example |
|----------|---------------------|---------|
| `--mode offline` | `MODE=offline` | `MODE=offline python main.py` |
| `--mode live` | `MODE=live` | `MODE=live python main.py` |
| `--use-db` | `USE_DB=true` | `USE_DB=true python main.py` |
| *(none)* | `POLL_INTERVAL` | `POLL_INTERVAL=5 python main.py` |
| *(none)* | `HEARTBEAT_INTERVAL` | `HEARTBEAT_INTERVAL=15 python main.py` |
| *(none)* | `HEARTBEAT_STALE` | `HEARTBEAT_STALE=60 python main.py` |
| *(none)* | `POSTGRES_HOST` | `POSTGRES_HOST=db.example.com python main.py --use-db` |
| *(none)* | `POSTGRES_PORT` | `POSTGRES_PORT=5432 python main.py --use-db` |
| *(none)* | `POSTGRES_DB` | `POSTGRES_DB=recon python main.py --use-db` |
| *(none)* | `POSTGRES_USER` | `POSTGRES_USER=recon python main.py --use-db` |
| *(none)* | `POSTGRES_PASSWORD` | `POSTGRES_PASSWORD=secret python main.py --use-db` |

---

## Tuning Parameters (Environment Variables Only)

These do NOT have CLI flags — use environment variables only:

### `POLL_INTERVAL`
**Default:** `10`  
**Unit:** Seconds  
**Applies to:** Live mode only

Interval between polls for new data.

```bash
# Poll every 5 seconds (faster)
POLL_INTERVAL=5 MODE=live python main.py

# Poll every 30 seconds (slower, less resource usage)
POLL_INTERVAL=30 MODE=live python main.py
```

### `HEARTBEAT_INTERVAL`
**Default:** `30`  
**Unit:** Seconds  
**Applies to:** Live mode only

Interval between heartbeat liveness checks.

```bash
HEARTBEAT_INTERVAL=15 MODE=live python main.py
```

### `HEARTBEAT_STALE`
**Default:** `120`  
**Unit:** Seconds  
**Applies to:** Live mode only

Threshold for app stale detection (no ping from the main poll loop). In live mode, idle polls still ping, so quiet markets should not trigger `APP_STALE`.

```bash
# Alert if no activity for 60 seconds
HEARTBEAT_STALE=60 MODE=live python main.py
```

### `REPORT_START` / `REPORT_END`

Optional ISO datetimes used to filter `output/final_summary.json` by result `triggered_at`.

```bash
REPORT_START=2026-03-06T00:00:00 \
REPORT_END=2026-03-07T23:59:59 \
python main.py
```

Equivalent CLI flags:

```bash
python main.py --report-start 2026-03-06T00:00:00 --report-end 2026-03-07T23:59:59
```

### PostgreSQL Parameters (DB Mode Only)

```bash
POSTGRES_HOST=db.company.internal \
POSTGRES_PORT=5432 \
POSTGRES_DB=reconciliation \
POSTGRES_USER=recon_user \
POSTGRES_PASSWORD=secure_password \
python main.py --use-db
```

---

## Combined Examples

### Full Live Mode Setup with All Options
```bash
MODE=live \
USE_DB=true \
POLL_INTERVAL=5 \
HEARTBEAT_INTERVAL=15 \
HEARTBEAT_STALE=60 \
POSTGRES_HOST=db.company.internal \
POSTGRES_PORT=5432 \
POSTGRES_DB=recon \
POSTGRES_USER=recon \
POSTGRES_PASSWORD=secret \
python main.py \
  --trades /data/trades.xlsx \
  --confirmations /data/confirmations.xlsx
```

### Batch Report with Custom Files
```bash
python main.py \
  --trades /archive/2026-04-22_trades.xlsx \
  --confirmations /archive/2026-04-22_confs.xlsx
```

### Help/Usage
```bash
python main.py --help
```

---

## Exit Codes

| Code | Meaning |
|------|---------|
| `0` | Success — all data processed cleanly |
| `1` | Error — unhandled exception, check logs |
| `130` | Interrupted by Ctrl-C (SIGINT) |
| `143` | Terminated by SIGTERM (container stop) |

---

## Signal Handling

| Signal | Behaviour |
|--------|-----------|
| `Ctrl-C` (SIGINT) | Graceful shutdown in live mode, immediate exit in offline |
| `SIGTERM` | Graceful shutdown (triggered by `docker compose stop`, `kill -TERM`) |

```bash
# Start live mode
MODE=live python main.py

# In another terminal, stop gracefully:
kill -TERM <PID>
```

---

## Output Files (After Run)

All modes write to the `output/` directory:

```
output/
├── run.log              # Human-readable report
├── results.json         # Machine-readable results
├── final_summary.json   # Terminal/current outcome summary
├── events.log           # Structured audit trail (append-only)
├── alarms.log           # Alarms (live mode only)
└── heartbeat.log        # Heartbeat status (live mode only)
```

---

## Docker Equivalents

```bash
# Offline batch with files
docker compose run --rm reconciler

# Offline batch with DB
docker compose run --rm reconciler-db

# Live with files
MODE=live docker compose run --rm reconciler

# Live with DB
MODE=live docker compose run --rm reconciler-db

# Live with custom poll interval
MODE=live POLL_INTERVAL=5 docker compose run --rm reconciler-db
```
