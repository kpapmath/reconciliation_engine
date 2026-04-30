#!/usr/bin/env python3
"""
main.py
-------
Entry point for the Broker Trades Reconciliation Engine.

Modes
-----
  offline  (default)
      Process all available data once, write reports, exit.

  live
      Run indefinitely — poll for new data every POLL_INTERVAL seconds,
      process events in real-time, heartbeat runs continuously.
      Exits only on Ctrl-C (SIGINT), SIGTERM, or an unrecoverable crash.

Usage
-----
    # Offline — file mode (default)
    python main.py

    # Offline — DB mode
    python main.py --use-db

    # Live — file mode
    python main.py --mode live

    # Live — DB mode (recommended for production)
    python main.py --mode live --use-db

    # Environment variable equivalents
    MODE=live USE_DB=true python main.py

PostgreSQL environment variables (DB mode only)
-----------------------------------------------
    POSTGRES_HOST      default: localhost
    POSTGRES_PORT      default: 5432
    POSTGRES_DB        default: recon
    POSTGRES_USER      default: recon
    POSTGRES_PASSWORD  default: recon

Tuning
------
    POLL_INTERVAL      seconds between live polls       default: 10
    HEARTBEAT_INTERVAL seconds between heartbeat checks default: 30
    HEARTBEAT_STALE    seconds without ping = stale     default: 120
    REPORT_START       optional ISO datetime for final_summary.json
    REPORT_END         optional ISO datetime for final_summary.json
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path

from src.event_logger import get_logger
from src.heartbeat import HeartbeatMonitor
from src.loader import event_stream
from src.reconciler import Reconciler
from src.reporter import Reporter

_EVENTS_LOG = Path("output/events.log")


# ──────────────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────────────

def parse_args():
    p = argparse.ArgumentParser(
        description="Broker Trades Reconciliation Engine",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--trades",
        default="internal_trades.xlsx",
        help="Path to internal trades Excel file  (default: internal_trades.xlsx)",
    )
    p.add_argument(
        "--confirmations",
        default="external_confirmations.xlsx",
        help="Path to confirmations Excel file  (default: external_confirmations.xlsx)",
    )
    p.add_argument(
        "--use-db",
        action="store_true",
        default=os.environ.get("USE_DB", "").lower() in ("1", "true", "yes"),
        help="Read/write via PostgreSQL.  Also: USE_DB=true",
    )
    p.add_argument(
        "--mode",
        choices=["live", "offline"],
        default=os.environ.get("MODE", "offline").lower(),
        help=(
            "offline  — process existing data once then exit  (default)\n"
            "live     — poll continuously until stopped\n"
            "Also: MODE=live"
        ),
    )
    p.add_argument(
        "--report-start",
        default=os.environ.get("REPORT_START"),
        help=(
            "Optional ISO datetime lower bound for output/final_summary.json "
            "(filters result triggered_at). Also: REPORT_START"
        ),
    )
    p.add_argument(
        "--report-end",
        default=os.environ.get("REPORT_END"),
        help=(
            "Optional ISO datetime upper bound for output/final_summary.json "
            "(filters result triggered_at). Also: REPORT_END"
        ),
    )
    return p.parse_args()


# ──────────────────────────────────────────────────────────────────────────────
# Signal handlers
# ──────────────────────────────────────────────────────────────────────────────

def _register_signals(log, live_engine_ref: list) -> None:
    """
    Register SIGINT / SIGTERM handlers.
    In live mode we stop the engine gracefully instead of hard-exiting.
    live_engine_ref is a one-element list so we can mutate it from the closure.
    """
    def _on_sigint(signum, frame):
        log.engine_interrupt()
        engine = live_engine_ref[0] if live_engine_ref else None
        if engine:
            print("\n⚠️  Ctrl-C received — stopping live engine gracefully…")
            engine.stop()
        else:
            sys.exit(130)

    def _on_sigterm(signum, frame):
        log.engine_terminate()
        engine = live_engine_ref[0] if live_engine_ref else None
        if engine:
            print("\n⚠️  SIGTERM received — stopping live engine gracefully…")
            engine.stop()
        else:
            sys.exit(143)

    signal.signal(signal.SIGINT,  _on_sigint)
    signal.signal(signal.SIGTERM, _on_sigterm)


# ──────────────────────────────────────────────────────────────────────────────
# Offline mode helpers
# ──────────────────────────────────────────────────────────────────────────────

def _run_offline_file(trades_path: Path, confs_path: Path, report_start=None, report_end=None) -> int:
    hb = HeartbeatMonitor(db_conn=None)
    hb.start()
    try:
        reporter   = Reporter(report_start=report_start, report_end=report_end)
        reconciler = Reconciler(on_result=reporter.handle_result)
        total = 0
        last  = None
        for event in event_stream(trades_path, confs_path):
            reconciler.process(event)
            hb.ping()
            last  = event
            total += 1
        if last:
            reconciler.flush(as_of=last["inserted_at"])
        reporter.finalize()
    finally:
        hb.stop()
    return total


def _run_offline_db(trades_path: Path, confs_path: Path, log,
                    report_start=None, report_end=None) -> int:
    from src.db import (
        get_connection, ensure_schema,
        load_trades_from_excel, load_confirmations_from_excel,
        event_stream_from_db, ResultPersister, count_rows,
    )
    log._log.info(
        f"[DB_CONNECT]        Connecting to PostgreSQL at "
        f"{os.environ.get('POSTGRES_HOST','localhost')}:"
        f"{os.environ.get('POSTGRES_PORT',5432)} "
        f"db={os.environ.get('POSTGRES_DB','recon')}"
    )
    conn = get_connection()
    ensure_schema(conn)
    log._log.info("[DB_SCHEMA]         Schema ensured.")

    t = load_trades_from_excel(trades_path, conn)
    log._log.info(f"[DB_LOAD_TRADES]    new rows: {t}")
    c = load_confirmations_from_excel(confs_path, conn)
    log._log.info(f"[DB_LOAD_CONFS]     new rows: {c}")

    counts = count_rows(conn)
    log._log.info(
        f"[DB_COUNTS]         trades={counts['internal_trades']}  "
        f"confs={counts['external_confirmations']}  "
        f"results={counts['reconciliation_results']}"
    )

    persister = ResultPersister(conn)
    log._log.info(f"[DB_RUN_ID]         run_id={persister.run_id}")

    reporter = Reporter(report_start=report_start, report_end=report_end)

    def _on_result(r):
        reporter.handle_result(r)
        persister.save(r)

    reconciler = Reconciler(on_result=_on_result)

    hb = HeartbeatMonitor(db_conn=conn)
    hb.start()
    try:
        total = 0
        last  = None
        for event in event_stream_from_db(conn):
            reconciler.process(event)
            hb.ping()
            last  = event
            total += 1
        if last:
            reconciler.flush(as_of=last["inserted_at"])
        saved = persister.flush()
        log._log.info(f"[DB_RESULTS_SAVED]  rows: {saved}")
        reporter.finalize()
    finally:
        hb.stop()

    conn.close()
    return total


# ──────────────────────────────────────────────────────────────────────────────
# Live mode helpers
# ──────────────────────────────────────────────────────────────────────────────

def _run_live_file(trades_path: Path, confs_path: Path, log,
                   live_engine_ref: list, report_start=None, report_end=None) -> None:
    from src.live_engine import LiveEngine, FileLivePoller

    poll_interval = int(os.environ.get("POLL_INTERVAL", 10))
    reporter      = Reporter(report_start=report_start, report_end=report_end)
    reconciler    = Reconciler(on_result=reporter.handle_result)
    hb            = HeartbeatMonitor(db_conn=None)
    hb.start()

    engine = LiveEngine(
        reconciler    = reconciler,
        reporter      = reporter,
        heartbeat     = hb,
        poll_interval = poll_interval,
        file_poller   = FileLivePoller(trades_path, confs_path),
        log           = log,
    )
    live_engine_ref[0] = engine
    try:
        engine.run()
    finally:
        hb.stop()


def _run_live_db(trades_path: Path, confs_path: Path, log,
                 live_engine_ref: list, report_start=None, report_end=None) -> None:
    from src.db import (
        get_connection, ensure_schema,
        load_trades_from_excel, load_confirmations_from_excel,
        count_rows, ResultPersister,
    )
    from src.live_engine import LiveEngine

    poll_interval = int(os.environ.get("POLL_INTERVAL", 10))

    log._log.info(
        f"[DB_CONNECT]        Connecting to PostgreSQL at "
        f"{os.environ.get('POSTGRES_HOST','localhost')}:"
        f"{os.environ.get('POSTGRES_PORT',5432)} "
        f"db={os.environ.get('POSTGRES_DB','recon')}"
    )
    conn = get_connection()
    ensure_schema(conn)
    log._log.info("[DB_SCHEMA]         Schema ensured.")

    t = load_trades_from_excel(trades_path, conn)
    log._log.info(f"[DB_LOAD_TRADES]    new rows: {t}")
    c = load_confirmations_from_excel(confs_path, conn)
    log._log.info(f"[DB_LOAD_CONFS]     new rows: {c}")

    counts = count_rows(conn)
    log._log.info(
        f"[DB_COUNTS]         trades={counts['internal_trades']}  "
        f"confs={counts['external_confirmations']}"
    )

    persister  = ResultPersister(conn)
    reporter   = Reporter(report_start=report_start, report_end=report_end)

    def _on_result(r):
        reporter.handle_result(r)
        persister.save(r)

    reconciler = Reconciler(on_result=_on_result)
    hb         = HeartbeatMonitor(db_conn=conn)
    hb.start()

    engine = LiveEngine(
        reconciler       = reconciler,
        reporter         = reporter,
        heartbeat        = hb,
        poll_interval    = poll_interval,
        db_conn          = conn,
        result_persister = persister,
        log              = log,
    )
    live_engine_ref[0] = engine
    try:
        engine.run()
    finally:
        hb.stop()
        conn.close()


# ──────────────────────────────────────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────────────────────────────────────

def main():
    log = get_logger()

    if _EVENTS_LOG.exists() and _EVENTS_LOG.stat().st_size > 0:
        log.engine_restart(reason="output/events.log from a previous run detected")

    # Shared mutable reference so signal handlers can reach the live engine
    live_engine_ref: list = [None]
    _register_signals(log, live_engine_ref)

    args        = parse_args()
    trades_path = Path(args.trades)
    confs_path  = Path(args.confirmations)
    mode        = args.mode      # "live" | "offline"
    use_db      = args.use_db
    report_start = args.report_start
    report_end = args.report_end

    for p in (trades_path, confs_path):
        if not p.exists():
            raise FileNotFoundError(f"Cannot find data file: {p}")

    log.engine_start(trades_path, confs_path)
    log._log.info(
        f"[RUN_CONFIG]        mode={mode}  use_db={use_db}  "
        f"poll_interval={os.environ.get('POLL_INTERVAL', 10)}s  "
        f"report_start={report_start or 'BEGINNING'}  "
        f"report_end={report_end or 'END'}"
    )

    total_events = 0
    try:
        if mode == "offline":
            if use_db:
                total_events = _run_offline_db(
                    trades_path, confs_path, log,
                    report_start=report_start,
                    report_end=report_end,
                )
            else:
                total_events = _run_offline_file(
                    trades_path, confs_path,
                    report_start=report_start,
                    report_end=report_end,
                )
        else:  # live
            if use_db:
                _run_live_db(
                    trades_path, confs_path, log, live_engine_ref,
                    report_start=report_start,
                    report_end=report_end,
                )
            else:
                _run_live_file(
                    trades_path, confs_path, log, live_engine_ref,
                    report_start=report_start,
                    report_end=report_end,
                )

    except SystemExit:
        raise   # let signal-triggered exits propagate normally
    except Exception as exc:
        log.engine_crash(exc)
        raise

    log.engine_stop(total_events)


if __name__ == "__main__":
    main()
