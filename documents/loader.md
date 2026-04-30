# `src/loader.py` — Event Stream Builder

## Plain-English Summary

`loader.py` is the **data ingestion layer** for file mode. Its job is to read two Excel files — one containing internal trades, one containing broker confirmations — and merge them into a single time-ordered sequence of events, as if they were arriving one-by-one over a wire.

Think of it like a DJ who receives two playlists (trades and confirmations) and weaves them into a single chronological set based on the time each record was logged into the system.

---

## What It Reads

### `internal_trades.xlsx`

| Column | Type | Description |
|--------|------|-------------|
| `trade_id` | int | Unique identifier (M series) |
| `inserted_at` | datetime | When the record was logged in the system |
| `created_at` | datetime | When the trade actually occurred |
| `instrument` | str | e.g. `APPLE`, `TESLA`, `NVIDIA` |
| `price` | float | Per-unit price |
| `volume` | int | Number of units |
| `fee` | float | Transaction fee |
| `currency` | str | e.g. `USD`, `EUR` |
| `trader` | str | Trader name |
| `broker` | str | Broker name |

### `external_confirmations.xlsx`

Same columns, but `trade_id` is replaced by `confirmation_id` (N series). These IDs are **independent** — trade 42 has no relationship to confirmation 42.

---

## Key Functions

### `event_stream(trades_path, confirmations_path)` → `Iterator[dict]`

The main public function. Returns a generator that yields events in `inserted_at` order.

```python
from src.loader import event_stream

for event in event_stream("internal_trades.xlsx", "external_confirmations.xlsx"):
    print(event["kind"], event["id"], event["instrument"])
```

**Output:**
```
confirmation 45 APPLE
trade        12 APPLE
trade        18 MSFT
confirmation 67 MSFT
...
```

**Tie-breaking rule:** When a trade and a confirmation share the exact same `inserted_at`, the **confirmation comes first**. This gives it a head-start in the matching window, slightly reducing false SLA breaches.

---

### `_row_to_event(row, kind)` → `dict`

Converts a raw pandas row (dict) into a normalised event dict. This is the canonical event shape used everywhere in the system.

```python
{
    "kind":        "trade",           # or "confirmation"
    "id":          42,                # trade_id or confirmation_id
    "inserted_at": datetime(...),     # timezone-aware
    "created_at":  datetime(...),
    "instrument":  "APPLE",           # stripped of whitespace
    "price":       150.5,             # float
    "volume":      100,               # int
    "fee":         2.5,               # float
    "currency":    "USD",             # stripped
    "trader":      "Alice",           # stripped
    "broker":      "BrokerA",         # stripped
    "raw":         { original dict }, # kept for debugging
}
```

String fields are stripped of leading/trailing whitespace because raw Excel data often has invisible padding.

---

### `_load_trades(path)` / `_load_confirmations(path)`

Private helpers that:
1. Read the Excel file using `pandas.read_excel`
2. Parse `inserted_at` and `created_at` as datetimes
3. Sort by `inserted_at` and reset the index

---

## Logging

For every event that passes through `event_stream`, the loader calls the structured logger:

```python
if event["kind"] == "trade":
    log.trade_ingested(event)   # → [TRADE_INGESTED] in events.log
else:
    log.conf_ingested(event)    # → [CONF_INGESTED]  in events.log
```

This creates a complete audit trail of every record that entered the reconciliation pipeline.

---

## Practical Example — Full Flow

```python
from src.loader import event_stream
from src.reconciler import Reconciler

results = []
rec = Reconciler(on_result=results.append)

events = list(event_stream("internal_trades.xlsx", "external_confirmations.xlsx"))

print(f"Total events: {len(events)}")
print(f"Trades:        {sum(1 for e in events if e['kind'] == 'trade')}")
print(f"Confirmations: {sum(1 for e in events if e['kind'] == 'confirmation')}")

# Events are already sorted — feed them directly to the reconciler
for event in events:
    rec.process(event)
```

---

## What It Does NOT Do

- It does **not** perform any matching logic (that is the Reconciler's job)
- It does **not** write to any output files
- It does **not** poll for changes over time (that is the FileLivePoller's job in `live_engine.py`)
- It reads the files **once** and returns a complete sorted stream

---

## Technical Notes

- **Dependency:** `pandas` and `openpyxl` must be installed (`requirements.txt`)
- **Memory:** Both files are loaded into memory in full before yielding any events. For extremely large datasets this could be a concern, but for intraday trade volumes (hundreds to low thousands of rows) it is fine.
- **Timezone:** `inserted_at` and `created_at` are not timezone-aware after loading from Excel. The `FileLivePoller` explicitly converts them to UTC; the batch loader relies on the Reconciler comparing datetimes that are all in the same implicit timezone.

