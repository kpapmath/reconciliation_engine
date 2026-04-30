# Design Document — Broker Trades Reconciliation Engine

## Contents

| # | Section | What it covers |
|---|---------|---------------|
| 1 | [Overview](#overview) | Purpose, processing model, operational modes, and output targets |
| 2 | [Architecture](#architecture) | ASCII flowchart of all components, data paths, and output files |
| 3 | [Matching Logic](#matching-logic) | Economic field equality rules, 24-hour timing window, and tie-breaking |
| 4 | [2-Hour SLA Enforcement](#2-hour-sla-enforcement) | SLA sweep mechanics, breach lifecycle, and terminal status semantics |
| 5 | [Runtime Modes and CLI](#runtime-modes-and-cli) | CLI flags, environment variables, offline vs live comparison table |
| 6 | [Data Quality Validation](#data-quality-validation) | Timestamp integrity rule, validation layers, and `DATA_QUALITY_ERROR` |
| 7 | [Cases Checked by the Engine](#cases-checked-by-the-engine) | Exhaustive tables: matching, mismatches, ambiguity, SLA, live polling |
| 8 | [Assumptions](#assumptions) | Design constraints and accepted simplifications |
| 9 | [How to Make This Production-Ready](#how-to-make-this-production-ready) | PostgreSQL state, streaming, scheduling, alerting, and audit trail |
| 10 | [Containerisation](#containerisation) | Docker build stages, security posture, usage, restart and DB restart behaviour |
| 11 | [Alarm System](#alarm-system) | Alarm codes, severity levels, output format, and notifier backends |
| 12 | [Logging System](#logging-system) | Log categories, file format, rotating handler, restart detection |
| 13 | [Module Reference](#module-reference) | One-line responsibility summary for every source file |

---

## Overview

This system reconciles **internal trades** (booked by traders) against **broker confirmations** (sent by brokers) in a streaming, time-ordered model that mirrors real intraday operations. Instead of relying on a shared identifier, it compares economic terms and timestamps to determine whether two records represent the same executed trade.

At runtime, events are ingested from either Excel snapshots or PostgreSQL, normalized into a common event format, and processed sequentially by `inserted_at`. The engine maintains pending trade/confirmation queues, attempts matches as new data arrives, applies SLA checks on unmatched records, and emits status outcomes such as `PROCESSED`, `SLA_BREACH`, `AMBIGUOUS`, `UNMATCHED`, and `DATA_QUALITY_ERROR`.

The design supports two operational styles with shared core logic:
- **Offline mode** for one-shot reconciliation and reporting on a static dataset.
- **Live mode** for continuous polling, real-time alarms, heartbeat monitoring, and graceful shutdown/restart behavior.

Outputs are produced for both human operations and downstream systems: a human-readable run report, machine-readable JSON results, structured event logs, alarm logs, heartbeat status artifacts, and optional database persistence. This makes the engine suitable for both day-to-day monitoring and post-run audit analysis.

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                              INPUT SOURCES                                  │
│                                                                             │
│  ┌─────────────────────┐  ┌──────────────────────────┐  ┌───────────────┐  │
│  │ internal_trades.xlsx│  │external_confirmations.xlsx│  │  PostgreSQL   │  │
│  │                     │  │                          │  │  (recon state)│  │
│  └──────────┬──────────┘  └────────────┬─────────────┘  └──────┬────────┘  │
└─────────────┼───────────────────────────┼────────────────────────┼──────────┘
              │                           │                        │
              └──────────────┬────────────┘                        │
                             │  offline / live-file                │ offline-db / live-db
                             ▼                                     ▼
┌────────────────────────────────────────────────────────────────────────────┐
│                        main.py  (Entry Point)                              │
│                                                                            │
│   --mode offline|live   --use-db   --trades   --confirmations              │
│   SIGINT/SIGTERM handlers                  Restart detector                │
│   (log ENGINE_INTERRUPT/TERMINATE)         (events.log exists? → RESTART)  │
└───────────┬──────────────────────────────────────────┬─────────────────────┘
            │                                          │
      OFFLINE mode                               LIVE mode
            │                                          │
    ┌───────▼──────────────────────┐      ┌────────────▼──────────────────────┐
    │          loader.py           │      │         live_engine.py             │
    │                              │      │                                   │
    │  Parse & merge Excel / DB    │      │  FileLivePoller  (Excel re-poll)  │
    │  Sort by inserted_at ASC     │      │  DB poller  poll_new_events()     │
    │  Confs first on ties         │      │  Deduplicates already-seen IDs    │
    │  Data-quality warnings       │      │  Calls ping() on heartbeat        │
    └───────────────┬──────────────┘      └──────────────┬─────────────────────┘
                    │  event stream                       │  new event batches
                    └──────────────────┬──────────────────┘
                                       ▼
                    ┌──────────────────────────────────────┐
                    │           reconciler.py               │
                    │                                      │
                    │  pending_trades  dict                 │
                    │  pending_confs   dict                 │
                    │                                      │
                    │  Match rules (ALL must hold):         │
                    │  · Economic fields exact match        │
                    │  · created_at within 24-hour window   │
                    │                                      │
                    │  Before each event → _sweep_sla()    │
                    │  Live mode also calls sweep()        │
                    │  final flush() only on shutdown      │
                    │                                      │
                    │  Statuses emitted:                    │
                    │  PROCESSED · SLA_BREACH · AMBIGUOUS  │
                    │  POST_PROCESSED_UPDATE                │
                    │  DATA_QUALITY_ERROR · UNMATCHED       │
                    └──────────────┬───────────────────────┘
                                   │  on_result callback
                    ┌──────────────┼────────────────────────┐
                    │              │                        │
                    ▼              ▼                        ▼
         ┌──────────────────┐  ┌──────────────────┐  ┌────────────────────┐
         │   reporter.py    │  │     db.py         │  │  event_logger.py   │
         │                  │  │  ResultPersister  │  │                    │
         │  Colour terminal │  │  Batch-inserts to │  │  Rotating log      │
         │  output/run.log  │  │  reconciliation   │  │  output/events.log │
         │  output/         │  │  _results (DB     │  │  5 MB × 3 backups  │
         │  results.json    │  │  mode only)       │  │  Append mode       │
         └────────┬─────────┘  └──────────────────┘  └────────────────────┘
                  │ fires alarms (live mode only)
                  ▼
    ┌─────────────────────────────────────────────────────┐
    │              alarm.py  AlarmManager                  │
    │                                                     │
    │  No-op in offline · Active after enable_live_mode() │
    │  Prints ANSI colour banner to stdout                │
    │  Appends JSON line to output/alarms.log             │
    │  Forwards to all registered notifiers               │
    └───────────────────┬─────────────────────────────────┘
                        │
          ┌─────────────┼──────────────────┐
          ▼             ▼                  ▼
   ┌────────────┐ ┌──────────────┐ ┌────────────┐
   │   Slack    │ │  PagerDuty   │ │   Email    │
   │  Notifier  │ │   Notifier   │ │  Notifier  │
   │ (webhook)  │ │(routing key) │ │  (SMTP)    │
   └────────────┘ └──────────────┘ └────────────┘

    ┌────────────────────────────────────────────────────┐
    │           heartbeat.py  HeartbeatMonitor            │
    │                                                    │
    │  Background daemon thread                          │
    │  ping() resets stale timer                         │
    │  Checks DB connectivity (DB mode)                  │
    │  Writes output/heartbeat_status.json               │
    │  Appends to output/heartbeat.log                   │
    │  Fires heartbeat alarms in live mode               │
    └────────────────────────────────────────────────────┘

┌───────────────────────────────────────────────────────────────────┐
│                        output/  (bind-mount)                      │
│                                                                   │
│  run.log          results.json        final_summary.json          │
│  events.log                                                       │
│  alarms.log       heartbeat.log       heartbeat_status.json       │
│  PostgreSQL: reconciliation_results  (DB mode only)               │
└───────────────────────────────────────────────────────────────────┘
```

The three pipeline modules are intentionally independent: `loader` has no knowledge of matching logic, `reconciler` has no knowledge of output format, and `reporter` has no knowledge of data sources.

---

## Matching Logic

### Step 1 — Economic field equality

Two records are candidate matches when **all** of the following fields agree:

| Field | Match rule |
|-------|-----------|
| `instrument` | Exact string match (case-sensitive) |
| `price` | Float, rounded to 4 decimal places |
| `volume` | Exact integer match |
| `fee` | Float, rounded to 4 decimal places |
| `currency` | Exact string match |
| `trader` | Exact string match |
| `broker` | Exact string match |

### Step 2 — 24-hour interval

The `created_at` date (not `inserted_at`) of both records must fall within a **24-hour interval**. This handles the natural delay between a trade occurring and it being entered into the system.

The engine does **not** require the internal trade `created_at` to be earlier than the external confirmation `created_at`. Confirmations can be created before, at the same time as, or after the internal trade as long as the pair is within the 24-hour window and the economic fields match.

### Step 3 — Tie-breaking

When multiple candidates remain (e.g. two trades with identical economic terms within the 24-hour matching window), the one whose `created_at` is **closest** to the incoming event's `created_at` is selected.

If two candidates have an equally small delta, the match is flagged as `AMBIGUOUS` and sent to Operations for manual review — no automatic match is made.

---

## 2-Hour SLA Enforcement

Before each incoming event is processed, the engine sweeps both pending queues using that event's `inserted_at`. Any record whose `inserted_at` ≤ `incoming_event.inserted_at − 2h` receives an SLA status before the later event is processed:

- Pending **trades** → emit `SLA_BREACH`
- Pending **confirmations** → emit `SLA_BREACH_CONFIRMATION`

Breached records remain in the pending queues so their status can be superseded by a late matching record. Separate internal sets track which IDs have already emitted an SLA breach, so the SLA message is emitted exactly once. When a trade/confirmation reaches `PROCESSED`, that status is terminal: later duplicate events with the same trade ID or confirmation ID are rejected as `POST_PROCESSED_UPDATE`, printed as errors, written to logs/results, and alarmed in live mode. They do not update the terminal reconciliation state. In live mode, `sweep()` is also used between polls so SLA monitoring advances even when no new event arrives. At end-of-stream or live shutdown, any remaining records that have not already emitted an SLA breach receive a final `UNMATCHED` / `UNCONFIRMED_CONFIRMATION` status via `flush()`.

---

## Runtime Modes and CLI

The engine is driven by `main.py` and supports both CLI flags and environment variables.

- `--mode offline|live` (default: `offline`, also `MODE=...`)
- `--use-db` (also `USE_DB=true|1|yes`)
- `--trades` / `--confirmations` (input file paths)

Runtime behavior:

- **offline + files**: one-shot batch run from Excel files
- **offline + DB**: one-shot batch run via PostgreSQL ingestion + stream
- **live + files**: continuous file polling via `FileLivePoller`
- **live + DB**: continuous DB polling via `poll_new_events(since=(inserted_at, sort_order, id))`

### Offline vs Live Mode

Offline mode processes the available data once and exits. It reads the current Excel files or database rows, emits results, writes reports under `output/`, and stops. It is best for batch runs, testing, and one-off reconciliation.

Live mode keeps running. It polls for new file/database events, keeps pending trades and confirmations in memory across poll cycles, runs SLA checks while waiting, and fires alarms in real time. It stops only on shutdown, Ctrl-C, or crash.

| Area | Offline | Live |
|---|---|---|
| Runtime | One pass, then exits | Continuous loop |
| Input | Current data snapshot | New events over time |
| Pending records | Finalized at end of run | Kept across polls until match, SLA, or shutdown |
| SLA | Checked during the one pass | Checked continuously via polling and sweeps |
| Alarms | Disabled | Enabled |
| Reports | Written at end | Updated/finalized when stopped |
| Use case | Batch reconciliation | Operational monitoring |

Additional tuning env vars used in live mode:

- `POLL_INTERVAL` (default `10`)
- `HEARTBEAT_INTERVAL` (default `30`)
- `HEARTBEAT_STALE` (default `120`)

---

## Data Quality Validation

The engine now enforces a core timestamp integrity rule:

- **`created_at` must not be later than `inserted_at`**

Validation is applied at multiple layers:

1. **Loader-level warning** (`src/loader.py`): `_row_to_event()` logs `[DATA_QUALITY]` if `created_at > inserted_at`.
2. **DB ingestion warning** (`src/db.py`): `load_trades_from_excel()` and `load_confirmations_from_excel()` log row counts and sample IDs when violations are found.
3. **Reconciler-level enforcement** (`src/reconciler.py`): `Reconciler.process()` emits `DATA_QUALITY_ERROR` and skips matching/SLA processing for that event.

### `DATA_QUALITY_ERROR` status

Invalid records emit a normal result dict with:

- `status = DATA_QUALITY_ERROR`
- `trade_id` or `confirmation_id` populated from the offending event
- `reason` explaining the timestamp violation

---

## Cases Checked by the Engine

This section summarizes the concrete cases the engine checks and the expected outcome for each one.

### Successful Matching

| Case | What is checked | Expected outcome |
|---|---|---|
| Trade arrives before confirmation | Confirmation later matches a pending trade on all economic fields and timing rules | `PROCESSED` |
| Confirmation arrives before trade | Trade later matches a pending confirmation on all economic fields and timing rules | `PROCESSED` |
| Multiple independent pairs | Separate instruments/terms do not interfere with each other | One `PROCESSED` result per valid pair |
| Float noise in price/fee | `price` and `fee` are compared after rounding to 4 decimal places | Tiny floating-point differences still match |
| Cross-midnight event times | `created_at` values may cross a date boundary if the gap is ≤ 24 hours | Valid match if all other rules hold |
| Exactly 24 hours apart | `created_at` gap of exactly 24 hours is still inside the allowed interval | Valid match if temporal order is valid |

### Mismatch and Missing-Record Cases

| Case | What is checked | Expected outcome |
|---|---|---|
| Instrument mismatch | Example: `NVIDIA` vs `NVDA` | No match; eventually `SLA_BREACH` / `SLA_BREACH_CONFIRMATION` or final `UNMATCHED` / `UNCONFIRMED_CONFIRMATION` status |
| Price mismatch | Prices differ after 4-decimal rounding | No match |
| Volume mismatch | Volumes differ | No match |
| Fee mismatch | Fees differ after 4-decimal rounding | No match |
| Currency mismatch | Example: `EUR` vs `USD` | No match |
| Trader mismatch or typo | Example: `Donald Duck` vs `Donlad Duck` | No match; no fuzzy spelling correction is applied |
| Broker mismatch | Broker names differ exactly | No match |
| Missing confirmation | Internal trade never receives a matching confirmation | `SLA_BREACH` after 2 hours, or `UNMATCHED` at final flush if still within SLA |
| Orphan confirmation | Broker confirmation never receives a matching internal trade | `SLA_BREACH_CONFIRMATION` after 2 hours, or `UNCONFIRMED_CONFIRMATION` at final flush if still within SLA |
| Late confirmation after trade SLA | Trade already emitted `SLA_BREACH`, then a valid confirmation arrives | Later `PROCESSED` result supersedes the earlier SLA in the status history |
| Late trade after confirmation SLA | Confirmation already emitted `SLA_BREACH_CONFIRMATION`, then a valid trade arrives | Later `PROCESSED` result supersedes the earlier SLA in the status history |
| Duplicate event after processed | Same trade ID or confirmation ID appears after `PROCESSED` | `POST_PROCESSED_UPDATE`; printed, logged, alarmed; `PROCESSED` remains terminal |

### Ambiguity and Duplicate Cases

| Case | What is checked | Expected outcome |
|---|---|---|
| Multiple candidates with different created-at distance | Candidate closest to the incoming event's `created_at` is selected | `PROCESSED` against closest candidate |
| Multiple candidates equally close | Tie-breaking cannot choose a unique record | `AMBIGUOUS`; pending state is preserved for Operations review |
| Trade with same economics already exists | New trade has identical economic fields to an earlier valid trade and `created_at` differs by less than 24 hours | `TRADE_DUPLICATE_ECONOMICS` warning log; normal matching rules still apply |
| Duplicate internal trades with one confirmation | Two trades have identical terms and both could match the same confirmation | Usually `AMBIGUOUS`, or one match plus later SLA depending on timing/tie-break |
| Duplicate confirmations with one trade | Two confirmations have identical terms and both could match the same trade | `AMBIGUOUS` when equally close; otherwise closest candidate is selected |

### Time and Data-Quality Cases

| Case | What is checked | Expected outcome |
|---|---|---|
| `created_at` gap greater than 24 hours | Candidate pair is too far apart in event time | No match |
| Trade created at same time or after confirmation | Economic terms match and timestamps are within 24 hours | Eligible for `PROCESSED`; no temporal-order error is emitted |
| Record created after it was inserted | `created_at > inserted_at` on a trade or confirmation | `DATA_QUALITY_ERROR`; event is skipped from matching and SLA queues |
| Invalid record with otherwise matching terms | Timestamp integrity failure takes precedence over matching | `DATA_QUALITY_ERROR`, not `PROCESSED` |

### SLA and Finalization Cases

| Case | What is checked | Expected outcome |
|---|---|---|
| Pending trade older than 2 hours | `trade.inserted_at <= as_of - SLA_HOURS` | `SLA_BREACH`; kept pending for possible late match |
| Pending confirmation older than 2 hours | `confirmation.inserted_at <= as_of - SLA_HOURS` | `SLA_BREACH_CONFIRMATION`; kept pending for possible late match |
| SLA breach already emitted | Record should not repeatedly alarm on every later sweep | Breach emitted exactly once |
| Later event beyond SLA boundary | Example: trade inserted `13:00`, next event inserted after `15:00` | SLA status for the `13:00` trade is emitted before the later event is processed |
| End of offline stream | Remaining pending records are finalized | `UNMATCHED` / `UNCONFIRMED_CONFIRMATION` |
| Live-mode poll boundary | Pending records should remain matchable across polls | `sweep()` checks SLA only; `flush()` is not called between polls |
| Live-mode shutdown | Remaining pending records must be reported before exit | `flush()` emits final `UNMATCHED` / `UNCONFIRMED_CONFIRMATION` statuses before alarms are disabled |

### Live Polling and Heartbeat Cases

| Case | What is checked | Expected outcome |
|---|---|---|
| Excel file unchanged | File poller avoids re-reading unchanged files | No new events emitted |
| Excel file changed with existing rows | Already-seen trade/confirmation IDs are skipped | Only new IDs are emitted |
| Confirmation/trade same `inserted_at` | Confirmation sorts before trade on ties | Deterministic event order |
| DB rows share the same `inserted_at` | Poll checkpoint includes `(inserted_at, sort_order, id)` | Same-timestamp rows are not skipped |
| Quiet live poll with no events | Idle polling still indicates the engine is alive | Heartbeat `ping()` is called; no false `APP_STALE` for quiet markets |
| Poll loop blocks or stops pinging | No heartbeat ping within `HEARTBEAT_STALE` | `APP_STALE` alarm in live mode |
| Heartbeat shutdown | Sleeping heartbeat thread is interrupted | `stop()` returns promptly |

---

## Assumptions

1. **24-hour tolerance:** Trades that belong together have `created_at` values within a rolling 24-hour interval. Cross-midnight matching is allowed if the gap is ≤ 24 hours.
2. **Exact field equality:** All economic fields must match exactly. There is no configured tolerance for price/volume rounding beyond normal floating-point normalization.
3. **Append-only inputs:** Both datasets are static snapshots delivered as Excel files. The stream is simulated by sorting on `inserted_at`.
4. **No shared identifier:** There is no `trade_id` / `confirmation_id` mapping — matching is purely based on field values.
5. **Confirmation first on tie:** When a trade and a confirmation share an identical `inserted_at`, the confirmation is processed first, giving it a chance to match trades already pending.
6. **Timestamp integrity rule enforced:** Events with `created_at > inserted_at` are treated as invalid (`DATA_QUALITY_ERROR`) and are excluded from matching logic.

---

## How to Make This Production-Ready

### 1. Persistent state with PostgreSQL

Replace in-memory dicts with a `reconciliation_state` table:

```sql
CREATE TABLE reconciliation_state (
    record_type   TEXT NOT NULL,   -- 'trade' | 'confirmation'
    record_id     BIGINT NOT NULL,
    inserted_at   TIMESTAMPTZ NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL,
    instrument    TEXT, price NUMERIC, volume INT, fee NUMERIC,
    currency      TEXT, trader TEXT, broker TEXT,
    status        TEXT DEFAULT 'PENDING',
    matched_with  BIGINT,
    resolved_at   TIMESTAMPTZ,
    PRIMARY KEY (record_type, record_id)
);
```

- **Idempotent ingestion:** use `INSERT ... ON CONFLICT DO NOTHING` to safely re-process the same file without double-counting.
- **Current restart behavior:** source-table ingestion is idempotent (`ON CONFLICT DO NOTHING`), but reconciliation state is in-memory only. A process restart starts a new run and replays the current source dataset rather than resuming pending state from the last checkpoint.

### 2. Streaming ingestion

Replace the Excel files with:
- A **Kafka topic** or **PostgreSQL LISTEN/NOTIFY** for real-time event delivery
- The engine becomes a long-running consumer process

### 3. Scheduling & SLA monitoring

- Run the engine as a **cron job** (e.g. every 5 minutes) or as a **continuous daemon**.
- A separate `sla_monitor` job sweeps for records that are approaching the 2-hour window and sends early alerts.

### 4. Alerting

- Integrate with **PagerDuty / Slack / email** for `SLA_BREACH` and `AMBIGUOUS` statuses.
- Provide an **Operations dashboard** (e.g. Metabase, Grafana) querying the `reconciliation_state` table.

### 5. Configurable tolerance

- Make `SLA_HOURS`, match field list, and float-rounding precision configurable via a `config.yaml`.

### 6. Audit trail

- Never delete from the state table — only update `status`.
- All transitions are stored with a `resolved_at` timestamp and `matched_with` ID.

---

## Containerisation

The engine ships as a Docker image built with a **two-stage Dockerfile**:

| Stage | Base | Purpose |
|-------|------|---------|
| `builder` | `python:3.11-slim` | Installs `gcc`, compiles wheels for `pandas` / `openpyxl` |
| `runtime` | `python:3.11-slim` | Copies only the installed packages — no compiler toolchain in the final image |

### Security

- Runs as a **non-root user** (`recon`) inside the container.
- Input Excel files are mounted **read-only** (`ro`).
- Output directory is a bind-mount so results persist on the host after the container exits.

### Usage

```bash
# Build
docker compose build

# Run
docker compose run --rm reconciler

# Override input files
docker compose run --rm reconciler \
  --trades /data/trades.xlsx \
  --confirmations /data/confirmations.xlsx
```

### Restart behaviour

The `output/` directory is mounted from the host, so `events.log` survives container restarts. On the next run the engine detects the existing log and emits `[ENGINE_RESTART]`.

This restart signal is operational and audit-oriented. It does **not** mean the engine resumes in-memory reconciliation state from the previous process.

### Application restart vs database restart

| Scenario | What is preserved | What is reinitialized | Runtime outcome |
|---|---|---|---|
| Application restart in file mode | `events.log` history; input Excel files on disk | Reconciler pending queues, processed-ID sets, SLA-emitted sets, file poller seen-ID sets | New run starts from current files and rereads all current rows; `run.log`, `results.json`, and `final_summary.json` are overwritten |
| Application restart in DB mode | `events.log` history; source rows already stored in `internal_trades` / `external_confirmations`; previous `reconciliation_results` rows grouped by old `run_id` | Reconciler pending queues, processed-ID sets, SLA-emitted sets, live DB checkpoint, in-memory result buffer | New run gets a new `run_id`, replays the current DB source data, and writes a fresh set of results for that run |
| Database connection lost while app stays up | In-memory reconciler state, live DB checkpoint, buffered result rows, `events.log` history | Only the physical DB connection object is replaced | Live engine logs the failure, reconnects automatically, retries one failed DB poll/flush once, then continues without restarting the process |
| Database restarted during live DB mode | Same as above if reconnect succeeds | DB connection handle is reopened; heartbeat and result persister are rebound to the new connection | Processing pauses during the outage, alarms fire, then polling/flush resume after reconnect |

Key constraints:

- Application restart does **not** restore pending reconciliation state from PostgreSQL.
- DB source ingestion is still safe across reruns because source tables use `ON CONFLICT DO NOTHING`.
- `reconciliation_results` is append-only by run: each fresh application start uses a new `run_id`.
- Safe flush retry keeps buffered DB result rows in memory if the first write fails, then retries after reconnect.

---

## Alarm System

> **Alarms are active only in `live` mode.**  
> In `offline` (batch) mode the `AlarmManager` is fully initialised but operates as a no-op — no alarms are printed, logged, or dispatched to notifiers. This prevents false positives during batch processing of historical data.

All situations that require Operations attention or indicate system health issues trigger an alarm in **real-time** the moment they occur — not at the end of the run.

Alarms are handled by `src/alarm.py` via the `AlarmManager` singleton.

### Live-mode activation

`AlarmManager` exposes two methods to control alarm firing:

| Method | Called by | Effect |
|---|---|---|
| `enable_live_mode()` | `LiveEngine.run()` at startup | Alarms fire normally |
| `disable_live_mode()` | `LiveEngine._shutdown()` at stop | Alarms become no-ops again |

The flag defaults to `False` so no alarm can fire before the live engine is explicitly started.

### What triggers an alarm

| Alarm code | Severity | Trigger |
|---|---|---|
| `SLA_BREACH` | 🟠 HIGH | Internal trade unmatched after 2 hours |
| `SLA_BREACH_CONF` | 🟡 MEDIUM | Confirmation unmatched after 2 hours |
| `AMBIGUOUS_MATCH` | 🟡 MEDIUM | Multiple match candidates — cannot auto-resolve |
| `POST_PROCESSED_UPDATE` | 🟠 HIGH | Update arrived after trade or confirmation already reached terminal `PROCESSED` |
| `UNMATCHED_TRADE` | 🟠 HIGH | Trade still unmatched at end of stream |
| `ORPHAN_CONFIRMATION` | 🟡 MEDIUM | Confirmation still unmatched at end of stream |
| `ENGINE_RESTART` | 🔵 LOW | Engine started with a pre-existing log (previous run detected) |
| `ENGINE_INTERRUPT` | 🔵 LOW | SIGINT (Ctrl-C) received |
| `ENGINE_TERMINATE` | 🔵 LOW | SIGTERM (OS / container stop) received |
| `ENGINE_CRASH` | 🔴 CRITICAL | Unhandled exception — engine aborted |

### Output

Every alarm is immediately:
1. **Printed to stdout** with a bold colour-coded banner (`🔴/🟠/🟡/🔵`)
2. **Appended** to `output/alarms.log` as a JSON line (append-only, survives restarts)
3. **Dispatched** to every registered notifier

### Notifier backends (pluggable stubs)

Three notifier stubs ship out of the box — replace the comment blocks with real HTTP calls to go live:

| Notifier | Activation env var | Production implementation |
|---|---|---|
| `SlackNotifier` | `SLACK_WEBHOOK_URL` | POST JSON to Incoming Webhook |
| `PagerDutyNotifier` | `PAGERDUTY_ROUTING_KEY` | POST to Events API v2 |
| `EmailNotifier` | `ALERT_EMAIL_TO` | `smtplib.SMTP` |

When the env var is not set the notifier skips silently — no errors.

### Alarm log format (`output/alarms.log`)

Each line is a JSON object:

```json
{
  "alarm_id":  "ALARM-0003",
  "fired_at":  "2026-04-22T21:11:38.529409",
  "level":     "HIGH",
  "category":  "RECONCILIATION",
  "code":      "SLA_BREACH",
  "message":   "Trade 3961 (TESLA) has exceeded the 2-hour SLA ...",
  "payload":   { "trade_id": 3961, "instrument": "TESLA", ... }
}
```

---

## Logging System

All notable runtime events are written to `output/events.log` via `src/event_logger.py`.  
The file uses a **rotating handler** (max 5 MB, 3 backups) and is opened in **append mode** — it survives restarts and accumulates history across multiple runs.

### Log categories

| Category | Level | Trigger |
|----------|-------|---------|
| `TRADE_INGESTED` | INFO | A record is read from `internal_trades` and enters the stream |
| `CONF_INGESTED` | INFO | A record is read from `external_confirmations` and enters the stream |
| `ENGINE_START` | INFO | The engine begins a new run |
| `ENGINE_STOP` | INFO | The engine finishes cleanly (all events processed) |
| `ENGINE_RESTART` | WARNING | `output/events.log` already exists on startup → previous run detected |
| `ENGINE_INTERRUPT` | WARNING | `SIGINT` received (e.g. Ctrl-C) |
| `ENGINE_TERMINATE` | WARNING | `SIGTERM` received (OS / container stop) |
| `ENGINE_CRASH` | CRITICAL | An unhandled exception occurred; full traceback is recorded |
| `TRADE_DUPLICATE_ECONOMICS` | WARNING | A valid trade has the same economic fields as an earlier valid trade within 24 hours |
| `DATA_QUALITY` | WARNING | A loaded event has `created_at > inserted_at` |
| `DB_LOAD_TRADES` / `DB_LOAD_CONFS` | WARNING | DB ingestion detected rows with `created_at > inserted_at` |
| `RECON_POST_PROCESSED_UPDATE` | ERROR | Duplicate or late update attempted to modify a terminal processed entity |

### Log format

Each entry has two lines in the file:

```
2026-04-22 20:50:39  INFO      [TRADE_INGESTED]    id=9779  instrument=MICROSOFT  price=686.35 ...
2026-04-22 20:50:39  DEBUG       JSON={"category": "TRADE_INGESTED", "trade_id": 9779, ...}
```

- The `INFO` line is human-readable and also printed to stdout.
- The `DEBUG` JSON line is machine-readable and written to the file only (not shown on the console), making it easy to parse the log programmatically.

### Restart detection

On every startup, `main.py` checks whether `output/events.log` already exists and is non-empty.  
If so, it emits `ENGINE_RESTART` **before** doing anything else, giving Operations a clear signal that this is a re-run, not a first-time execution.  
This log entry is informational: it confirms a prior run existed, but it does not imply that pending reconciliation state was recovered. In DB mode, source-row insertion remains idempotent and result rows are separated by `run_id`; in file mode, the engine simply reprocesses the current files.

---

## Module Reference

| Module | Responsibility |
|--------|---------------|
| `src/loader.py` | Load Excel files, parse datetimes, emit a merged time-ordered event stream; logs ingestion and loader-level data-quality warnings |
| `src/reconciler.py` | Maintain pending queues, match on economic terms + 24-hour interval, enforce 2h SLA, reject invalid timestamp events as `DATA_QUALITY_ERROR`, emit result dicts |
| `src/reporter.py` | Format results as coloured terminal output, write `run.log`, `results.json`, and `final_summary.json`; fires reconciliation alarms in live mode |
| `src/event_logger.py` | Centralised structured logger: ingestion events, duplicate trade economics, reconciliation outcomes, lifecycle events, data-quality warnings, signal handling; fires system alarms in live mode |
| `src/alarm.py` | `AlarmManager` singleton — no-op in offline mode, fully active in live mode; pluggable notifier backends (Slack, PagerDuty, Email) |
| `src/live_engine.py` | Continuous polling loop (file or DB); enables/disables alarm firing; heartbeat integration |
| `src/heartbeat.py` | Background liveness monitor; fires heartbeat alarms in live mode |
| `src/db.py` | PostgreSQL schema/ingestion/stream/persistence with DB-level data-quality warnings |
| `main.py` | Wire all modules together; CLI arg parsing; signal handlers; restart detection |
