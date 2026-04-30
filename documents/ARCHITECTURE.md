# Architecture Overview — Broker Trades Reconciliation Engine

## Purpose

The Reconciliation Engine ingests **internal trades** (firm booking system) and **broker confirmations** (counterparty messages), matches them in real-time or batch, emits structured results, raises alarms, and persists everything to PostgreSQL or flat files.

The design is intentionally built around operational clarity. A reconciliation result should not only say whether a trade matched; it should also explain why the result was produced, when it was produced, and which source records were involved. This matters because operations users need an audit trail they can investigate later, not just a pass/fail answer.

The engine treats matching as a stateful event-processing problem. Records arrive over time, and a valid trade/confirmation pair may appear in either order. For that reason, the reconciler keeps unmatched records pending, performs matching when the opposite-side event arrives, and only emits final unmatched outcomes during a flush or shutdown.

---

## High-Level Component Map

```
┌─────────────────────────────────────────────────────────────────────┐
│                          main.py  (Entry Point)                     │
│   CLI args / env vars → mode=offline|live,  use_db=true|false       │
└────────────────┬─────────────────────────────────────────────────────┘
                 │ orchestrates
     ┌───────────┴───────────────────────────────┐
     │                                           │
  OFFLINE mode                              LIVE mode
     │                                           │
  ┌──▼───────┐                          ┌────────▼────────┐
  │  Loader  │ (file or DB)             │   LiveEngine    │
  └──────────┘                          └────────┬────────┘
     │ event_stream()                            │ poll loop
     │                                           │
     ▼                                           ▼
┌────────────┐  on_result   ┌──────────┐  on_result  ┌──────────┐
│ Reconciler │─────────────►│ Reporter │             │ Reporter │
└────────────┘              └──────────┘             └──────────┘
                                  │ alarms                │
                            ┌─────▼──────┐         ┌─────▼──────┐
                            │AlarmManager│         │AlarmManager│
                            └────────────┘         └────────────┘

  ─ HeartbeatMonitor runs in a background thread in ALL modes ─
  ─ EventLogger writes to output/events.log in ALL modes      ─
  ─ DB layer (db.py) is used only when --use-db is set        ─
```

This map shows the main separation of concerns. `main.py` decides how the application runs, loaders decide where events come from, `Reconciler` decides what each event means, and reporters or persisters decide where results go. Keeping these responsibilities separate makes the matching logic easier to test and makes it possible to add new outputs without changing the reconciliation algorithm.

Offline and live modes share the same reconciliation core. This is important because historical replay and production monitoring should not disagree about business rules. The difference is only in orchestration: offline mode drains a finite stream and exits, while live mode continuously polls and keeps pending state alive between polls.

---

## Component Descriptions

### `main.py` — Entry Point & Orchestrator

- Parses CLI args (`--mode`, `--use-db`, `--trades`, `--confirmations`) and environment variables.
- Registers **SIGINT / SIGTERM** signal handlers for graceful shutdown.
- Selects one of four execution paths:
  - `_run_offline_file` — batch, Excel files
  - `_run_offline_db` — batch, PostgreSQL
  - `_run_live_file` — continuous polling, Excel files
  - `_run_live_db` — continuous polling, PostgreSQL (production)
- Starts and stops `HeartbeatMonitor` and calls `Reporter.finalize()`.

`main.py` is intentionally thin. It owns lifecycle and wiring, but it does not contain matching logic, database SQL, alarm formatting, or report formatting. This keeps startup/shutdown behavior visible in one place and reduces the chance that business rules become hidden inside command-line orchestration.

Graceful shutdown is part of the architecture, not just a convenience. In live mode, the process may have pending trades or confirmations in memory. A signal handler gives the engine a chance to stop the poll loop, flush pending records, finalize reports, and disable live alarms in a controlled order.

---

### `src/loader.py` — Event Stream (File Mode)

