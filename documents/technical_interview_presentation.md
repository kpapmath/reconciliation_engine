# Technical Interview Presentation Q&A

Candidate: Konstantinos Papastamatiou

Project: Broker Trades Reconciliation Engine

## Can you briefly introduce the project?

The project is a broker trades reconciliation engine for an operations team at a trading firm. Its purpose is to compare internally booked trades with external broker confirmations and decide which trades are fully confirmed, which ones need attention, and which records are problematic from a data quality or operational risk perspective. The system supports both batch reconciliation from files and live monitoring from files or PostgreSQL, so the same core logic can be used for offline reporting and real-time operational control.

## What problem were you trying to solve?

The main problem was that internal trades and broker confirmations do not share a common identifier. A trader may book a trade in the internal system, and a broker may send a confirmation later, earlier, or with a delay. Because the process can involve manual entry and asynchronous communication, the operations team needs a reliable way to identify confirmed trades, missing confirmations, ambiguous matches, late confirmations, and data quality issues. The goal was to automate this reconciliation process while still making the output understandable and auditable for operations users.

## Who were the users or stakeholders?

The primary users are operations analysts who need to monitor OTC broker trade confirmations and investigate exceptions. The broader stakeholders are trading, risk, technology, and anyone responsible for ensuring that booked trades match broker-side records. Operations cares about accuracy, clear exception handling, fast visibility into unresolved issues, and enough context to investigate problems without manually comparing raw datasets.

## What were the main requirements?

The system needed to ingest internal trades and broker confirmations, normalize them into a common event format, process them in time order, and match records based on economic terms rather than shared IDs. It also needed to detect unmatched records, ambiguous matches, SLA breaches, impossible timestamps, and post-processed updates. Beyond the matching behavior, the system needed to support both offline and live modes, produce structured outputs, optionally persist results to PostgreSQL, and expose enough logs and heartbeat information to operate it reliably.

## What constraints did you have?

The main constraint was that the two datasets are append-only and use different identifiers, so the matching logic could not rely on a direct foreign key. Another constraint was that trade creation time and insertion time are different concepts, and records may arrive in either order. The design also had to work with Excel files for simple local execution and PostgreSQL for a more production-like setup. Because this is an operations tool, the solution needed to be deterministic, easy to explain, and careful about when it automatically matches versus when it sends something for manual review.

## Can you describe the high-level architecture?

At a high level, `main.py` is the entry point and orchestrator. It reads CLI flags or environment variables, decides whether the engine should run in offline or live mode, and decides whether the data source is files or PostgreSQL. File-based ingestion is handled by `loader.py`, while database ingestion and persistence are handled by `db.py`. Both paths produce normalized event dictionaries that are processed by `reconciler.py`, which contains the core matching engine. Results are passed through callbacks to `reporter.py` and, in database mode, to a result persister. Live mode is managed by `live_engine.py`, while `alarm.py`, `event_logger.py`, and `heartbeat.py` provide operational visibility.

## What was the most important technical decision?

The most important technical decision was to keep reconciliation single-threaded and event ordered by `inserted_at`. This makes the matching results deterministic and easier to reason about, which matters a lot in a financial operations workflow. I considered a more parallel approach, but parallel matching would have introduced race conditions around pending trades, confirmations, SLA breaches, and post-processed updates. The chosen approach prioritizes correctness, auditability, and explainability. The tradeoff is that throughput is limited by sequential processing, but for this type of reconciliation workload that is a reasonable tradeoff, and the design could still be scaled later by partitioning by independent domains such as broker, instrument, or trading desk.

## How did you design the data model?

The data model separates internal trades, external confirmations, and reconciliation results. Internal trades have a `trade_id`, while broker confirmations have a `confirmation_id`, and those IDs are intentionally treated as separate namespaces. Both input tables store the economic fields needed for matching, including instrument, price, volume, fee, currency, trader, and broker, along with `created_at` and `inserted_at`. The reconciliation results table stores the run ID, status, related trade and confirmation IDs when available, trigger time, reason, and the economic fields that explain the decision. This structure preserves the raw source records while also creating an auditable history of reconciliation outcomes.

## How did you handle validation and error cases?

Validation happens at multiple layers. The loader and database import path log data quality warnings when suspicious records are found, and the reconciler performs the decisive validation before a record enters pending state. The most important rule is that `created_at` must not be later than `inserted_at`, because a record cannot be inserted before it exists. When that happens, the engine emits a `DATA_QUALITY_ERROR` result and prevents the bad record from being matched. Expected reconciliation errors such as unmatched records, ambiguous matches, SLA breaches, and post-processed updates are represented as structured statuses rather than generic exceptions.

## How did you make the system reliable?

Reliability comes from deterministic processing, explicit state, controlled shutdown, and operational visibility. The reconciler keeps pending trades and confirmations in separate dictionaries and emits clear terminal or non-terminal statuses. SLA breaches are emitted once but the record remains matchable, which allows a late confirmation to still become `PROCESSED`. In live mode, the engine polls continuously, advances using a composite checkpoint in database mode, and uses graceful shutdown so pending records can be flushed correctly. The heartbeat monitor runs in a background thread, writes heartbeat status files, and helps detect a stalled process. Structured event logs, alarm logs, and final reports make failures visible after the run.

