# `main.py` — Engine Entry Point

## Plain-English Summary

`main.py` is the **front door** of the entire application. It is the only file you ever run directly. Think of it as the conductor of an orchestra: it reads your instructions (command-line flags or environment variables), assembles every musician (loader, reconciler, reporter, heartbeat, database), and tells them all when to start and stop.

It supports four operating combinations:

| Mode | Data source | Use case |
|------|-------------|----------|
| Offline + Files | Excel files | Quick one-shot batch report |
| Offline + DB | PostgreSQL | Auditable batch run stored in the database |
| Live + Files | Excel files (polled) | Continuous processing without a database |
| Live + DB | PostgreSQL (polled) | Full production setup |

---

## What Happens Step by Step

### 1. Restart detection

```python
if _EVENTS_LOG.exists() and _EVENTS_LOG.stat().st_size > 0:
    log.engine_restart(reason="output/events.log from a previous run detected")
```

Before doing anything else, the engine checks whether `output/events.log` already has content. If it does, it logs `[ENGINE_RESTART]` so Operations knows this is not a cold start. This is an audit signal, not a persisted-state resume marker.

**Practical example:** You run the engine, it processes 50 trades and crashes. You restart it. The restart log entry tells your monitoring team "this was not a cold start — check if anything was left half-processed." The new process rebuilds reconciliation state from the current source data.

---

### 2. Signal handling

```python
signal.signal(signal.SIGINT,  _on_sigint)
signal.signal(signal.SIGTERM, _on_sigterm)
```

The engine registers handlers for two OS signals:

- **SIGINT** — triggered when you press `Ctrl-C`
- **SIGTERM** — triggered when Docker/Kubernetes stops the container

Instead of crashing immediately, these handlers call `engine.stop()` which lets the current poll cycle finish cleanly before exiting. In offline mode, they just exit with the standard code.

**Practical example:** Your container orchestrator sends SIGTERM during a deployment rollout. Instead of killing the process mid-reconciliation, the engine finishes its current batch, writes results, and exits gracefully.

---

### 3. Argument parsing

```python
python main.py \
  --trades /data/trades.xlsx \
  --confirmations /data/confs.xlsx \
  --mode live \
  --use-db
```

All four arguments can also be set via environment variables:

| CLI flag | Environment variable | Default |
|----------|---------------------|---------|
| `--trades` | *(none)* | `internal_trades.xlsx` |
| `--confirmations` | *(none)* | `external_confirmations.xlsx` |
| `--mode` | `MODE` | `offline` |
| `--use-db` | `USE_DB` | `false` |

---

### 4. Dispatching to the correct run function

```python
if mode == "offline":
    if use_db:
        total_events = _run_offline_db(...)
    else:
        total_events = _run_offline_file(...)
else:  # live
    if use_db:
        _run_live_db(...)
    else:
        _run_live_file(...)
```

There are four private helper functions — one per combination. Each wires up the correct components and calls into them.

---

### 5. `_run_offline_file` — the simplest path

```
Excel files → event_stream → Reconciler → Reporter → finalize()
```

1. Creates a `HeartbeatMonitor` (no DB connection)
2. Creates `Reporter` and `Reconciler`
3. Iterates the full event stream, processing each event
4. Calls `reconciler.flush()` at end-of-stream to emit final statuses
5. Calls `reporter.finalize()` to write `run.log`, `results.json`, and `final_summary.json`

---

### 6. `_run_offline_db` — batch run with PostgreSQL

Same logic as file mode, but:

1. Connects to PostgreSQL (`get_connection`)
2. Creates schema if missing (`ensure_schema`)
3. Loads Excel rows into DB tables (`load_trades_from_excel`, `load_confirmations_from_excel`) — idempotent
4. Reads events back from DB (`event_stream_from_db`)
5. Writes results to `reconciliation_results` table (`ResultPersister`)

---

### 7. `_run_live_file` / `_run_live_db` — continuous mode

These functions build the same components, but hand them to a `LiveEngine` which runs forever (or until stopped):

```python
engine = LiveEngine(
    reconciler    = reconciler,
    reporter      = reporter,
    heartbeat     = hb,
    poll_interval = poll_interval,
    file_poller   = FileLivePoller(trades_path, confs_path),
    log           = log,
)
engine.run()  # blocks until engine.stop() is called
```

In live mode, the `LiveEngine` now keeps pending reconciliation state across polls. It runs SLA sweeps during the session and only performs the final `reconciler.flush(...)` when shutting down, so a trade seen in one poll can still match a confirmation that arrives in a later poll.

In live DB mode, the engine also reconnects automatically if the PostgreSQL connection is lost. A failed DB poll or result flush triggers one reconnect attempt and one retry using the new connection. Buffered DB results stay in memory if the first flush fails.

The `live_engine_ref` list is a trick to share the engine reference with signal handlers — because signal handlers are closures that cannot easily mutate outer variables any other way.

---

### 8. Crash handling

```python
except Exception as exc:
    log.engine_crash(exc)
    raise
```

Any unhandled exception is caught, logged as `[ENGINE_CRASH]` (which also fires a CRITICAL alarm in live mode), and then re-raised so the process exits with a non-zero status code. Docker / Kubernetes will detect this and can restart the container automatically.

---

## Configuration Reference

| Variable | Purpose | Default |
|----------|---------|---------|
| `MODE` | `offline` or `live` | `offline` |
| `USE_DB` | Enable PostgreSQL | `false` |
| `POLL_INTERVAL` | Seconds between live polls | `10` |
| `HEARTBEAT_INTERVAL` | Seconds between heartbeat checks | `30` |
| `HEARTBEAT_STALE` | Seconds without ping from the poll loop before stale alarm | `120` |
| `POSTGRES_HOST` | DB hostname | `localhost` |
| `POSTGRES_PORT` | DB port | `5432` |
| `POSTGRES_DB` | Database name | `recon` |
| `POSTGRES_USER` | DB username | `recon` |
| `POSTGRES_PASSWORD` | DB password | `recon` |

---

## Common Usage Examples

```bash
# Run a one-shot batch report from Excel files
python main.py

# Run batch report and store results in PostgreSQL
python main.py --use-db

# Continuously monitor Excel files for new trades
MODE=live python main.py

# Full production run: live + PostgreSQL + custom poll interval
MODE=live USE_DB=true POLL_INTERVAL=5 python main.py

# Use different input files
python main.py \
  --trades /data/desk_trades.xlsx \
  --confirmations /data/broker_confs.xlsx
```

---

## Dependency Map

```
main.py
 ├── src/event_logger.py   → structured logging
 ├── src/heartbeat.py      → background liveness monitor
 ├── src/loader.py         → Excel event stream (file mode)
 ├── src/reconciler.py     → matching engine
 ├── src/reporter.py       → output formatting
 ├── src/live_engine.py    → continuous polling loop (live mode)
 └── src/db.py             → PostgreSQL integration (--use-db)
```