- Reads `internal_trades.xlsx` and `external_confirmations.xlsx` via **pandas**.
- Merges both datasets and sorts by `inserted_at ASC` (confirmations before trades on ties).
- Yields normalised **event dicts** with keys:
  `kind`, `id`, `inserted_at`, `created_at`, `instrument`, `price`, `volume`, `fee`, `currency`, `trader`, `broker`, `raw`.

The loader converts file rows into the same event shape used by the database path. This normalization boundary is important: once data reaches the reconciler, the reconciler should not care whether the source was Excel, PostgreSQL, or a future streaming transport.

Sorting by `inserted_at` models the order in which operations would have seen the records. The engine matches using `created_at`, but it processes using `inserted_at`. That distinction is deliberate: `created_at` describes trade economics and matching eligibility, while `inserted_at` controls event arrival, SLA timing, and operational visibility.

---

### `src/db.py` — Database Layer (DB Mode)

| Function / Class | Role |
|---|---|
| `get_connection()` | Opens a `psycopg2` connection from env vars |
| `ensure_schema()` | Creates tables / indexes (idempotent DDL) |
| `load_trades_from_excel()` | Inserts trades with `ON CONFLICT DO NOTHING` |
| `load_confirmations_from_excel()` | Inserts confirmations with `ON CONFLICT DO NOTHING` |
| `event_stream_from_db()` | Yields all events ordered by `inserted_at` |
| `poll_new_events()` | Incremental poll — returns events after a composite checkpoint `(inserted_at, sort_order, id)` |
| `ResultPersister` | Buffers and batch-inserts reconciliation results |
| `count_rows()` | Diagnostic row counts for all three tables |

**Tables:**

```
internal_trades              external_confirmations
─────────────────            ──────────────────────────
trade_id (PK)                confirmation_id (PK)
inserted_at                  inserted_at
created_at                   created_at
instrument                   instrument
price                        price
volume                       volume
fee                          fee
currency                     currency
trader                       trader
broker                       broker

reconciliation_results
──────────────────────
id (PK SERIAL)
run_id (UUID)
run_at
status
trade_id (FK → internal_trades)
confirmation_id (FK → external_confirmations)
triggered_at
reason
instrument, currency, price, volume, fee, trader, broker
```

The database layer supports two separate concerns: durable ingestion of source records and durable storage of reconciliation outcomes. Source loading is idempotent through primary keys and `ON CONFLICT DO NOTHING`, which allows operational reruns without duplicating trades or confirmations.

The live database poller uses a composite checkpoint rather than only a timestamp. This protects against rows that share the same `inserted_at` value. Without the additional ordering fields, a poll could skip records inserted at the same time as the previous checkpoint.

---

### `src/reconciler.py` — Core Matching Engine

Processes events one by one in `inserted_at` order.

**Matching rules (ALL must hold):**
- `instrument`, `price`, `volume`, `fee`, `currency`, `trader`, `broker` — exact match (floats to 4 dp)
- `created_at` values within a 24-hour window

The engine does not require `trade.created_at` to be before `confirmation.created_at`; either direction can match if the records are within the 24-hour window.

**Statuses emitted:**

| Status | Trigger |
|---|---|
| `PROCESSED` | Trade ↔ confirmation matched successfully |
| `SLA_BREACH` | Record pending > 2 hours without a match; record remains matchable |
| `AMBIGUOUS` | Multiple equally-close candidates found |
| `UNMATCHED` | Trade reaches final `flush()` without any confirmation |
| `UNCONFIRMED_CONFIRMATION` | Confirmation reaches final `flush()` without any trade |
| `DATA_QUALITY_ERROR` | `created_at > inserted_at` (impossible timestamp) |
| `POST_PROCESSED_UPDATE` | Update arrived after the trade or confirmation already reached terminal `PROCESSED` |

**Internal state:** two pending queues (`_pending_trades`, `_pending_confs`) — `dict[id → event]`.

