# Project-Based Technical Interview Q&A

Candidate: Konstantinos Papastamatiou

Project: Broker Trades Reconciliation Engine

## What exactly does the reconciliation engine do?

The reconciliation engine compares internally booked trades with external broker confirmations and determines whether each trade is confirmed, unresolved, ambiguous, invalid, or operationally late. The important constraint is that the two datasets do not share a common identifier. Internal trades have a `trade_id`, broker confirmations have a `confirmation_id`, and those two IDs cannot be joined directly. The engine therefore matches records using economic trade terms and timing logic.

The system supports both offline and live-style workflows. In offline mode, it processes a finite set of events from Excel files or PostgreSQL and produces reports at the end of the run. In live mode, it continuously polls for new records, keeps unmatched records pending, emits results as soon as decisions can be made, and raises alarms for operational exceptions. This makes the project more than a batch script. It behaves like an operations control process that can be used for historical analysis as well as near-real-time monitoring.

The output is not just a list of matches. The engine emits structured statuses such as `PROCESSED`, `SLA_BREACH`, `AMBIGUOUS`, `UNMATCHED`, `UNCONFIRMED_CONFIRMATION`, `DATA_QUALITY_ERROR`, and `POST_PROCESSED_UPDATE`. Those statuses are important because they tell Operations what action is required. A processed match may need no action, while an ambiguous match requires human review, a data quality error requires source-data correction, and an SLA breach indicates a timeliness issue even if the trade eventually reconciles.

## What problem in trading operations is this project solving?

The project solves the operational problem of confirming that what the firm booked internally agrees with what the broker confirmed externally. In trading operations, this matters because an incorrect or missing confirmation can affect positions, cash, settlement, risk views, and regulatory reporting. A trade is not operationally clean just because it exists in an internal system. It must agree with the external party and must be monitored until that agreement is established or an exception is resolved.

The harder part is that records arrive asynchronously. A trade may be booked before the broker confirmation arrives, but the reverse can also happen. The created time of the trade and the inserted time of the record are also different. A record can refer to an economic event that happened earlier but only became visible to Operations later. The engine models this by processing records in `inserted_at` order while using `created_at` to determine whether two records are economically close enough to match.

This is directly connected to operational risk. Without an automated control, Operations may rely on manual comparisons or delayed checks. That increases the chance that breaks are discovered late or inconsistently. The engine makes the process repeatable, deterministic, and auditable while still allowing human intervention for cases where automation would be unsafe.

## Why did you treat reconciliation as an event-processing problem instead of a simple join?

A simple join is not enough because the two sides do not share a reliable common key and because records can arrive at different times. If I treated reconciliation as a static join, I would lose the operational meaning of arrival order. I would know which records match after all data is available, but I would not know when Operations could have known about a missing confirmation, when an SLA was breached, or whether a confirmation arrived before the internal trade.

The event-processing model is more realistic. Each record is treated as something that becomes visible at a specific `inserted_at` time. When an internal trade arrives, the engine checks whether there is already a pending broker confirmation that matches it. If not, the trade remains pending. When a broker confirmation arrives, the same process happens in the other direction. This allows the system to handle both trade-first and confirmation-first scenarios.

This design also makes live monitoring possible. The same core logic can be used to process historical files and to process new records as they arrive. That is valuable because batch reconciliation and live operational monitoring should not use different business rules. If the rules diverge, the team risks seeing different outcomes depending on whether the process is run historically or in real time.

## How does the matching algorithm work?

The matching algorithm compares records using economic terms. A trade and confirmation must agree on instrument, price, volume, fee, currency, trader, and broker. The engine intentionally ignores the source-specific IDs as matching fields because `trade_id` and `confirmation_id` are not the same namespace. They are useful for audit and traceability, but not for deciding whether the records represent the same trade.

