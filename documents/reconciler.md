# `src/reconciler.py` — Core Matching Engine

## Plain-English Summary

The Reconciler is the **brain** of the system. Its job is to pair up internal trades with broker confirmations. Think of it like a post office clerk who receives parcels (trades) and delivery confirmations from a courier company and must match each parcel to its confirmation.

- If a match is found → mark it **PROCESSED**
- If no match arrives within 2 hours → escalate as **SLA_BREACH**
- If a late valid match arrives after an SLA breach → emit a later **PROCESSED** result
- If an entity already reached **PROCESSED** → reject later duplicate events for that trade or confirmation ID as **POST_PROCESSED_UPDATE**
- If at the very end there are still unmatched items → mark them **UNMATCHED** or **UNCONFIRMED_CONFIRMATION**
- If a trade could match multiple confirmations and it's impossible to decide → mark it **AMBIGUOUS**

---

## Key Constants

```python
SLA_HOURS   = 2       # a record must be matched within 2 hours
MATCH_FIELDS = [      # all seven fields must agree for a match
    "instrument", "price", "volume", "fee",
    "currency", "trader", "broker"
]
```

---

## How Matching Works

### Step 1 — Economic field equality

Two records are candidates if **all seven economic fields** agree:

| Field | Rule |
|-------|------|
| `instrument` | Exact string match (case-sensitive) |
| `price` | Float, rounded to **4 decimal places** |
| `volume` | Exact integer |
| `fee` | Float, rounded to **4 decimal places** |
| `currency` | Exact string |
| `trader` | Exact string |
| `broker` | Exact string |

**Why rounding for price and fee?** Floating-point arithmetic can produce tiny differences like `100.0` vs `100.00000000001`. Rounding to 4 decimal places eliminates this noise without masking real discrepancies.

**Practical example:**

```
Trade:        APPLE  USD  500.00  x 100  fee=2.50  Alice  BrokerA
Confirmation: APPLE  USD  500.00  x 100  fee=2.50  Alice  BrokerA  ✅ MATCH

Trade:        APPLE  USD  500.00  x 100  fee=2.50  Alice  BrokerA
Confirmation: APPLE  USD  500.00  x 100  fee=12.5  Alice  BrokerA  ❌ FEE MISMATCH
```

---

### Step 2 — 24-hour interval

The `created_at` values of both records must fall within a **24-hour interval**. This tolerates the natural delay between a trade happening and it being entered into the system.

There is no directional ordering rule between the two `created_at` values. A confirmation can be created before, at the same time as, or after the internal trade, as long as both timestamps are within 24 hours of each other.

```python
if abs((event["created_at"] - other["created_at"]).total_seconds()) > 24 * 60 * 60:
    continue
```

**Practical example:**

```
Trade created_at:        2026-04-22 23:30
Confirmation created_at: 2026-04-23 00:15  ✅ valid (crosses midnight but within 24h)
Confirmation created_at: 2026-04-23 23:31  ❌ invalid (> 24h apart)
Confirmation created_at: 2026-04-22 22:00  ✅ valid if economic fields match
```

---

### Step 3 — Tie-breaking

When multiple records satisfy both criteria, the one whose `created_at` is **closest in time** to the incoming event is selected.

```python
def delta(c):
    return abs((c["created_at"] - event["created_at"]).total_seconds())

sorted_cands = sorted(candidates, key=delta)
best = sorted_cands[0]
```

If two candidates are **equally close** (same delta), the match is flagged **AMBIGUOUS** — the engine cannot decide automatically, so it leaves both pending for Operations to resolve.

### Duplicate trade economics log

Before a valid trade enters normal matching, the engine checks all earlier valid trades seen in the current run. If another trade has the same economic fields and the two `created_at` values differ by **less than 24 hours**, it writes a `TRADE_DUPLICATE_ECONOMICS` warning to `output/events.log`.

This log is diagnostic only. It does not mark the trade as failed and does not replace matching rules:

- closest `created_at` wins if there is a unique closest candidate
- equal closest candidates emit `AMBIGUOUS`
- unmatched duplicates can still later emit SLA/final statuses

---

## Pending Queues

The Reconciler maintains two in-memory dictionaries:

```python
self._pending_trades: dict[int, dict]  # trade_id → event dict
self._pending_confs:  dict[int, dict]  # confirmation_id → event dict
```

When a trade arrives:
1. Search `_pending_confs` for a matching confirmation
2. If found → emit PROCESSED, remove confirmation from queue
3. If not found → add trade to `_pending_trades`

When a confirmation arrives:
1. Search `_pending_trades` for a matching trade
2. If found → emit PROCESSED, remove trade from queue
3. If not found → add confirmation to `_pending_confs`

Before **every single event**, the SLA sweep runs using the incoming event's `inserted_at`. This guarantees statuses that are due at 15:00 are emitted before processing events inserted after 15:00. In live mode, the engine can also call `sweep(as_of=...)` between polls without finalising pending records.

---

## SLA Sweep — `_sweep_sla(now)`

Before each event is processed, the engine checks both pending queues:

```python
cutoff = now - timedelta(hours=SLA_HOURS)   # 2 hours ago

for trade in pending_trades:
    if trade["inserted_at"] <= cutoff:
        emit SLA_BREACH
        remember that this trade already breached
```

