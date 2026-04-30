"""
heartbeat.py
------------
Background heartbeat monitor for the Reconciliation Engine.

What it does
~~~~~~~~~~~~
  Every HEARTBEAT_INTERVAL seconds the monitor:
    1.  Writes a JSON status entry to output/heartbeat.log
    2.  Checks database connectivity  (SELECT 1  — only in DB mode)
    3.  Checks application liveness   (time since last event was processed)
    4.  Fires alarms for any failure condition

Liveness concept
~~~~~~~~~~~~~~~~
  The main processing loop calls heartbeat.ping() after each event.
  If no ping arrives within STALE_THRESHOLD seconds, the heartbeat
  considers the application stalled and raises an alarm.

  For short batch runs (all events processed in < STALE_THRESHOLD)
  this will never trigger — by design.  It becomes relevant when
  the engine is run in a long-lived / streaming mode.

Configuration (environment variables)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
  HEARTBEAT_INTERVAL   seconds between checks          default: 30
  HEARTBEAT_STALE      seconds without a ping = stale  default: 120

Usage
~~~~~
  from src.heartbeat import HeartbeatMonitor

  hb = HeartbeatMonitor(db_conn=conn)   # conn=None for file mode
  hb.start()

  # inside the main event loop:
  hb.ping()

  # after the run:
  hb.stop()
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

_OUTPUT_DIR   = Path(__file__).parent.parent / "output"
_HB_LOG       = _OUTPUT_DIR / "heartbeat.log"
_HB_STATUS    = _OUTPUT_DIR / "heartbeat_status.json"   # latest status snapshot

_DEFAULT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", 30))
_DEFAULT_STALE    = int(os.environ.get("HEARTBEAT_STALE",    120))


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


# ──────────────────────────────────────────────────────────────────────────────
# HeartbeatMonitor
# ──────────────────────────────────────────────────────────────────────────────

class HeartbeatMonitor:
    """
    Daemon thread that periodically checks DB + app liveness and
    emits alarms on failure.
    """

    def __init__(
        self,
        db_conn=None,
        interval: int = _DEFAULT_INTERVAL,
        stale_threshold: int = _DEFAULT_STALE,
    ):
        """
        Parameters
        ----------
        db_conn         : open psycopg2 connection, or None (file mode)
        interval        : seconds between heartbeat checks
        stale_threshold : seconds without a ping before app is considered stale
        """
        _OUTPUT_DIR.mkdir(exist_ok=True)

        self._conn             = db_conn
        self._interval         = interval
        self._stale_threshold  = stale_threshold

        self._started_at       = _now()
        self._last_ping        = _now()          # updated by ping()
        self._beat_count       = 0
        self._running          = False
        self._thread: Optional[threading.Thread] = None
        self._wake             = threading.Event()

        # Lazy imports to avoid circular dependency
        self._log   = None
        self._alarm = None

    # ── Public API ────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Start the background heartbeat thread."""
        from src.event_logger import get_logger
        from src.alarm import get_alarm_manager
        self._log   = get_logger()
        self._alarm = get_alarm_manager()

        self._running = True
        self._wake.clear()
        self._thread  = threading.Thread(
            target=self._run,
            name="heartbeat",
            daemon=True,   # dies automatically when main thread exits
        )
        self._thread.start()
        self._log._log.info(
            f"[HEARTBEAT_START]   interval={self._interval}s  "
            f"stale_threshold={self._stale_threshold}s  "
            f"db_mode={'yes' if self._conn else 'no'}"
        )
        print(f"💓  Heartbeat monitor started  "
              f"(interval={self._interval}s, stale_after={self._stale_threshold}s)")

    def stop(self) -> None:
        """Signal the heartbeat thread to stop and wait for it."""
        self._running = False
        self._wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=self._interval + 2)
        if self._log:
            self._log._log.info(
                f"[HEARTBEAT_STOP]    beats={self._beat_count}  "
                f"uptime={((_now() - self._started_at).total_seconds()):.0f}s"
            )
        print(f"💓  Heartbeat monitor stopped  (total beats: {self._beat_count})")

    def ping(self) -> None:
        """
        Called by the main processing loop after each event.
        Updates the last-seen timestamp used by the liveness check.
        """
        self._last_ping = _now()

    def set_connection(self, conn) -> None:
        """Swap to a new DB connection after the engine reconnects."""
        self._conn = conn

    # ── Background loop ───────────────────────────────────────────────────────

    def _run(self) -> None:
        while self._running:
            if self._wake.wait(timeout=self._interval):
                break
            if self._running:
                try:
                    self._beat()
                except Exception as exc:
                    # The heartbeat itself must never crash the process
                    print(f"⚠️  Heartbeat internal error: {exc}")

    def _beat(self) -> None:
        self._beat_count += 1
        now = _now()

        db_ok,  db_msg  = self._check_db()
        app_ok, app_msg = self._check_app_liveness(now)

        status = {
            "beat":            self._beat_count,
            "checked_at":      _iso(now),
            "uptime_seconds":  round((now - self._started_at).total_seconds()),
            "db_mode":         self._conn is not None,
            "db_ok":           db_ok,
            "db_message":      db_msg,
            "app_ok":          app_ok,
            "app_message":     app_msg,
            "overall":         "OK" if (db_ok and app_ok) else "DEGRADED",
        }

        self._write_status(status)
        self._write_log(status)
        self._maybe_alarm(status, db_ok, db_msg, app_ok, app_msg, now)

        level_icon = "✅" if status["overall"] == "OK" else "⚠️ "
        print(
            f"💓  [{_iso(now)[:19]}]  beat #{self._beat_count}  "
            f"db={'OK' if db_ok else 'FAIL'}  "
            f"app={'OK' if app_ok else 'STALE'}  {level_icon}"
        )

    # ── Health checks ─────────────────────────────────────────────────────────

    def _check_db(self) -> tuple[bool, str]:
        """Ping the database with SELECT 1.  Returns (ok, message)."""
        if self._conn is None:
            return True, "DB mode disabled (file-only run)"

        try:
            # Use a new cursor per beat — connection may be long-lived
            with self._conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            return True, "PostgreSQL reachable — SELECT 1 OK"
        except Exception as exc:
            return False, f"PostgreSQL unreachable: {type(exc).__name__}: {exc}"

    def _check_app_liveness(self, now: datetime) -> tuple[bool, str]:
        """
        Check that the main loop pinged recently.
        Returns (ok, message).
        """
        elapsed = (now - self._last_ping).total_seconds()
        if elapsed <= self._stale_threshold:
            return True, f"Last event processed {elapsed:.0f}s ago (threshold={self._stale_threshold}s)"
        return False, (
            f"No event processed for {elapsed:.0f}s "
            f"(threshold={self._stale_threshold}s) — application may be stalled"
        )

    # ── Alarm dispatch ────────────────────────────────────────────────────────

    def _maybe_alarm(self, status, db_ok, db_msg, app_ok, app_msg, now) -> None:
        if not db_ok:
            self._alarm.fire(
                level="CRITICAL",
                category="SYSTEM",
                code="DB_UNREACHABLE",
                message=(
                    f"Heartbeat beat #{self._beat_count}: "
                    f"PostgreSQL is NOT reachable. "
                    f"Detail: {db_msg}. "
                    f"IMMEDIATE ACTION REQUIRED: check the database container / service."
                ),
                payload={"beat": self._beat_count, "detail": db_msg,
                         "checked_at": _iso(now)},
            )

        if not app_ok:
            self._alarm.fire(
                level="HIGH",
                category="SYSTEM",
                code="APP_STALE",
                message=(
                    f"Heartbeat beat #{self._beat_count}: "
                    f"Application appears stalled — {app_msg}. "
                    f"The reconciliation engine may have stopped processing events. "
                    f"ACTION REQUIRED: check process health and logs."
                ),
                payload={"beat": self._beat_count, "detail": app_msg,
                         "checked_at": _iso(now)},
            )

    # ── Output ────────────────────────────────────────────────────────────────

    def _write_status(self, status: dict) -> None:
        """Overwrite the latest-status snapshot file (always reflects current state)."""
        with open(_HB_STATUS, "w", encoding="utf-8") as f:
            json.dump(status, f, indent=2, default=str)

    def _write_log(self, status: dict) -> None:
        """Append one JSON line per beat to the heartbeat log."""
        with open(_HB_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(status, default=str) + "\n")