Timing is handled using `created_at`. The records do not need to have identical created timestamps because manual booking and broker confirmation workflows can introduce delays. Instead, the algorithm checks whether the created times fall within the allowed matching window. That gives the system enough flexibility to match realistic operational records without making the matching rule too loose.

When a new event arrives, the engine searches the opposite pending queue for candidates. If there is exactly one valid candidate, the trade and confirmation are matched and a `PROCESSED` result is emitted. If multiple candidates are valid but one is clearly closest in time, the engine can select the closest candidate. If multiple candidates are equally close or otherwise indistinguishable, the engine emits `AMBIGUOUS` instead of guessing. That conservative behavior is intentional because a wrong automatic match can hide a real operational break.

## Why is ambiguity treated as an exception instead of automatically choosing a candidate?

Ambiguity is treated as an exception because reconciliation is a control process, not just a matching exercise. If two or more confirmations could reasonably match the same trade, automatically choosing one can create a false sense of certainty. The system might mark a trade as confirmed while the actual discrepancy remains hidden. In a trading environment, that could affect position accuracy, settlement, cash breaks, or later investigation.

The safer decision is to make uncertainty visible. By emitting `AMBIGUOUS`, the engine tells Operations that automation cannot safely decide based on the available data. A human can then inspect the candidate records, check additional context, and decide whether the matching key should be improved. This may create more manual work in the short term, but it protects the integrity of the process.

In a production version, I would make ambiguity even more useful by storing the candidate IDs and the field-level explanation for why each candidate matched. That would help Operations resolve the case faster and would create evidence for improving future automation. For example, repeated ambiguity might show that the system needs additional fields such as side, account, exchange, strategy, clearing broker, or product-specific identifiers.

## How do `created_at` and `inserted_at` affect the design?

The engine uses `inserted_at` for processing order and operational visibility. This means events are processed in the order Operations would have seen them, not necessarily in the order the underlying trade activity happened. That matters because SLA breaches, pending states, and live monitoring depend on arrival order. If a trade was created at 10:00 but inserted at 10:30, Operations could not act on it before 10:30.

The engine uses `created_at` for matching logic because it describes when the economic event happened. Two records that represent the same trade should be close in created time, even if they were inserted into the system at different times. For example, a broker confirmation might be inserted later than the internal trade, but its created time should still correspond to the same economic trade event.

The distinction also supports data quality validation. A record with `created_at` later than `inserted_at` is suspicious because it implies the record was inserted before the event existed. The engine treats that as a `DATA_QUALITY_ERROR`. This is a simple rule, but it reflects an important operational principle: timestamp semantics must be clear, otherwise monitoring and reconciliation results become unreliable.

## Why did you process events deterministically and sequentially?

I processed events deterministically and sequentially because reconciliation decisions need to be explainable and reproducible. If the same input data is processed twice, the system should produce the same results in the same order. That is important for auditability and for debugging operational breaks. A nondeterministic reconciliation system would be hard to trust because an investigation could depend on timing or thread scheduling rather than business logic.

Sequential processing also keeps state management clear. The engine has a pending set of internal trades and a pending set of broker confirmations. Each incoming event either matches something, becomes pending, or produces an exception. This model is easy to reason about and easy to test because the state transitions are explicit.

There is a tradeoff. Sequential processing is not the maximum-throughput approach. However, for this project, correctness and clarity are more important than premature parallelism. If the volume increased, I would scale by partitioning the event stream across safe business boundaries such as broker, instrument, account, product group, or trading desk. The key condition is that a valid match must not be able to cross partitions. That preserves correctness while allowing parallel workers.

## How does the engine handle confirmations that arrive before trades?

The engine handles confirmation-first scenarios by keeping unmatched confirmations pending, just as it keeps unmatched trades pending. When a broker confirmation arrives and no matching internal trade is available yet, the confirmation is stored in the pending confirmations state. Later, when an internal trade arrives, the engine searches those pending confirmations for a match.

