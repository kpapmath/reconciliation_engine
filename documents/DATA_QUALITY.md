# Data Quality — Validation & Error Handling

## ✅ IMPLEMENTED: `created_at` vs `inserted_at` Validation

This check has been **fully implemented** across all layers of the system.

Pair matching uses a 24-hour `created_at` interval, but it does not require the internal trade timestamp to be earlier than the broker confirmation timestamp.

### What Was Added

1. **Reconciler (HIGH Priority)** — `src/reconciler.py`
   - Added check in `Reconciler.process()`
   - Events with `created_at > inserted_at` emit `DATA_QUALITY_ERROR` status
   - Bad records are rejected immediately and do not enter pending queues

2. **Loader (MEDIUM Priority)** — `src/loader.py`
   - Added check in `_row_to_event()`
   - Logs `[DATA_QUALITY]` warning in `events.log` when loading Excel files
   - Event dict is still created but flagged for downstream processing

3. **Database (MEDIUM Priority)** — `src/db.py`
   - Added checks in `load_trades_from_excel()` and `load_confirmations_from_excel()`
   - Logs `[DB_LOAD_TRADES]` / `[DB_LOAD_CONFS]` warnings with affected row counts and example IDs
   - Data is still loaded but flagged in audit trail

### Test Coverage

Three comprehensive tests added to `tests/test_reconciler.py::TestDataQuality`:

1. ✅ `test_created_at_after_inserted_at_is_rejected` — Verifies `DATA_QUALITY_ERROR` is emitted
2. ✅ `test_created_at_after_inserted_at_prevents_matching` — Confirms bad records don't enter pending queues
3. ✅ `test_valid_trade_with_created_at_before_inserted_at_is_accepted` — Confirms valid records still process

### Behaviour

**When a record arrives with `created_at > inserted_at`:**

```
Reconciler.process(bad_event)
  ├─ Check: created_at > inserted_at? YES
  ├─ Emit: DATA_QUALITY_ERROR status
  ├─ Details: Full reason explaining timestamp inconsistency
  ├─ Event: Both trade_event and conf_event populated
  └─ Return: Skip all further processing (no pending queue, no SLA tracking)
```

**Example output in `results.json`:**

```json
{
  "status": "DATA_QUALITY_ERROR",
  "trade_id": 42,
  "confirmation_id": null,
  "triggered_at": "2026-04-22 14:32:00",
  "trade": {
    "id": 42,
    "instrument": "APPLE",
    "created_at": "2026-04-22 15:00",
    "inserted_at": "2026-04-22 14:30"
  },
  "reason": "Trade 42 has created_at (2026-04-22 15:00:00+00:00) after inserted_at (2026-04-22 14:30:00+00:00). This indicates a data quality issue. Records cannot be logged before they are created."
}
```

## Other Potential Data Quality Checks

| Check | Why | Status |
|-------|-----|--------|
| `created_at ≤ inserted_at` | Records can't be logged before creation | ✅ **DONE** |
| `created_at` not in future | Prevents impossible timestamps | ⏳ Future |
| `instrument` not empty | Requires at least some identifier | ✅ Implicit (Excel headers) |
| `price > 0` | Economic value must be positive | ⏳ Future |
| `volume > 0` | Trade size must be positive | ⏳ Future |
| `fee ≥ 0` | Fees can't be negative | ⏳ Future |
| `trader` not empty | Must identify trader | ✅ Implicit (Excel headers) |
| `broker` not empty | Must identify broker | ✅ Implicit (Excel headers) |
| Duplicate IDs | Trade/confirmation IDs are unique | ✅ DB PRIMARY KEY |

---

## How to Use

### In offline mode
Bad records will appear in `output/results.json` with `status: "DATA_QUALITY_ERROR"`.

### In live mode  
Bad records will:
1. Appear in `output/results.json` with `status: "DATA_QUALITY_ERROR"`
2. Be logged in `output/events.log` at ingestion time
3. Be included in `output/run.log`

Generic data-quality errors do not fire alarms. Alarms are reserved for live reconciliation conditions such as SLA breaches, ambiguous matches, unmatched/orphan final outcomes, and post-processed updates.

### Inspecting bad records
```bash
# Find all data quality errors in results
grep '"status": "DATA_QUALITY_ERROR"' output/results.json | python -m json.tool

# Check loader warnings
grep DATA_QUALITY output/events.log
grep DB_LOAD output/events.log
```

---

## Test Results

All tests pass including the 3 new data quality tests:

```
tests/test_reconciler.py::TestDataQuality::test_created_at_after_inserted_at_is_rejected PASSED
tests/test_reconciler.py::TestDataQuality::test_created_at_after_inserted_at_prevents_matching PASSED
tests/test_reconciler.py::TestDataQuality::test_valid_trade_with_created_at_before_inserted_at_is_accepted PASSED

Additional temporal-order tests also pass in the current suite.
```
