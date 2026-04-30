# `src/heartbeat.py` — Background Liveness Monitor

## Plain-English Summary

`heartbeat.py` runs as a background thread and periodically checks that the engine is still alive and healthy. Think of it like a nurse in an intensive care unit who checks on a patient every 30 seconds and hits an alarm button if there is no response.

It checks two things:
1. **Database connectivity** — can it still reach PostgreSQL? (`SELECT 1`)
2. **Application liveness** — has the main loop pinged recently?

If either check fails in live mode, an alarm is fired immediately.

---

## How the Liveness Check Works

The main processing loop calls `heartbeat.ping()` after processing every event, and the live engine also pings on idle polls:

```python
for event in new_events:
    reconciler.process(event)
    hb.ping()              # ← "I'm still alive"
```

The heartbeat thread checks the gap between now and the last ping:

```python
elapsed = (now - self._last_ping).total_seconds()
if elapsed > stale_threshold:
    # Application appears stalled
    alarm.fire(code="APP_STALE", ...)
```

**Practical example:** The live engine is running, the market is quiet, and no new records arrive for five minutes. That should stay healthy because idle polls still call `ping()`. By contrast, if the poll loop blocks completely and stops pinging, the heartbeat will eventually fire `APP_STALE`.

---

## Configuration

```bash
HEARTBEAT_INTERVAL=30   # seconds between checks (default: 30)
HEARTBEAT_STALE=120     # seconds without a ping before APP_STALE (default: 120)
```

For short batch runs, the stale alarm is usually irrelevant. In live mode it is specifically meant to detect a stuck poll loop, not a quiet market.

---

## Start / Stop Lifecycle

```python
hb = HeartbeatMonitor(db_conn=conn)   # conn=None for file mode
hb.start()    # launches background daemon thread

# ... main work ...

hb.stop()     # signals thread to exit and wakes the sleeping thread immediately
```

The thread is created as a **daemon thread** (`daemon=True`). It also uses an internal wake event, so `stop()` interrupts the sleep instead of waiting for the full heartbeat interval to elapse.

---

## Background Loop

```
every HEARTBEAT_INTERVAL seconds:
    1. Check DB connectivity (_check_db)
    2. Check app liveness   (_check_app_liveness)
    3. Write status to heartbeat_status.json (always current state)
    4. Append status to heartbeat.log (full history)
    5. Fire alarms if anything failed (_maybe_alarm)
    6. Print a one-liner to stdout
```

Console output per beat:
```
💓  [2026-04-22T14:30:31]  beat #1  db=OK  app=OK  ✅
💓  [2026-04-22T15:03:01]  beat #6  db=OK  app=STALE  ⚠️
```

---

## Output Files

### `output/heartbeat_status.json`

Always reflects the **most recent beat** only (overwritten each time):

```json
{
  "beat": 6,
  "checked_at": "2026-04-22T15:03:01.123456+00:00",
  "uptime_seconds": 150,
  "db_mode": true,
  "db_ok": true,
  "db_message": "PostgreSQL reachable — SELECT 1 OK",
  "app_ok": false,
  "app_message": "No event processed for 135s (threshold=120s) — application may be stalled",
  "overall": "DEGRADED"
}
```

This file is ideal for external monitoring scripts that periodically check the engine status.

### `output/heartbeat.log`

One JSON line per beat — full history:

```json
{"beat": 1, "checked_at": "...", "overall": "OK", ...}
{"beat": 2, "checked_at": "...", "overall": "OK", ...}
{"beat": 6, "checked_at": "...", "overall": "DEGRADED", ...}
```

---

## Alarm Dispatch

```python
def _maybe_alarm(self, status, db_ok, db_msg, app_ok, app_msg, now):
    if not db_ok:
        self._alarm.fire(level="CRITICAL", code="DB_UNREACHABLE", ...)
    if not app_ok:
        self._alarm.fire(level="HIGH",     code="APP_STALE", ...)
```

Note: both alarms can fire in the same beat if both checks fail simultaneously.

| Alarm code | Level | Trigger |
|------------|-------|---------|
| `DB_UNREACHABLE` | CRITICAL | PostgreSQL `SELECT 1` raised an exception |
| `APP_STALE` | HIGH | No `ping()` received within `STALE_THRESHOLD` seconds |

In live DB mode, `DB_UNREACHABLE` can be transient: the live engine may reopen the DB connection and continue processing after the alarmed beat.

---

## DB Connectivity Check

```python
def _check_db(self) -> tuple[bool, str]:
    if self._conn is None:
        return True, "DB mode disabled (file-only run)"
    try:
        with self._conn.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        return True, "PostgreSQL reachable — SELECT 1 OK"
    except Exception as exc:
        return False, f"PostgreSQL unreachable: {type(exc).__name__}: {exc}"
```

In file-only mode (`db_conn=None`) the DB check always returns `True` so it never produces a false alarm.

---

## Practical Example — Integrating a Custom Monitor

You can use `heartbeat_status.json` in a shell script to build a simple external health check:

```bash
#!/bin/bash
STATUS=$(python3 -c "
import json
with open('output/heartbeat_status.json') as f:
    d = json.load(f)
print(d['overall'])
")

if [ "$STATUS" != "OK" ]; then
    echo "ALERT: Reconciliation engine is DEGRADED"
    exit 1
fi
```

---

## Technical Notes

- **Lazy imports:** `get_logger()` and `get_alarm_manager()` are imported inside `start()` to avoid circular import problems at module load time.
- **Beat errors are swallowed:** If `_beat()` itself raises an exception (e.g., a JSON serialisation error), it is caught and printed but the heartbeat thread continues running. The monitor must never crash the engine.
- **Interruptible shutdown:** `stop()` sets an internal wake event before joining, so a sleeping heartbeat thread exits promptly instead of waiting out the entire interval.
- **Files only in live mode:** `heartbeat.log` and `heartbeat_status.json` are only populated when the heartbeat is actually started. In offline batch mode you can choose not to start it, though `main.py` starts it for all run modes.