This is important because real operational workflows are not always trade-first. A broker confirmation might arrive quickly while the internal booking is delayed, or ingestion timing might make the confirmation visible first. A reconciliation system that assumes internal trades always arrive before confirmations would incorrectly classify these cases as breaks.

The project treats both sides symmetrically. A record can arrive first from either source, and the opposite-side record can match it later. This makes the engine more robust and better aligned with real trading operations.

## How does the engine handle trades that remain unmatched?

Trades that remain unmatched are kept pending while the engine continues to process events. If the engine reaches the end of an offline run, or if live mode is shutting down and pending records are flushed, unresolved internal trades are emitted as `UNMATCHED`. That status means the engine could not find a broker confirmation with matching economic terms within the available data.

An unmatched trade is operationally significant. It could mean the broker confirmation has not arrived yet, the confirmation exists but has different terms, the trade was booked incorrectly, the confirmation was ingested incorrectly, or the matching logic is missing a field or tolerance. The status does not assume the root cause. It classifies the record so Operations can investigate.

In a production workflow, I would enrich unmatched results with aging, source-system metadata, broker details, and investigation notes. I would also make sure unmatched records remain visible on a dashboard until resolved, rather than existing only as a final report line.

## How does the engine handle broker confirmations with no matching internal trade?

Broker confirmations without matching internal trades are emitted as `UNCONFIRMED_CONFIRMATION` when the engine flushes pending records. This status is important because it represents the opposite side of an unmatched trade. It may indicate that a broker believes a trade exists, but the firm has not booked it internally, or that the trade was booked with different terms and therefore could not match.

This case can be operationally serious. If the broker confirmation is valid and the internal system is missing the trade, the firm may have an incomplete position or incorrect risk view. If the confirmation is wrong, Operations may need to challenge the broker. Either way, the exception should be visible and tracked.

The engine preserves the confirmation ID and economic details in the result so the record can be investigated. In a more complete production design, I would link this to a workflow where Operations can mark the outcome as broker error, late internal booking, duplicate confirmation, corrected trade, or accepted exception.

## How does the SLA breach logic work?

The SLA breach logic checks whether a pending trade or confirmation has remained unresolved longer than the configured threshold. In the project, this is represented as a two-hour style operational threshold. When a pending record crosses that threshold without a match, the engine emits `SLA_BREACH`.

The key design decision is that `SLA_BREACH` is non-terminal. The record remains pending and can still match later. This is important because lateness and final reconciliation outcome are different facts. A trade can be late to confirm and still eventually become correctly confirmed. If the engine removed the record after the SLA breach, it would prevent the later valid match. If it only emitted the final match and ignored the lateness, Operations would lose visibility into process timeliness.

This design supports both operational control and final correctness. The breach tells the team that something was not resolved on time. The later `PROCESSED` result tells the team that the trade ultimately reconciled. Both events are useful and should be preserved.

## How does the engine handle updates after a trade has already been processed?

If an event arrives for a trade or confirmation that has already reached a terminal processed state, the engine emits `POST_PROCESSED_UPDATE`. This is designed to prevent silent rewriting of reconciliation history. Once a trade and confirmation have been matched, a later update could be harmless, but it could also indicate a correction, duplicate ingestion, or source-system issue.

The engine does not simply replace the previous result because that would damage auditability. Instead, it emits a new status that makes the update visible. Operations can then decide whether the update is expected, whether the original reconciliation should be reviewed, or whether a correction process is needed.

In a production version, I would add richer versioning around source records. That would allow the system to distinguish between exact duplicates, benign metadata updates, and economically meaningful changes. Economically meaningful post-processed updates should probably trigger a stronger alert because they can affect positions, cash, settlement, or reporting.

## How does the project handle data quality errors?

The project handles data quality errors by turning them into structured reconciliation results rather than allowing bad records to flow silently through the process. The most explicit rule is that `created_at` cannot be later than `inserted_at`. If that condition occurs, the engine emits `DATA_QUALITY_ERROR` and prevents the record from being matched.