The reconciler is the business-rule boundary of the system. It receives normalized events, maintains pending state, emits structured results, and avoids direct knowledge of files, databases, alarms, or terminal output. That makes it possible to unit-test matching behavior without standing up infrastructure.

`SLA_BREACH` is intentionally non-terminal. A trade can breach the two-hour operational SLA and still later receive a valid broker confirmation. In that case, the breach records that the operation was late, while the later `PROCESSED` result records that reconciliation eventually succeeded. This distinction preserves both operational timeliness and final correctness.

`PROCESSED` is terminal for a trade or confirmation ID. If a later event arrives for an already processed ID, the engine emits `POST_PROCESSED_UPDATE` rather than silently changing the prior match. This prevents historical reconciliation results from being rewritten without an explicit audit event.

Ambiguity is handled conservatively. If multiple candidates are equally valid, the engine does not guess. It emits `AMBIGUOUS` so a human can review the case, which is safer than creating a false match in a financial workflow.

---

### `src/reporter.py` — Result Writer & Alarm Dispatcher

- Collects results from `Reconciler.on_result`.
- Calls `AlarmManager` for alarms on `SLA_BREACH`, `UNMATCHED`, `AMBIGUOUS`, `UNCONFIRMED_CONFIRMATION`, `POST_PROCESSED_UPDATE`.
- `finalize()` writes `output/results.json`, `output/run.log`, and `output/final_summary.json`.

The reporter is the human-facing interpretation layer. It takes low-level result dictionaries from the reconciler and turns them into files that can be inspected after a run. Keeping this separate from the reconciler avoids mixing business decisions with presentation and summary concerns.

The reporter also centralizes alarm dispatch decisions. The reconciler emits statuses, but the reporter decides which statuses are operationally alert-worthy. This keeps alert policy adjustable without changing the core matching algorithm.

---

### `src/alarm.py` — Alarm System

- **AlarmManager** fires alarms in **live mode only** (`enable_live_mode()` must be called).
- Every alarm is:
  1. Printed to **stdout** with ANSI colour banners.
  2. Appended to **`output/alarms.log`** (JSON lines).
  3. Forwarded to all registered **Notifiers**.

**Notifiers (stub → production):**

| Notifier | Activation |
|---|---|
| `SlackNotifier` | Set `SLACK_WEBHOOK_URL` |
| `PagerDutyNotifier` | Set `PAGERDUTY_ROUTING_KEY` |
| `EmailNotifier` | Set `ALERT_EMAIL_TO` |

**Alarm severity levels:** `CRITICAL` › `HIGH` › `MEDIUM` › `LOW`

Alarms are gated to live mode so batch replays do not page or notify people for historical exceptions. This is an important operational guardrail: the same engine can replay old data for analysis without producing live incident noise.

The notifier classes are intentionally small integration points. The core system can run with only stdout and log files, while production deployments can activate Slack, PagerDuty, or email through environment variables.

---

### `src/event_logger.py` — Structured Event Logger

- Wraps Python `logging` with a rotating file handler (`output/events.log`, 5 MB × 3 backups).
- Emits structured log lines for ingestion, duplicate trade economics, reconciliation results, lifecycle events, data-quality warnings, and signal/crash handling.
- Singleton via `get_logger()`.

The event logger is for operational diagnosis rather than final business output. `results.json` answers what the engine decided; `events.log` helps explain how the process behaved while it was running. This distinction is useful when debugging ingestion, restart behavior, data-quality warnings, or unexpected lifecycle events.

Log rotation is part of reliability. Live systems can run for a long time, and unbounded log files can become an operational issue by filling disk space.

---

### `src/heartbeat.py` — Heartbeat Monitor

- Runs in a **background daemon thread**.
- `ping()` updates the last-seen timestamp.
- Periodically checks: if no ping received within `HEARTBEAT_STALE` seconds (default 120 s) → logs a warning.
- Writes `output/heartbeat_status.json` and appends to `output/heartbeat.log`.
- Uses an interruptible wait so `stop()` does not have to wait out the full heartbeat interval.

