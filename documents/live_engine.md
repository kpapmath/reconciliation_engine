# `src/live_engine.py` — Continuous Polling Engine

## Plain-English Summary

`live_engine.py` is what turns the reconciliation engine from a one-shot batch tool into a **continuously running service**. Where the batch mode reads all available data once and exits, the live engine keeps running forever — checking for new trades and confirmations every few seconds, processing them immediately, and going back to sleep until the next poll.

Think of it like a security guard who does rounds every 10 minutes: check the doors, log anything new, deal with any issues found, then rest until the next round.

---

## Two Classes

### `FileLivePoller`

Watches two Excel files for changes. On each `poll()` call it:
1. Checks each file's modification time (`mtime`)
2. If the mtime has changed since the last check → re-reads the file
3. Returns only **new rows** not seen in previous polls

This is efficient: if the files haven't changed, no disk I/O happens at all.

### `LiveEngine`

The main loop. Holds a persistent `Reconciler` instance (crucially — the same instance between polls, so the pending queues survive). On each cycle it:
1. Calls `poll()` to get new events
2. Processes each event through the Reconciler
3. Pings the heartbeat after each event, and also on idle polls
4. Runs `reconciler.sweep(...)` once per cycle so SLA breaches are emitted without finalising or removing pending records
5. Flushes persisted DB results (if in DB mode)
6. Defers `reconciler.flush(...)` until shutdown, so pending records can still match across later polls

---

## `FileLivePoller` in Detail

### Seen ID Tracking

```python
self._seen_trades: set[int] = set()
self._seen_confs:  set[int] = set()
```

Each ID that has been returned is stored in a set. On subsequent polls, already-seen IDs are silently skipped even if the file was re-read. This prevents double-processing when someone adds new rows to a file that already has existing rows.

**Practical example:**

```
Poll 1:  file has trades [1, 2, 3]     → returns all 3
Poll 2:  file unchanged               → returns nothing (mtime unchanged)
Poll 3:  file now has trades [1,2,3,4] → returns only [4]
```

### Sort Order on Ties

When a trade and a confirmation share the same `inserted_at`, the confirmation is returned first — matching the same behaviour as `loader.event_stream`.

```python
new_events.sort(
    key=lambda e: (e["inserted_at"], 0 if e["kind"] == "confirmation" else 1)
)
```

---

## `LiveEngine` in Detail

### Alarm Mode Lifecycle

```python
def run(self):
    alarms = get_alarm_manager()
    alarms.enable_live_mode()      # ← alarms start firing
    ...
    self._shutdown()

def _shutdown(self):
    self._reconciler.flush(as_of=_utcnow())   # ← emit final UNMATCHED / UNCONFIRMED_CONFIRMATION statuses
    ...
    self._reporter.finalize()
    get_alarm_manager().disable_live_mode()   # ← alarms go silent after final results
```

Alarms are **only active between `enable_live_mode()` and `disable_live_mode()`**. This means if the process is in offline mode, or if the live engine hasn't started yet, no alarms can fire.

### Persistent Reconciler

The same `Reconciler` instance survives across all polls:

```python
# Created once before engine.run()
reconciler = Reconciler(on_result=reporter.handle_result)

engine = LiveEngine(reconciler=reconciler, ...)
engine.run()   # reconciler stays alive for the entire session
```

This means:
- Pending queues accumulate across polls
- A trade submitted in poll #1 can match a confirmation arriving in poll #5
- A trade that already emitted `SLA_BREACH` can still emit a later `PROCESSED` result if a valid confirmation arrives
- After `PROCESSED`, the matched trade and confirmation IDs are terminal; later duplicate events with those IDs emit `POST_PROCESSED_UPDATE`, print/log an error, and trigger a live alarm without changing the terminal status
- SLA tracking works correctly across time

### DB Checkpoint

In DB mode, the engine tracks a composite checkpoint:

```python
self._checkpoint = (_epoch(), -2, -1)   # (inserted_at, sort_order, id)

event_checkpoint = (event["inserted_at"], sort_order, event["id"])
if event_checkpoint > self._checkpoint:
    self._checkpoint = event_checkpoint
```

The next DB poll queries by `(inserted_at, sort_order, id)`, not just `inserted_at`. This avoids skipping records when multiple trades or confirmations share the same timestamp.