That rule matters because the engine relies on timestamp semantics. `inserted_at` controls event ordering and operational visibility, while `created_at` controls economic matching. If those fields are inconsistent, reconciliation decisions become unreliable. It is better to reject the record into a clear exception state than to produce a questionable match.

In a production environment, I would expand data quality validation substantially. I would check that mandatory fields are present, quantities and prices are valid, currencies are known, instruments map to reference data, timestamps use consistent time zones, and product-specific attributes are internally consistent. I would also classify quality checks as blocking or non-blocking so the system can distinguish between records that cannot be reconciled and records that can be processed but still require review.

## What is the architecture of the project?

The project is structured around separation of concerns. `main.py` acts as the entry point and orchestrator. It parses configuration, selects offline or live mode, selects file or database input, starts heartbeat monitoring, wires callbacks, and finalizes reports. It does not contain the matching rules.

The ingestion layer normalizes input records into a common event shape. File-based ingestion is handled through the loader, which reads Excel files, converts rows into event dictionaries, and sorts them by `inserted_at`. Database ingestion is handled through the database module, which can create schema, load source rows, stream events, poll new records, and persist reconciliation results.

The reconciler is the core business-rule component. It receives normalized events, maintains pending state, applies matching logic, emits statuses, and avoids direct knowledge of files, databases, reports, or alarms. The reporter consumes results and writes human-readable and machine-readable outputs. The alarm and heartbeat components provide operational visibility. This design keeps the matching algorithm testable and makes it possible to change input or output mechanisms without rewriting reconciliation logic.

## Why did you separate the reconciler from the loader, reporter, and database layer?

I separated the reconciler from the surrounding infrastructure because the matching logic is the most important business logic in the project and should be easy to test independently. If the reconciler also knew about Excel files, PostgreSQL, reports, alarms, and command-line flags, the code would be harder to reason about and harder to change safely.

With the current design, the reconciler only needs normalized event dictionaries and a result callback. That means the same reconciliation logic can be used in offline file mode, offline database mode, live file mode, and live database mode. It also means unit tests can exercise the core logic without standing up a database or writing files.

This separation also supports future extension. If the team wanted to ingest from Kafka, an API, SFTP files, or another database, the ingestion layer could be changed while keeping the reconciler stable. If the team wanted to add a dashboard, the result output path could be extended without changing the matching algorithm.

## How does file mode work?

In file mode, the system reads internal trades and external broker confirmations from Excel files. The loader converts both datasets into a normalized event format with a `kind`, source ID, timestamps, economic fields, and raw source data. After normalization, the two event streams are merged and sorted by `inserted_at`.

The sorted event stream is then passed into the reconciler one event at a time. The reconciler does not care that the source was Excel. It only sees normalized events. This is useful because it keeps file mode as a simple input option rather than a separate reconciliation implementation.

File mode is valuable for local testing, interview demonstration, and batch-style analysis. It allows the project to be run without infrastructure while still exercising the real business logic. However, for production use, I would prefer database or streaming input because it provides stronger persistence, better checkpointing, and easier integration with dashboards and monitoring.

## How does PostgreSQL mode work?

PostgreSQL mode persists internal trades, external confirmations, and reconciliation results in separate tables. Internal trades and broker confirmations are loaded into source tables with their own primary keys. Reconciliation outcomes are written to a results table with status, run ID, timestamps, source IDs, reason, and economic fields.

The database layer supports both full event streaming and incremental polling. For full runs, it can stream all source events ordered by `inserted_at`. For live mode, it polls records after the last checkpoint. The checkpoint is composite rather than only timestamp-based, which protects against records that share the same `inserted_at` value. If the system only stored the last timestamp, it could skip records inserted at exactly the same time as the previous checkpoint.

This design makes the project more realistic for operations. Source records are durable, results are auditable, and reruns can be made idempotent. In production, I would add stronger migration management, role-based permissions, retention policies, partitioning for large tables, and indexes tailored to the most common operational queries.