## How did you approach testing?

The testing strategy focuses on the core risks of the reconciliation engine. The reconciler tests cover happy-path matches, confirmation-before-trade ordering, multiple independent pairs, floating point rounding behavior, closest timestamp selection, duplicate processed IDs, SLA handling, ambiguity, unmatched records, and data quality rejection. Other tests cover the loader, reporter, alarm system, event logger, heartbeat monitor, live engine, and database behavior. The most valuable tests are the reconciler tests, because that module contains the business rules that determine whether a trade is confirmed, unresolved, ambiguous, or invalid.

## How did you measure success?

Success is measured by whether the engine produces correct, explainable reconciliation outcomes across normal and edge-case scenarios. A successful run identifies confirmed trades as `PROCESSED`, separates operational exceptions into statuses such as `SLA_BREACH`, `AMBIGUOUS`, `UNMATCHED`, and `UNCONFIRMED_CONFIRMATION`, and rejects impossible records as `DATA_QUALITY_ERROR`. Operationally, success also means the engine can run in batch mode for reports, live mode for monitoring, and database mode for persistent audit trails. The presence of structured JSON results, run logs, final summaries, alarm logs, event logs, and heartbeat files makes the outcome inspectable and repeatable.

## What was the biggest technical challenge?

The biggest technical challenge was matching records without a shared identifier while still avoiding false positives. The engine has to compare economic fields exactly, tolerate small floating point differences by rounding price and fee to four decimal places, and use a 24-hour created-time window to account for real trading workflow delays. The harder part is handling cases where multiple candidates look equally valid. In those cases, the engine must not guess; it emits `AMBIGUOUS` so operations can review the record manually. That decision protects correctness and prevents the system from hiding uncertain matches behind an automatic result.

## What tradeoffs did you make?

The main tradeoff was between automatic matching coverage and conservative exception handling. A more aggressive system could match more records automatically, but it would also increase the risk of incorrectly pairing a trade with the wrong confirmation. I chose a conservative design where exact economic fields and a bounded time window are required, and where equally close candidates become `AMBIGUOUS`. Another tradeoff was supporting both file mode and database mode. This adds some implementation complexity, but it makes the system easier to run locally while still supporting a more production-like PostgreSQL workflow.

## How did you think about scalability?

I treated scalability as something that should follow from a clean processing model rather than from premature complexity. The current design processes events sequentially, which is appropriate for deterministic reconciliation and easier auditability. Database mode improves scalability compared with file-only execution by allowing persisted input tables, indexed polling, idempotent ingestion, and stored reconciliation results. If volume increased significantly, the next step would be to partition the event stream by a safe business key such as broker, instrument, or trading desk, so independent subsets could be reconciled in parallel without creating cross-partition matching errors.

## How did you think about security?

Security is handled mainly through controlled configuration, limited exposure of sensitive data, and clear separation of responsibilities. Database credentials are read from environment variables rather than being hardcoded. Logs and result files are designed to explain reconciliation decisions without requiring unnecessary secrets. The alarm system uses optional integrations such as Slack, PagerDuty, and email through environment-based configuration. In a production deployment, I would strengthen this further with secret management, tighter database permissions, encrypted transport, access-controlled output storage, and stricter handling of personally identifiable or commercially sensitive trading data.

## What would you improve if you had more time?

If I had more time, I would add stronger data quality validation beyond timestamp consistency. The next useful checks would be positive price, positive volume, non-negative fee, non-empty trader and broker fields, and protection against future timestamps. I would also improve production readiness by adding richer metrics, dashboard integration, stronger alert routing, configurable matching tolerances, and a more durable state model for live-mode restarts. The highest priority improvement would be better observability, because operations systems are only useful if users can quickly understand what happened, when it happened, and why the engine made a particular decision.

## What did you learn from this project?

The main technical lesson is that reconciliation systems need to be designed around uncertainty, not only around the happy path. It is not enough to find matches; the system also has to explain late records, missing records, duplicate updates, ambiguous candidates, and bad source data. The main process lesson is that explicit tradeoffs matter. In a financial workflow, a conservative and auditable decision is often better than a clever but opaque one. This project reinforced the importance of deterministic processing, clear status models, strong tests, and operational visibility.

## What part of the project are you most prepared to discuss in depth?

I am most prepared to discuss the reconciliation logic, especially how the engine matches without shared IDs, how it handles 24-hour timing, how it detects ambiguity, and how SLA breaches remain non-terminal so late confirmations can still be processed. I can also go deep on the offline versus live execution model, the PostgreSQL persistence path, the callback-based separation between matching and reporting, and the testing strategy around edge cases.

## How would you summarize your contribution?

My contribution was to design and implement a reconciliation engine that turns two asynchronous trade datasets into clear operational outcomes. I built the core matching flow around deterministic event processing, explicit reconciliation statuses, structured reporting, live alarms, heartbeat monitoring, and optional PostgreSQL persistence. The result is a system that can be run locally for batch analysis or operated continuously for live monitoring, while keeping the business rules explainable and the outputs auditable.

