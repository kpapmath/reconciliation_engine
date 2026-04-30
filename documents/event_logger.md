# `src/event_logger.py` — Structured Event Logger

## Plain-English Summary

`event_logger.py` is the **audit trail recorder** for the engine. While `alarm.py` shouts loudly when something goes wrong, `event_logger.py` quietly and methodically writes down *everything* that happens — every trade ingested, every match made, every signal received.

Think of it as the black box flight recorder on an aircraft. Even if the alarm system is off (batch mode), the logger is always recording. If something goes wrong later, you can open `output/events.log` and reconstruct exactly what happened and in what order.

---

## What It Writes

All events go to `output/events.log` — an append-only file that **survives restarts and accumulates across runs**. This is intentional: you should never lose the history of what the engine processed.

Two handlers are attached:
- **File handler** (`DEBUG` level): writes both human-readable lines and JSON detail lines
- **Console handler** (`INFO` level): prints human-readable lines to stdout only

```
2026-04-22 14:30:01  INFO      [TRADE_INGESTED]    id=42  instrument=APPLE  price=150.5 ...
2026-04-22 14:30:01  DEBUG       JSON={"category": "TRADE_INGESTED", "trade_id": 42, ...}
```

The `DEBUG` JSON lines are written to the file only — they do not appear on the console. This makes the file easy to parse programmatically (grep for `JSON=` to get structured data).

---

## Log File Configuration

```python
_MAX_BYTES    = 5 * 1024 * 1024   # 5 MB per file
_BACKUP_COUNT = 3                  # keeps 3 rotated backups
```

The file handler uses a `RotatingFileHandler`. When `events.log` reaches 5 MB, it is renamed to `events.log.1`, the previous `.1` becomes `.2`, and so on up to `.3`. Old `.3` files are deleted. This prevents unbounded disk usage.

---

## Event Categories

### Ingestion Events

#### `trade_ingested(event)`
Logged every time a trade record enters the reconciliation stream.

```
[TRADE_INGESTED]    id=42  instrument=APPLE  price=150.5  volume=100  fee=2.5  currency=USD  trader=Alice  broker=BrokerA  created_at=...  inserted_at=...
```

#### `conf_ingested(event)`
Same for broker confirmations.

```
[CONF_INGESTED]     id=101  instrument=APPLE  price=150.5  ...
```

---

### Reconciliation Result Events

#### `trade_processed(trade, conf, triggered_at)`
A trade was successfully matched with a confirmation.

```
[RECON_PROCESSED]         trade_id=42  confirmation_id=101  instrument=APPLE  ...
```

#### `trade_sla_breach(trade, triggered_at, reason)`
A trade exceeded the 2-hour SLA.

```
[RECON_SLA_BREACH]        trade_id=2596  instrument=AMAZON  ...  reason='Trade 2596 has been pending...'
```

#### `conf_sla_breach(conf, triggered_at, reason)`
A confirmation exceeded the 2-hour SLA.

```
[RECON_SLA_BREACH_CONF]   confirmation_id=72141  instrument=AMAZON  ...
```

#### `trade_ambiguous(trade_or_conf, kind, triggered_at, reason)`
Multiple match candidates — manual review needed.

```
[RECON_AMBIGUOUS]         trade_id=3961  instrument=TESLA  ...
```

#### `trade_duplicate_economics(trade, duplicates, triggered_at)`
A valid internal trade has the same economic fields as one or more earlier valid internal trades, and the `created_at` values differ by less than 24 hours.

```
[TRADE_DUPLICATE_ECONOMICS]  trade_id=2  duplicate_trade_ids=[1]  closest_trade_id=1  instrument=APPLE  ...
```

#### `trade_unmatched(trade, triggered_at, reason)`
Trade reached end-of-stream with no confirmation.

```
[RECON_UNMATCHED]         trade_id=6054  instrument=ASML  ...
```

#### `conf_orphan(conf, triggered_at, reason)`
Confirmation reached end-of-stream with no matching trade.

```
[RECON_ORPHAN_CONF]       confirmation_id=60566  instrument=ASML  ...
```