## Why did you use a composite checkpoint in database polling?

The composite checkpoint is used because timestamps alone are not a safe cursor. Multiple records can share the same `inserted_at` value, especially if they are batch-loaded, inserted by the same process, or rounded to a limited precision. If live polling only tracks the last processed timestamp, the next poll may accidentally skip records with the same timestamp but later ordering.

The composite checkpoint includes additional ordering information so the poller can resume from the exact last processed event. Conceptually, the ordering is based on `inserted_at`, event type ordering, and source ID. This creates a stable total order over events. The system can then ask for records greater than the last processed tuple rather than records merely later than the last timestamp.

This is a small implementation detail with a large reliability impact. In operations systems, missed records are dangerous because they can create silent reconciliation gaps. A slightly more careful checkpoint design reduces that risk.

## What outputs does the project generate?

The project generates structured reconciliation results, run logs, final summaries, event logs, alarm logs, and heartbeat outputs depending on the execution mode. The core output is a collection of reconciliation results where each result contains a status, related trade and confirmation IDs when available, timestamps, reason, and relevant economic fields.

These outputs serve different users and purposes. Structured JSON results are useful for downstream processing, dashboards, and automated checks. Run logs and summaries are useful for quickly understanding what happened during a run. Alarm outputs are useful for live operational attention. Heartbeat files are useful for knowing whether the process is still alive.

The important design principle is that outputs should explain decisions, not just report counts. A result should allow someone to understand why the engine made a decision and which source records were involved. That supports auditability and faster investigation.

## How would you build a dashboard on top of this project?

I would build the dashboard from the persisted reconciliation results and current pending-state metrics. The real-time view should show process health, recent match activity, pending trade count, pending confirmation count, SLA breaches, ambiguous cases, unmatched trades, unconfirmed confirmations, and data quality errors. It should also show data freshness so users can tell whether the pipeline is still receiving records.

The historical view should focus on trends and root causes. I would show break rates by broker, instrument, trader, product type, desk, and time of day. I would show confirmation delay distributions, SLA breach frequency, repeated ambiguity patterns, and data quality error trends. This would help Operations move from reactive investigation to process improvement.

The dashboard should support drill-down. A high-level count is not enough. If a user clicks on ambiguous cases, they should see candidate records, field-level matching details, timestamps, and investigation status. For unmatched trades, they should see aging, broker, trader, instrument, and any related confirmations that were close but failed matching. That would make the dashboard an operational tool rather than just a reporting page.

## How does the alarm system fit into the design?

The alarm system is responsible for turning important reconciliation statuses into live operational notifications. The reconciler emits statuses, but it does not decide how alerts are delivered. That decision belongs to the reporting and alarm layer. This separation keeps the business logic clean while allowing alert policy to change independently.

In the project, alarm-worthy statuses include cases such as SLA breaches, unmatched trades, ambiguous matches, unconfirmed confirmations, and post-processed updates. These are statuses that may require human intervention or at least operational awareness. Normal processed matches are generally not alert-worthy because they represent successful automation.

In production, I would make alerting more configurable. Different statuses may require different severity levels, channels, and escalation policies. An SLA breach during market hours may need immediate attention, while a low-priority data warning might be batched. I would also add deduplication and alert suppression rules to avoid overwhelming users during a large upstream incident.

## What is the purpose of the heartbeat monitor?

The heartbeat monitor exists to show that the reconciliation process is alive. This is especially important in live mode. If the process stops receiving data or becomes stuck, the absence of alerts does not necessarily mean everything is healthy. It could mean the monitor itself has failed.

The heartbeat creates a separate signal of process health. Operations can use it to confirm that the engine is running and updating as expected. This is a basic but important production pattern. Monitoring systems should not only report business exceptions. They should also report whether the monitoring process itself is functioning.