The record is **not removed from the queue after the breach is emitted**. This means:
- Each SLA breach is reported exactly once
- The record can still match a late-arriving valid counterpart
- The later `PROCESSED` result becomes the terminal status in the result history

Internally, separate sets track which trade IDs and confirmation IDs have already emitted SLA breach statuses. That prevents repeated SLA alarms while preserving the pending queues for late matching.

Once a record reaches `PROCESSED`, the matched trade ID and confirmation ID are stored in terminal processed sets. Any later duplicate event with either ID emits `POST_PROCESSED_UPDATE`, is printed as an error, is written to the result stream and structured logs, and triggers a live alarm. The duplicate event is not matched or queued, so `PROCESSED` cannot be changed to another status.

### `sweep(as_of)` — Live-Mode SLA Check

`sweep(as_of)` is a thin public wrapper around `_sweep_sla(...)`.

Use it in live mode when you want to:
- advance SLA monitoring based on wall-clock time
- keep pending trades/confirmations available for future matching
- avoid turning every between-poll pending item into a final `UNMATCHED` / `UNCONFIRMED_CONFIRMATION`

---

## flush() — End of Stream

Called after all events have been processed, or when live mode is shutting down. Emits final statuses for anything still pending and not already reported as an SLA breach:

| Still pending | Status emitted |
|---------------|----------------|
| Trade | `UNMATCHED` |
| Confirmation | `UNCONFIRMED_CONFIRMATION` |

```python
reconciler.flush(as_of=last_event["inserted_at"])
```

In other words:
- `sweep()` = check SLA only
- `flush()` = finalize everything still pending

Late matches can happen after `SLA_BREACH` / `SLA_BREACH_CONFIRMATION`. The engine emits both results in order, for example:

```python
[
    {"status": "SLA_BREACH", "trade_id": 1, "confirmation_id": None, ...},
    {"status": "PROCESSED", "trade_id": 1, "confirmation_id": 101, ...},
]
```

Consumers should treat `PROCESSED` as terminal. Before `PROCESSED`, newer statuses can supersede older ones, for example `SLA_BREACH` followed by `PROCESSED`. After `PROCESSED`, later duplicate or stale rows are reported as `POST_PROCESSED_UPDATE` but must not change the current status.

---

## Result Dictionary Structure

Every result emitted via `on_result(...)` has this shape:

```python
{
    "status":          "PROCESSED",           # see status codes below
    "trade_id":        1234,                  # None if no trade involved
    "confirmation_id": 5678,                  # None if no confirmation
    "trade_event":     { ... },               # full trade dict or None
    "conf_event":      { ... },               # full confirmation dict or None
    "triggered_at":    datetime(...),         # when this result was produced
    "reason":          "Trade 1234 has been pending for more than 2h...",
}
```

### Status Codes

| Status | Meaning |
|--------|---------|
| `PROCESSED` | Trade matched with a confirmation — all terms agree |
| `SLA_BREACH` | Trade exceeded 2-hour window without a matching confirmation |
| `SLA_BREACH_CONFIRMATION` | Confirmation exceeded 2-hour window without a matching trade |
| `AMBIGUOUS` | Multiple candidates — tie-breaking failed |
| `POST_PROCESSED_UPDATE` | Update arrived for a trade or confirmation ID that already reached terminal `PROCESSED` |
| `DATA_QUALITY_ERROR` | Record-level timestamp integrity failure, e.g. `created_at > inserted_at` |
| `UNMATCHED` | Trade still pending at end of stream |
| `UNCONFIRMED_CONFIRMATION` | Confirmation still pending at end of stream |

---

## Real-World Edge Cases (from test data)

| Case | What happened | Status |
|------|--------------|--------|
| Fee mismatch | Trade fee = 10.0, confirmation fee = 12.5 | `SLA_BREACH` for both |
| Trader name typo | "Donald Duck" vs "Donlad Duck" | `SLA_BREACH` for both |
| Instrument alias | "NVIDIA" vs "NVDA" | `SLA_BREACH` for both |
| Duplicate trades | Two TESLA trades, one confirmation | `AMBIGUOUS`, then `SLA_BREACH` |
| Cross-midnight but within 24h | Trade late evening, confirmation after midnight | `PROCESSED` |
| Reversed created_at order | Confirmation `created_at` before trade `created_at`, within 24 hours | `PROCESSED` if economic fields match |
| Delayed confirmation | Trade at 18:12, confirmation at 21:17 | Trade: `SLA_BREACH`, confirmation: `UNCONFIRMED_CONFIRMATION` if still pending at final flush |

---

## Usage Example

```python
from src.reconciler import Reconciler

results = []
rec = Reconciler(on_result=results.append)

# Feed events in inserted_at order
for event in event_stream:
    rec.process(event)

# Emit final statuses for anything still pending
rec.flush(as_of=last_event["inserted_at"])

print(results)
# [
#   {"status": "PROCESSED",   "trade_id": 1, "confirmation_id": 101, ...},
#   {"status": "SLA_BREACH",  "trade_id": 2, "confirmation_id": None, ...},
#   ...
# ]
```

---

## Technical Notes

- **Stateless between instantiations.** Each `Reconciler` is a fresh instance. For live mode, a single instance is kept alive across polls — this is what makes incremental processing work.
- **O(n·m) matching** where n = pending trades and m = pending confirmations. For typical intraday volumes (hundreds to low thousands) this is negligible.
- **Thread safety:** Not thread-safe. The `Reconciler` is always called from a single thread.