#### `post_processed_update(event, triggered_at, reason)`
A trade or confirmation update arrived after the entity already reached terminal `PROCESSED`.

```
[RECON_POST_PROCESSED_UPDATE]  trade_id=42  kind=trade  instrument=APPLE  ...
```

### Engine Lifecycle Events

#### `engine_start(trades_path, confs_path)`
Logged immediately when the engine begins a run.

```
[ENGINE_START]      trades=internal_trades.xlsx  confirmations=external_confirmations.xlsx  pid=12345  at=2026-04-22T14:30:00
```

#### `engine_stop(total_events)`
Logged when the engine finishes cleanly.

```
[ENGINE_STOP]       total_events_processed=98  at=2026-04-22T14:30:45
```

#### `engine_restart(reason)`
Logged if `output/events.log` already existed when the engine started. Also fires a LOW alarm in live mode.

```
[ENGINE_RESTART]    reason='output/events.log from a previous run detected'  pid=12345  ...
                    NOTE: previous run detected — review prior partial state if needed.
```

**Practical example:** You run the engine, it processes some trades, you Ctrl-C it. When you start it again, `ENGINE_RESTART` appears at the top of the new run's log. Operations can see the gap and check if any trades were left unresolved.

#### `engine_interrupt()`
Logged when Ctrl-C (SIGINT) is received.

```
[ENGINE_INTERRUPT]  SIGINT (Ctrl-C) received  pid=12345  ...
                    NOTE: partial run — results may be incomplete.
```

#### `engine_terminate()`
Logged when SIGTERM is received (e.g. Docker container stop).

```
[ENGINE_TERMINATE]  SIGTERM received  pid=12345  ...
```

#### `engine_crash(exc)`
Logged when an unhandled exception crashes the engine. Includes the full traceback.

```
[ENGINE_CRASH]      exception=RuntimeError: database connection lost  pid=12345  ...
```

---

## Restart Detection (How It Works)

`main.py` checks the log file on startup:

```python
if _EVENTS_LOG.exists() and _EVENTS_LOG.stat().st_size > 0:
    log.engine_restart(reason="output/events.log from a previous run detected")
```

Since `events.log` is append-only, its mere existence and non-zero size indicates a previous run. This is a simple but robust restart detection mechanism that doesn't require any database state. It does not restore pending reconciliation state by itself; it only records that a prior run existed.

---

## Singleton Pattern

Like `AlarmManager`, `EventLogger` is a process-wide singleton:

```python
from src.event_logger import get_logger

log = get_logger()   # always the same instance
log.trade_ingested(event)
```

This ensures the single rotating file handler is only attached once and the logger is consistent across all modules.

---

## Practical Usage Example

```python
from src.event_logger import get_logger
from pathlib import Path

log = get_logger()

# Mark the start of a run
log.engine_start(Path("internal_trades.xlsx"), Path("external_confirmations.xlsx"))

# Log ingestion
log.trade_ingested({
    "id": 42, "instrument": "APPLE", "price": 150.5,
    "volume": 100, "fee": 2.5, "currency": "USD",
    "trader": "Alice", "broker": "BrokerA",
    "created_at": "2026-04-22 14:00", "inserted_at": "2026-04-22 14:05",
})

# Log a result
log.trade_processed(trade_event, conf_event, triggered_at)

# Mark the end
log.engine_stop(total_events=98)
```

---

## Reading the Log Programmatically

Because every structured event has a corresponding JSON debug line, you can easily parse the log:

```bash
# Show all SLA breaches
grep '"category": "RECON_SLA_BREACH"' output/events.log | python3 -c "
import sys, json
for line in sys.stdin:
    obj = json.loads(line.split('JSON=')[1])
    print(f\"Trade {obj['trade_id']} - {obj['instrument']}\")
"
```

---

## Technical Notes

- **Logger name:** `recon.events` (prevents interference with root logger or third-party libraries)
- **propagate = False** ensures log records don't bubble up to the root logger and get double-printed
- **File open mode:** `"a"` (append) — never truncated, safe across restarts
- **Thread safety:** Python's built-in `logging` module is thread-safe; calls from the heartbeat thread are safe