In production, I would expand this into metrics such as last event processed time, last successful database poll, poll duration, result persistence latency, pending queue size, and error rate. Those metrics would make it easier to distinguish between a quiet market period, an upstream data delay, and an actual process failure.

## How did you make the project testable?

The project is testable because the core reconciliation logic is separated from infrastructure. The reconciler can be tested with in-memory event dictionaries and a simple result collector. There is no need to start PostgreSQL, read Excel files, or write reports in order to test matching behavior. That makes the most important business rules fast and deterministic to validate.

The tests focus on operationally risky scenarios. These include successful matches, confirmation-before-trade ordering, multiple independent pairs, floating point rounding behavior, closest timestamp selection, duplicate processed IDs, SLA handling, ambiguous candidates, unmatched trades, unconfirmed confirmations, and data quality rejection. These are exactly the cases where a reconciliation system can fail in subtle ways.

If I were extending the test suite for production, I would add integration tests for the database path, replay tests using realistic historical datasets, restart recovery tests for live mode, alerting tests, and regression tests based on real incident patterns. I would also add tests that verify invariants, such as a single trade not being matched to multiple confirmations unless explicitly modeled as a split or allocation case.

## What are the most important edge cases handled by the project?

The most important edge cases are records arriving in either order, ambiguous candidate matches, late confirmations, unmatched trades, confirmations without internal trades, impossible timestamps, and updates after processing. These are more important than the happy path because they represent the situations that create operational risk.

Confirmation-before-trade ordering matters because real processes are asynchronous. Ambiguity matters because false automatic matches are dangerous. SLA breaches matter because timeliness is a separate control from final correctness. Data quality errors matter because bad input can produce misleading reconciliation results. Post-processed updates matter because historical decisions should not be silently rewritten.

The project explicitly models these cases as statuses. That is the key design choice. Instead of treating every failure as an exception or log message, the system turns operational states into structured results. That makes them visible, reportable, and auditable.

## What tradeoff did you make between automation and control?

The main tradeoff was choosing conservative automation over aggressive matching. The engine automatically matches records when the evidence is strong, but it refuses to guess when multiple candidates are equally plausible. This reduces the automatic match rate in some cases, but it protects the process from false positives.

In trading operations, a false match can be worse than an unmatched record. An unmatched record is visible and can be investigated. A false match may look clean while hiding a discrepancy. That is why the engine emits `AMBIGUOUS` when it cannot decide safely.

The broader principle is that automation should reduce manual effort without weakening control. The goal is not to make every exception disappear. The goal is to automate clear cases and make unclear cases easier to investigate.

## How would you extend the engine for listed derivatives?

For listed derivatives, I would extend the data model and matching key to include contract-specific attributes. A simple instrument field is usually not enough. The engine would need fields such as exchange, product code, expiry, strike, option type, contract multiplier, side, account, clearing broker, and potentially trade venue or order reference.

The matching logic would also need to understand product conventions. For example, options with the same underlying but different expiry or strike are completely different contracts. Futures rolls and expiry dates can create cases where the same underlying is not enough to identify the product. Fees and commissions may also follow exchange or broker-specific rules.

I would keep the reconciliation framework generic but make the product matching rules configurable. The framework would still handle ingestion, event ordering, pending state, persistence, alarms, and reporting. The listed-derivatives adapter would define the economic key, tolerances, and exception logic specific to those products.

## How would you extend the engine for OTC derivatives or structured products?

For OTC derivatives and structured products, I would make the product model much richer. These products may not be fully described by a standard instrument code, price, and quantity. The reconciliation may need to compare notional, counterparty, effective date, maturity date, underlying assets, coupon terms, barriers, observation dates, option features, settlement terms, and legal entity information.

The biggest design change would be moving from a flat generic matching key to product-specific schemas. A structured product can contain embedded derivatives or payoff rules, so reconciliation may need to validate both the high-level trade and the underlying economic terms. The system should be able to say exactly which term differs, not merely that the record failed to match.

