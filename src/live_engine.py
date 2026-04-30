"""
live_engine.py
--------------
Continuous (live) reconciliation engine.

Modes
~~~~~
  offline  — process all available data once, write a report, exit.
             This is the classic batch behaviour.

  live     — run indefinitely:
             • poll for new trades / confirmations every POLL_INTERVAL seconds
             • process new events through a persistent Reconciler
             • write results in real-time to files and (in DB mode) to the DB
             • heartbeat runs continuously in the background
             • exit cleanly on SIGTERM / SIGINT or on an unrecoverable error

Environment variables
~~~~~~~~~~~~~~~~~~~~~
  MODE              live | offline          default: offline
  POLL_INTERVAL     seconds between polls   default: 10
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

_POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", 10))


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

def _utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


def _epoch() -> datetime:
    """Datetime far in the past — used as initial 'since' checkpoint."""
    return datetime(1970, 1, 1, tzinfo=timezone.utc)


def _event_sort_order(event: dict) -> int:
    return -1 if event["kind"] == "confirmation" else 0


def _event_checkpoint(event: dict) -> tuple[datetime, int, int]:
    return (event["inserted_at"], _event_sort_order(event), int(event["id"]))


# ──────────────────────────────────────────────────────────────────────────────
# File-based live poller
# Watches Excel files for mtime changes and returns newly appearing rows.
# ──────────────────────────────────────────────────────────────────────────────

class FileLivePoller:
    """
    Polls two Excel files for changes.
    Tracks which trade_id / confirmation_id have already been processed and
    yields only new rows on each call to poll().
    """

    def __init__(self, trades_path: Path, confs_path: Path):
        self._trades_path = trades_path
        self._confs_path  = confs_path
        self._seen_trades: set[int] = set()
        self._seen_confs:  set[int] = set()
        self._trades_mtime: float = 0.0
        self._confs_mtime:  float = 0.0

    def poll(self) -> list[dict]:
        """
        Return new events since the last call.
        Re-reads the Excel files only when their mtime has changed.
        """
        import pandas as pd

        new_events: list[dict] = []

        # ── Trades ────────────────────────────────────────────────
        t_mtime = self._trades_path.stat().st_mtime
        if t_mtime != self._trades_mtime:
            self._trades_mtime = t_mtime
            df = pd.read_excel(self._trades_path)
            df["inserted_at"] = pd.to_datetime(df["inserted_at"], utc=True)
            df["created_at"]  = pd.to_datetime(df["created_at"],  utc=True)
            for row in df.to_dict(orient="records"):
                tid = int(row["trade_id"])
                if tid not in self._seen_trades:
                    self._seen_trades.add(tid)
                    new_events.append({
                        "kind":        "trade",
                        "id":          tid,
                        "inserted_at": row["inserted_at"],
                        "created_at":  row["created_at"],
                        "instrument":  str(row["instrument"]).strip(),
                        "price":       float(row["price"]),
                        "volume":      int(row["volume"]),
                        "fee":         float(row["fee"]),
                        "currency":    str(row["currency"]).strip(),
                        "trader":      str(row["trader"]).strip(),
                        "broker":      str(row["broker"]).strip(),
                        "raw":         row,
                    })

        # ── Confirmations ─────────────────────────────────────────
        c_mtime = self._confs_path.stat().st_mtime
        if c_mtime != self._confs_mtime:
            self._confs_mtime = c_mtime
            df = pd.read_excel(self._confs_path)
            df["inserted_at"] = pd.to_datetime(df["inserted_at"], utc=True)
            df["created_at"]  = pd.to_datetime(df["created_at"],  utc=True)
            for row in df.to_dict(orient="records"):
                cid = int(row["confirmation_id"])
                if cid not in self._seen_confs:
                    self._seen_confs.add(cid)
                    new_events.append({
                        "kind":        "confirmation",
                        "id":          cid,
                        "inserted_at": row["inserted_at"],
                        "created_at":  row["created_at"],
                        "instrument":  str(row["instrument"]).strip(),
                        "price":       float(row["price"]),
                        "volume":      int(row["volume"]),
                        "fee":         float(row["fee"]),
                        "currency":    str(row["currency"]).strip(),
                        "trader":      str(row["trader"]).strip(),
                        "broker":      str(row["broker"]).strip(),
                        "raw":         row,
                    })

        # Sort merged new events by inserted_at, confirmations first on ties
        new_events.sort(
            key=lambda e: (e["inserted_at"], 0 if e["kind"] == "confirmation" else 1)
        )
        return new_events


# ──────────────────────────────────────────────────────────────────────────────
# Live engine
# ──────────────────────────────────────────────────────────────────────────────

class LiveEngine:
    """
    Runs the reconciliation engine in continuous live mode.

    Parameters
    ----------
    reconciler      : Reconciler instance (kept alive between polls)
    reporter        : Reporter instance
    heartbeat       : HeartbeatMonitor (already started by the caller)
    poll_interval   : seconds between polls
    db_conn         : open psycopg2 connection, or None for file mode
    result_persister: ResultPersister, or None
    file_poller     : FileLivePoller, or None (used in file mode)
    log             : EventLogger
    """

    def __init__(
        self,
        *,
        reconciler,
        reporter,
        heartbeat,
        poll_interval: int = _POLL_INTERVAL,
        db_conn=None,
        result_persister=None,
        file_poller: Optional[FileLivePoller] = None,
        log,
    ):
        self._reconciler       = reconciler
        self._reporter         = reporter
        self._hb               = heartbeat
        self._poll_interval    = poll_interval
        self._conn             = db_conn
        self._persister        = result_persister
        self._file_poller      = file_poller
        self._log              = log

        # Checkpoint: last DB event seen as (inserted_at, sort_order, id)
        self._checkpoint: tuple[datetime, int, int] = (_epoch(), -2, -1)
        self._total_events   = 0
        self._total_polls    = 0
        self._running        = False

    # ── Public ────────────────────────────────────────────────────────────────

    def run(self) -> None:
        """
        Enter the infinite polling loop.
        Returns only when stop() is called (via signal handler).
        """
        from src.alarm import get_alarm_manager
        alarms = get_alarm_manager()
        alarms.enable_live_mode()

        self._running = True
        self._log._log.info(
            f"[LIVE_START]        Live mode started  "
            f"poll_interval={self._poll_interval}s  "
            f"source={'db' if self._conn else 'files'}"
        )
        print(
            f"\n🟢  LIVE MODE ACTIVE — polling every {self._poll_interval}s  "
            f"({'PostgreSQL' if self._conn else 'Excel files'})  "
            f"Press Ctrl-C to stop.\n"
        )

        while self._running:
            try:
                self._poll()
            except Exception as exc:
                self._log._log.error(
                    f"[LIVE_POLL_ERROR]   Poll #{self._total_polls} failed: "
                    f"{type(exc).__name__}: {exc}"
                )
                alarms.fire(
                    level="HIGH",
                    category="SYSTEM",
                    code="POLL_ERROR",
                    message=(
                        f"Live engine poll #{self._total_polls} raised "
                        f"{type(exc).__name__}: {exc}. "
                        f"Retrying in {self._poll_interval}s."
                    ),
                    payload={"exception": str(exc)},
                )

            if self._running:
                time.sleep(self._poll_interval)

        self._shutdown()

    def stop(self) -> None:
        """Signal the live loop to exit after the current poll."""
        self._running = False

    # ── Internal ──────────────────────────────────────────────────────────────

    def _poll(self) -> None:
        self._total_polls += 1

        if self._conn:
            new_events = self._poll_db()
        else:
            new_events = self._poll_files()

        if not new_events:
            self._hb.ping()
            self._reconciler.sweep(as_of=_utcnow())
            self._log._log.debug(
                f"[LIVE_POLL]         Poll #{self._total_polls}: no new events"
            )
            return

        self._log._log.info(
            f"[LIVE_POLL]         Poll #{self._total_polls}: "
            f"{len(new_events)} new event(s)"
        )

        last_event = None
        for event in new_events:
            self._reconciler.process(event)
            self._hb.ping()
            last_event = event
            self._total_events += 1

            # Advance DB checkpoint
            event_checkpoint = _event_checkpoint(event)
            if event_checkpoint > self._checkpoint:
                self._checkpoint = event_checkpoint

        # Live mode should only run the SLA sweep here.
        # Final unmatched/orphan statuses are emitted on shutdown.
        if last_event:
            self._reconciler.sweep(as_of=_utcnow())

        # Flush results to DB if in DB mode
        if self._persister:
            saved = self._flush_results_with_retry(context="live poll")
            if saved:
                self._log._log.info(
                    f"[LIVE_RESULTS]      {saved} result(s) written to DB"
                )

    def _poll_db(self) -> list[dict]:
        from src.db import poll_new_events

        try:
            return poll_new_events(self._conn, since=self._checkpoint)
        except Exception as exc:
            self._log._log.warning(
                f"[DB_RECONNECT]      Poll failed with {type(exc).__name__}: {exc}. "
                f"Reconnecting and retrying once."
            )
            self._reconnect_db(reason=f"poll failure: {type(exc).__name__}")
            return poll_new_events(self._conn, since=self._checkpoint)

    def _poll_files(self) -> list[dict]:
        assert self._file_poller is not None
        return self._file_poller.poll()

    def _shutdown(self) -> None:
        from src.alarm import get_alarm_manager
        alarms = get_alarm_manager()

        self._log._log.info(
            f"[LIVE_STOP]         Live mode stopped  "
            f"total_polls={self._total_polls}  "
            f"total_events={self._total_events}"
        )
        print(
            f"\n🔴  LIVE MODE STOPPED  "
            f"(polls={self._total_polls}, events={self._total_events})\n"
        )

        # Finalize any still-pending reconciliations before persisting results.
        self._reconciler.flush(as_of=_utcnow())

        if self._persister:
            saved = self._flush_results_with_retry(context="shutdown")
            if saved:
                self._log._log.info(
                    f"[LIVE_FINAL_FLUSH]  {saved} result(s) flushed on shutdown"
                )
        self._reporter.finalize()
        alarms.disable_live_mode()

    def _flush_results_with_retry(self, *, context: str) -> int:
        if not self._persister:
            return 0

        try:
            return self._persister.flush()
        except Exception as exc:
            self._log._log.warning(
                f"[DB_RECONNECT]      Result flush during {context} failed with "
                f"{type(exc).__name__}: {exc}. Reconnecting and retrying once."
            )
            self._reconnect_db(reason=f"flush failure during {context}: {type(exc).__name__}")
            return self._persister.flush()

    def _reconnect_db(self, *, reason: str) -> None:
        from src.db import get_connection

        old_conn = self._conn
        try:
            if old_conn is not None:
                old_conn.close()
        except Exception:
            pass

        new_conn = get_connection()
        self._conn = new_conn

        if self._persister and hasattr(self._persister, "set_connection"):
            self._persister.set_connection(new_conn)

        if hasattr(self._hb, "set_connection"):
            self._hb.set_connection(new_conn)
        else:
            self._hb._conn = new_conn

        self._log._log.info(
            f"[DB_RECONNECT_OK]   Reconnected to PostgreSQL after {reason}"
        )
