# `src/reporter.py` — Output Formatter

## Plain-English Summary

`reporter.py` is the **presentation layer**. It receives reconciliation results from the Reconciler and turns them into something humans can read and machines can process. Think of it as the printer at the end of a factory line — the factory (Reconciler) produces results, and the printer formats them into reports.

It produces three types of output:
1. **Coloured terminal output** — visible while the engine runs
2. **`output/run.log`** — a permanent human-readable report
3. **`output/results.json`** — a machine-readable JSON file for dashboards or downstream processing
4. **`output/final_summary.json`** — a current-state summary that collapses audit rows to terminal/current outcomes

In live mode it also fires real-time alarms for every problematic status.

---

## How It Works

### Receiving results — `handle_result(result)`

Every time the Reconciler produces an outcome, it calls `reporter.handle_result(result)`. The reporter routes it to the right formatter based on `result["status"]`:

```
PROCESSED                  → _processed()
UNMATCHED / SLA_BREACH     → _unmatched_trade()
UNCONFIRMED_CONFIRMATION
/ SLA_BREACH_CONFIRMATION  → _unmatched_conf()
AMBIGUOUS                  → _ambiguous()
anything else              → _generic()
```

After formatting, the result is appended to `self._records` for later JSON output.

---

### Writing output — `finalize()`

Called once at the end of a run (or when the live engine stops). It:

1. Builds a summary block with counts per status
2. Builds a final-status summary for the configured report period
3. Appends both summaries to the log lines
3. Writes the full log to `output/run.log`
4. Writes all results as JSON to `output/results.json`
5. Writes current/final summary JSON to `output/final_summary.json`

```python
reporter.finalize()
# → output/run.log written
# → output/results.json written
# → output/final_summary.json written
```

---

## Terminal Output Examples

### PROCESSED

```
[PROCESSED]  trade    42  ←→  confirmation   101  |  APPLE        USD   150.50 x   100  |  trader=Alice  broker=BrokerA
```

### SLA_BREACH

```
[SLA_BREACH ]  trade   2596  |  AMAZON       USD   320.00 x    50  |  trader=Donald Duck  broker=MegaBroker
             ↳  Trade 2596 (AMAZON, USD 320.0 x 50 ...) has been pending for more than 2h without a matching confirmation.
```

### AMBIGUOUS

```
[AMBIGUOUS     ]  trade    3961  |  TESLA        USD   890.00 x   200
             ↳  Trade 3961 (TESLA) has MULTIPLE matching confirmations: [19012]. Operations should verify...
```

## JSON Output Format (`output/results.json`)

```json
{
  "generated_at": "2026-04-22T21:00:00.123456",
  "total": 61,
  "results": [
    {
      "status": "PROCESSED",
      "trade_id": 42,
      "confirmation_id": 101,
      "triggered_at": "2026-04-22 14:35:00",
      "trade": {
        "kind": "trade",
        "id": 42,
        "instrument": "APPLE",
        "price": "150.5",
        "volume": 100,
        "fee": "2.5",
        "currency": "USD",
        "trader": "Alice",
        "broker": "BrokerA"
      },
      "confirmation": { ... },
      "reason": ""
    },
    {
      "status": "SLA_BREACH",
      "trade_id": 2596,
      "confirmation_id": null,
      "reason": "Trade 2596 (AMAZON) has been pending for more than 2h..."
    }
  ]
}
```

The `raw` key from the original event is deliberately excluded from JSON output to keep the file clean.

---

## Final Summary Output (`output/final_summary.json`)

`results.json` is an audit log: one input record may have multiple result rows over time. `final_summary.json` collapses that audit stream to terminal/current outcomes for a configurable period.

Period configuration:

```bash
python main.py --report-start 2026-03-06T00:00:00 --report-end 2026-03-07T23:59:59

# or environment variables
REPORT_START=2026-03-06T00:00:00 REPORT_END=2026-03-07T23:59:59 python main.py
```

The period filter is applied to result `triggered_at` timestamps.

The summary includes:
- final outcome counts
- total status changes
- trades with status changes, including the status history
- all entities with status changes, including confirmations
- final status per trade and confirmation entity