I would still preserve the event-driven architecture. The same lifecycle applies: records arrive, they are normalized, product-specific matching rules are applied, and exceptions are emitted. The difference is that the economic comparison layer becomes deeper and more product-aware.

## How would you improve the matching algorithm?

I would improve the matching algorithm by making it more configurable, more explainable, and more product-aware. Configurability matters because different products and brokers may require different matching keys and tolerances. Explainability matters because Operations needs to understand why a record did or did not match. Product awareness matters because cash equities, listed options, futures, OTC derivatives, and structured products have different economic attributes.

I would add candidate scoring that records why each candidate was considered and why it was accepted or rejected. For example, the engine could show that two records matched on instrument, volume, currency, trader, and broker, but failed because price differed by more than the allowed tolerance. That would make investigation faster.

I would also add stronger handling for split trades, partial fills, allocations, cancellations, and corrections. The current project assumes a one-to-one relationship between an internal trade and a broker confirmation. In real trading systems, one-to-many or many-to-one relationships may occur, and the reconciliation model would need to support them carefully.

## How would you improve the database model?

I would improve the database model by adding product-specific fields, richer status history, candidate match details, investigation workflow metadata, and stronger indexing. The current model is appropriate for the project because it separates source records from reconciliation outcomes, but production use would require more detail.

For auditability, I would store not only final results but also candidate evaluation details for exceptions. For example, an ambiguous result should store which candidates were considered. A failed match could store which fields differed. A post-processed update should store whether the update changed economic terms or only metadata.

For operations workflow, I would add fields such as owner, investigation status, resolution reason, resolution timestamp, comments, and escalation level. That would allow the database to support not only detection but also exception management. I would also consider partitioning large result tables by date and indexing common query paths such as status, broker, instrument, run ID, and unresolved exception age.

## How would you make live mode more production-ready?

I would make live mode more production-ready by making pending state durable, strengthening restart recovery, improving observability, and adding controlled deployment behavior. In the current project, live mode demonstrates continuous polling and operational monitoring, but a production system should recover cleanly after process restarts without losing context.

Durable pending state would allow the engine to restart and continue from the last known reconciliation state. Without that, the system may need to replay historical events after a restart. Replay can work if deterministic and bounded, but durable state can reduce recovery time. I would choose the approach based on data volume, operational requirements, and audit needs.

I would also add metrics, health checks, alert routing, retry handling, dead-letter handling for malformed events, and runbooks. Live systems fail in practical ways: databases become unavailable, files arrive late, schemas change, alerts fail, or upstream systems send bad records. Production readiness means detecting those failures clearly and recovering predictably.

## How would you handle replay and reruns?

I would handle replay and reruns by making reconciliation deterministic and by preserving source data separately from results. If the same source records are replayed with the same rules, the engine should produce the same results. That makes reruns useful for debugging, backfills, and validating changes to the logic.

The database design supports this by storing source trades and confirmations separately from reconciliation results. Results can include a run ID, which allows multiple runs over the same source data to be compared. That is useful when testing a new matching rule because the team can compare the old and new results before deploying the change.

In production, I would add explicit rule-versioning. A reconciliation result should know which version of the matching logic produced it. Without rule-versioning, historical comparisons become harder because a result from last month may not have been produced with the same logic as a result today.

## What would you do if reconciliation results disagree with a trader's expectation?

I would first inspect the specific source records and the exact reason the engine produced its result. If the engine marked the trade as unmatched, I would check whether a broker confirmation exists with different terms. If it marked the case as ambiguous, I would inspect the candidate records. If it rejected the record for data quality, I would check timestamp semantics and source-system behavior.

Then I would determine whether the engine is wrong, the source data is wrong, or the expectation is based on context that the engine does not yet receive. This distinction is important. Sometimes the code has a bug. Sometimes the booking or confirmation is wrong. Sometimes the matching logic is missing a valid field such as side, account, or broker reference.