The heartbeat measures process liveness, not trade activity. In live mode, an idle poll still pings the heartbeat because the engine is healthy even if no new trades arrived. This avoids confusing quiet input periods with process failure.

The status file gives external automation a simple way to inspect the latest heartbeat state without parsing the main event log. That makes it easier to integrate with lightweight monitoring or container health checks.

---

### `src/live_engine.py` — Live Polling Engine

- Runs an infinite **poll loop** (interval configurable via `POLL_INTERVAL`, default 10 s).
- **File mode:** uses `FileLivePoller` — re-reads Excel files, deduplicates by `id` against already-seen set.
- **DB mode:** calls `db.poll_new_events(conn, since=(inserted_at, sort_order, id))`.
- On each new batch of events:
  1. Forwards each event to `Reconciler.process()`.
  2. Calls `HeartbeatMonitor.ping()` for processed events, and also on idle polls.
  3. Runs `Reconciler.sweep(...)` so SLA monitoring continues without finalising or removing pending state between polls.
  4. Persists results via `ResultPersister` (DB mode).
- If a DB poll or DB result flush fails, reconnects once, swaps the connection into the heartbeat and result persister, and retries once.
- On shutdown, calls `Reconciler.flush(...)` before disabling live-mode alarms.
- Stops cleanly on `engine.stop()` (called by signal handlers).

The live engine is the boundary between continuous infrastructure behavior and deterministic reconciliation behavior. It owns polling, idle waits, reconnect attempts, heartbeat pings, and shutdown mechanics. The reconciler remains focused on event processing and does not need to know whether events arrived from a polling loop or a finite batch.

The file live poller exists mostly as a development and demonstration mode. The database live path is closer to production because it can persist source records, maintain indexes, and advance with a durable ordering model. Both paths still feed the same core event shape into the reconciler.

---

## Data Flow

```
Excel files / PostgreSQL
        │
        ▼
   Loader / db.py
   (event_stream / poll_new_events)
        │  event dicts (sorted by inserted_at)
        ▼
   Reconciler
   ├── pending_trades  dict
   ├── pending_confs   dict
   └── _sweep_sla()
        │  result dicts (status, trade_id, confirmation_id, …)
        ▼
   on_result callback
   ├── Reporter.handle_result()
   │   ├── collects stats
   │   └── fires AlarmManager alarms
   └── ResultPersister.save()  (DB mode only)
        │
        ▼
   output/results.json
   output/run.log
   output/final_summary.json
   output/alarms.log
   output/events.log
   output/heartbeat.log
   output/heartbeat_status.json
   PostgreSQL: reconciliation_results  (DB mode)
```

The data flow is one-way by design. Inputs are normalized into events, events are processed into results, and results are written to outputs. The reconciler does not read back from the reporter or alarm system, which keeps feedback loops out of the matching logic.

The callback boundary after reconciliation is the main extension point. Additional consumers, such as metrics emitters or downstream queues, can be added by subscribing to the same result stream without changing how matches are computed.

---

## Mermaid Diagram