Final outcome counts use business-outcome units: `PROCESSED` is counted as one matched trade/confirmation pair, while non-processed statuses are counted as single final outcomes. This keeps `PROCESSED` aligned with the main run summary, where one processed result also means one matched pair. Outcome counts do not sum to `Entities summarized` because a processed pair contains two entities.

`PROCESSED` is terminal in this summary. If stale or duplicate audit rows appear after an entity already reached `PROCESSED`, they are reported as `POST_PROCESSED_UPDATE` in the full result stream but ignored for final-status and status-change calculations. A pre-processing status such as `SLA_BREACH` can still be followed by `PROCESSED`.

Example:

```json
{
  "period": {
    "field": "triggered_at",
    "start": "2026-03-06T00:00:00",
    "end": "2026-03-07T23:59:59"
  },
  "counting_note": "PROCESSED is counted as matched trade/confirmation pairs; other statuses are counted as single final outcomes. Outcome counts do not sum to Entities summarized because a processed pair contains two entities.",
  "final_status_counts": {
    "PROCESSED": 20,
    "SLA_BREACH": 5
  },
  "status_changes": {
    "total": 2,
    "entities_with_changes": 2,
    "entities": [
      {
        "entity_type": "trade",
        "entity_id": 1,
        "final_status": "PROCESSED",
        "history": [
          {"status": "SLA_BREACH", "triggered_at": "2026-03-06 15:00:00"},
          {"status": "PROCESSED", "triggered_at": "2026-03-06 15:05:00"}
        ]
      }
    ]
  }
}
```

---

## Alarm Integration (Live Mode Only)

The reporter fires alarms via `AlarmManager` for every problematic status. These are no-ops in offline mode.

| Status | Alarm fired |
|--------|-------------|
| `SLA_BREACH` | `alarms.recon_sla_breach(...)` — HIGH severity |
| `SLA_BREACH_CONFIRMATION` | `alarms.recon_sla_breach_conf(...)` — MEDIUM severity |
| `UNMATCHED` | `alarms.recon_unmatched(...)` — HIGH severity |
| `UNCONFIRMED_CONFIRMATION` | `alarms.recon_orphan_conf(...)` — MEDIUM severity |
| `AMBIGUOUS` | `alarms.recon_ambiguous(...)` — MEDIUM severity |
| `POST_PROCESSED_UPDATE` | `alarms.recon_post_processed_update(...)` — HIGH severity |

---

## Summary Block

At the end of every run, `_build_summary()` produces a block like this:

```
════════════════════════════════════════════════════════════════════════
  SUMMARY
════════════════════════════════════════════════════════════════════════
  Total results emitted : 64
  PROCESSED             : 38
  SLA_BREACH (trades)   : 14
  SLA_BREACH (confs)    :  9
  AMBIGUOUS             :  1
  DATA_QUALITY errors   :  2
  POST_PROCESSED updates: 0
  UNMATCHED (trades)    :  0
  ORPHAN confirmations  :  0
════════════════════════════════════════════════════════════════════════
```

---

## Helper: `_fmt_ts(ts)`

Converts a datetime to a human-readable string:

```python
_fmt_ts(datetime(2026, 4, 22, 14, 30))  # → "2026-04-22 14:30:00"
_fmt_ts(None)                            # → "N/A"
_fmt_ts("some string")                  # → "some string"
```

---

## Helper: `_strip_ansi(s)`

Removes ANSI colour codes before writing to the log file. The terminal sees colours; the log file gets clean plain text.

```python
_strip_ansi("\033[92m[PROCESSED]\033[0m  trade 42")
# → "[PROCESSED]  trade 42"
```

---

## Technical Notes

- **ANSI colours** are used for terminal output only. The log file always receives stripped text.
- **`output/` directory** is created automatically if it doesn't exist.
- **`run.log` is overwritten** on every run (not append-only). Use `events.log` for historical audit trails.
- **`results.json` is overwritten** on every run. For historical results use the `reconciliation_results` DB table (DB mode).