I would avoid changing the rule immediately based on one disputed case. I would use the case as evidence, check whether it is isolated or recurring, and then decide whether a targeted logic change is justified. If a rule changes, I would backtest it against historical data to make sure it improves automation without increasing false matches.

## How would you investigate a production break from this system?

I would start by identifying whether the break is a business exception or a system failure. A business exception means the engine is running correctly and has detected an unmatched trade, ambiguous match, data quality issue, or late confirmation. A system failure means the engine itself is not processing correctly, for example due to database connectivity, ingestion failure, schema mismatch, or stalled polling.

For a business exception, I would inspect the result status, source IDs, timestamps, economic fields, and any candidate records. I would compare the internal trade and broker confirmation field by field. I would check whether the issue is missing data, mismatched economics, timing, duplicate records, or incomplete matching criteria.

For a system failure, I would check heartbeat freshness, event logs, database poll timestamps, result persistence errors, and upstream data availability. The investigation path depends heavily on observability. That is why I included heartbeat and event logging in the design, and why I would expand those into production metrics.

## What are the limitations of the current implementation?

The current implementation uses a simplified product model and assumes mostly one-to-one matching between trades and confirmations. That is acceptable for the project, but real trading environments may involve partial fills, allocations, cancellations, corrections, split bookings, and more complex products. Those would require richer modeling.

The matching rules are also relatively static. In production, I would expect product-specific and broker-specific matching logic, configurable tolerances, stronger reference data integration, and better explanation of rejected candidates. The current engine gives clear statuses, but it could provide more field-level diagnostics.

Live mode is useful as a demonstration of continuous monitoring, but production live mode would need durable state, stronger restart behavior, better metrics, alert deduplication, deployment controls, and runbooks. These are not weaknesses in the project goal; they are the natural next steps when moving from a challenge implementation to an operational service.

## How would you explain the project in a technical deep dive?

I would start with the data problem: two append-only sources, different identifiers, asynchronous arrival, and no direct join key. Then I would explain the event model: normalize both sources into a common event format, sort by `inserted_at`, process events sequentially, and keep unmatched records pending.

Next, I would explain the matching logic: compare economic terms, apply a created-time window, choose a clear candidate when possible, and emit ambiguity when the system cannot safely decide. Then I would describe the status model because that is the operational output of the system. `PROCESSED` means a confident match. `SLA_BREACH` means unresolved beyond the threshold but still matchable. `UNMATCHED` and `UNCONFIRMED_CONFIRMATION` represent unresolved records at flush. `DATA_QUALITY_ERROR` means the source data violates a rule. `POST_PROCESSED_UPDATE` means a later event affected an already processed ID.

Finally, I would cover the architecture: `main.py` orchestrates modes, the loader and database modules provide normalized events, the reconciler owns business logic, the reporter writes outputs, the alarm system handles live notifications, and heartbeat monitoring shows process health. This structure makes the core logic reusable, testable, and easier to extend.

## What questions do you expect senior interviewers to ask about this project?

Senior interviewers are likely to ask why the design is event-based, why the engine uses `inserted_at` for ordering and `created_at` for matching, how ambiguity is handled, why SLA breaches are non-terminal, and how the system avoids false positive matches. They may also ask how the system scales, how it handles restarts, how it would support derivatives or structured products, and how the database polling avoids skipped records.

They may also challenge the simplified assumptions. For example, they may ask what happens with partial fills, one-to-many matches, cancellations, corrections, time zones, duplicate confirmations, broker-specific tolerances, or missing reference data. Those are fair questions. The best answer is to acknowledge that the current project intentionally models a clear core reconciliation problem, then explain how the architecture can be extended without changing the fundamental control model.

They may also ask how I would know the tool is working in production. I would answer in terms of metrics, dashboards, heartbeat, exception aging, reconciliation rates, alert quality, and operational feedback. A reconciliation engine is only useful if users trust its decisions and can quickly investigate its exceptions.