### Error Handling in the Loop

```python
while self._running:
    try:
        self._poll()
    except Exception as exc:
        # Log the error
        # Fire a POLL_ERROR alarm
        # Wait and retry — do NOT crash
    
    if self._running:
        time.sleep(self._poll_interval)
```

A poll failure (e.g., the Excel file is temporarily locked, or PostgreSQL temporarily drops the connection) does **not** crash the engine. It fires an alarm, waits one poll interval, and retries. In DB mode, the engine first attempts to reopen the DB connection and retries the failed poll once immediately.

---

## Starting and Stopping

### Starting (from `main.py`)

```python
engine = LiveEngine(
    reconciler    = reconciler,
    reporter      = reporter,
    heartbeat     = hb,
    poll_interval = 10,           # seconds
    file_poller   = FileLivePoller(trades_path, confs_path),
    log           = log,
)
engine.run()   # blocks until stopped
```

### Stopping gracefully (from a signal handler)

```python
engine.stop()   # sets _running = False
# The current poll cycle finishes, then _shutdown() is called
```

`stop()` does not kill the process — it just signals the loop to exit after the current iteration. This ensures no results are lost mid-processing.

---

## Poll Interval Tuning

| `POLL_INTERVAL` | Behaviour |
|-----------------|-----------|
| `5` | Check for new data every 5 seconds. Low latency, slightly more disk/DB activity. |
| `10` (default) | Good balance for most use cases |
| `60` | Suitable if trades arrive infrequently |

```bash
POLL_INTERVAL=5 MODE=live python main.py
```

---

## DB Mode vs File Mode

| Aspect | File mode | DB mode |
|--------|-----------|---------|
| Poll method | `FileLivePoller.poll()` | `db.poll_new_events(conn, since=checkpoint)` |
| New data detection | File mtime change + seen-ID dedupe | Composite checkpoint `(inserted_at, sort_order, id)` |
| State storage | In-memory only | Results written to `reconciliation_results` |
| Restart recovery | Starts fresh | New process starts fresh; within a running process, lost DB connections are re-opened automatically |

### DB connection loss and recovery

In live DB mode, a temporary PostgreSQL outage is handled in-process:

1. A failed poll logs an error and raises a `POLL_ERROR` alarm.
2. The engine reconnects to PostgreSQL and retries that poll once.
3. The heartbeat monitor and `ResultPersister` are rebound to the new connection.
4. If a result flush fails, the buffered rows are kept in memory, the engine reconnects, and the flush is retried once.

If reconnect succeeds, the process continues without a manual restart. If reconnect or the retry fails, the live loop falls back to its normal error handling and will try again on the next poll cycle.

---

## Practical Example — End-to-End Live Run

```
[startup]
  → enable_live_mode()
  → print "🟢 LIVE MODE ACTIVE"

[poll #1 at T=0s]
  → FileLivePoller detects trades.xlsx was modified
  → returns 10 new trade events
  → Reconciler processes all 10 (some match pending confirmations, some go to pending)
  → SLA sweep: nothing yet old enough to breach
  → heartbeat.ping() × 10

[poll #2 at T=10s]
  → no file changes → returns empty
  → heartbeat is still pinged
  → SLA sweep still runs against current wall-clock time

[poll #3 at T=20s]
  → confs.xlsx modified
  → returns 8 new confirmation events
  → 7 match pending trades → 7 PROCESSED emitted
  → 1 confirmation has no match → stays pending
  → any prior SLA-breached trade can still match if one of these confirmations is valid

[Ctrl-C received]
  → engine.stop() called
  → current poll finishes
  → _shutdown():
      reconciler.flush()  → final UNMATCHED / UNCONFIRMED_CONFIRMATION
      reporter.finalize()  → writes run.log, results.json, final_summary.json
      disable_live_mode()
  → print "🔴 LIVE MODE STOPPED  (polls=15, events=48)"
```

---

## Technical Notes

- **`pandas` is imported locally** inside `FileLivePoller.poll()` — this avoids import overhead when the module is loaded but not used in file mode.
- **`get_alarm_manager` is imported locally** inside `run()` and `_shutdown()` — same reason, and to avoid circular imports at module load time.
- **`_POLL_INTERVAL`** is read from the environment at module import time. It can be overridden per-instance via the `poll_interval` constructor argument.