```mermaid
graph TD
    CLI["main.py - CLI and env vars"]

    subgraph Inputs
        XLT["internal_trades.xlsx"]
        XLC["external_confirmations.xlsx"]
        PG[("PostgreSQL")]
    end

    subgraph Core
        LOADER["loader.py - event_stream"]
        DB["db.py - event stream and polling"]
        RECON["reconciler.py - Reconciler"]
        LIVE["live_engine.py - LiveEngine"]
    end

    subgraph Output
        REPORTER["reporter.py - Reporter"]
        ALARM["alarm.py - AlarmManager"]
        PERSISTER["db.py - ResultPersister"]
        HB["heartbeat.py - HeartbeatMonitor"]
        LOGGER["event_logger.py - EventLogger"]
    end

    subgraph Notifiers
        SLACK["SlackNotifier"]
        PD["PagerDutyNotifier"]
        EMAIL["EmailNotifier"]
    end

    subgraph Files
        RJSON["results.json"]
        RUNLOG["run.log"]
        FSUM["final_summary.json"]
        ALOG["alarms.log"]
        ELOG["events.log"]
        HLOG["heartbeat files"]
        PGTBL["reconciliation_results table"]
    end

    CLI -- "offline file" --> LOADER
    CLI -- "offline db" --> DB
    CLI -- "live file" --> LIVE
    CLI -- "live db" --> LIVE

    XLT -- "pandas read_excel" --> LOADER
    XLC -- "pandas read_excel" --> LOADER
    XLT -- "load trades" --> DB
    XLC -- "load confirmations" --> DB
    PG -- "event stream" --> DB
    PG -- "poll new events" --> LIVE

    LOADER -- "event dicts" --> RECON
    DB -- "event dicts" --> RECON
    LIVE -- "poll batch" --> RECON

    RECON -- "on_result callback" --> REPORTER
    RECON -- "on_result callback" --> PERSISTER

    REPORTER -- "alarms" --> ALARM
    ALARM --> SLACK
    ALARM --> PD
    ALARM --> EMAIL
    ALARM -- "append" --> ALOG

    REPORTER -- "finalize" --> RJSON
    REPORTER -- "finalize" --> RUNLOG
    REPORTER -- "finalize" --> FSUM
    PERSISTER -- "flush" --> PGTBL

    CLI -- "ping" --> HB
    LIVE -- "ping" --> HB
    HB -- "write" --> HLOG

    CLI --> LOGGER
    LOGGER -- "append" --> ELOG
```

---



## Execution Modes Summary

| Mode | Data Source | Persistence | Loop |
|---|---|---|---|
| offline + file | Excel → `loader.py` | `results.json`, `run.log`, `final_summary.json` | Single pass |
| offline + db | PostgreSQL → `db.py` | PostgreSQL + JSON | Single pass |
| live + file | Excel (re-polled) → `live_engine.py` | `results.json`, `run.log`, `final_summary.json` | Infinite poll |
| live + db | PostgreSQL → `live_engine.py` | PostgreSQL + JSON | Infinite poll |

Use offline file mode when validating behavior locally or producing a one-off report from spreadsheets. Use offline database mode when the source records should be persisted first and the output should also be stored in PostgreSQL. Use live file mode for simple demos or local simulations. Use live database mode for the closest production workflow, because it combines incremental polling, durable source data, durable results, alarms, heartbeat monitoring, and graceful shutdown.

---

## Key Design Decisions

1. **Idempotent ingestion** — `ON CONFLICT DO NOTHING` in `db.py` makes data loading safe to repeat.
2. **Single-threaded reconciliation** — the `Reconciler` processes events sequentially in `inserted_at` order, which avoids race conditions and makes results deterministic.
3. **Callback-based result routing** — `on_result` decouples the `Reconciler` from the `Reporter` and `ResultPersister`, making testing and extension simple.
4. **Alarm gating** — alarms are suppressed in offline/batch mode (`disable_live_mode`) to avoid noise during historical replays.
5. **Graceful shutdown** — SIGINT / SIGTERM handlers call `engine.stop()` so in-flight batches finish before the process exits.
6. **Rotating log files** — `event_logger.py` uses `RotatingFileHandler` (5 MB × 3 files) so logs never fill the disk.

These decisions favor correctness, auditability, and operability over raw throughput. That is appropriate for this domain because a wrong reconciliation result is more damaging than a slightly slower run. If throughput later becomes a bottleneck, the safest scaling path is to partition the stream by a business key that guarantees independent matching, rather than making the core pending-state logic concurrently mutable.

The architecture also keeps production concerns optional. A developer can run the engine locally with only Python and Excel files, while a more operational deployment can enable PostgreSQL, live polling, alarms, and heartbeat monitoring. This reduces setup friction without creating a separate code path for production business rules.
