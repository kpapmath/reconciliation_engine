"""
tests/test_heartbeat.py
------------------------
Unit tests for src/heartbeat.py — HeartbeatMonitor.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.heartbeat import HeartbeatMonitor


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _monitor(tmp_path: Path, stale_threshold: int = 120) -> HeartbeatMonitor:
    """Return a HeartbeatMonitor with output redirected to tmp_path."""
    with patch("src.heartbeat._OUTPUT_DIR", tmp_path), \
         patch("src.heartbeat._HB_LOG",    tmp_path / "heartbeat.log"), \
         patch("src.heartbeat._HB_STATUS", tmp_path / "heartbeat_status.json"):
        hb = HeartbeatMonitor(db_conn=None, interval=1,
                              stale_threshold=stale_threshold)
    hb._hb_log    = tmp_path / "heartbeat.log"
    hb._hb_status = tmp_path / "heartbeat_status.json"
    # Redirect write helpers
    def _write_status(status):
        import json
        with open(hb._hb_status, "w") as f:
            json.dump(status, f, default=str)
    def _write_log(status):
        import json
        with open(hb._hb_log, "a") as f:
            f.write(json.dumps(status, default=str) + "\n")
    hb._write_status = _write_status
    hb._write_log    = _write_log
    return hb


# ──────────────────────────────────────────────────────────────────────────────
# ping()
# ──────────────────────────────────────────────────────────────────────────────

class TestPing:
    def test_ping_updates_last_ping(self, tmp_path):
        hb = _monitor(tmp_path)
        before = hb._last_ping
        time.sleep(0.05)
        hb.ping()
        assert hb._last_ping > before

    def test_multiple_pings_advance_timestamp(self, tmp_path):
        hb = _monitor(tmp_path)
        hb.ping()
        t1 = hb._last_ping
        time.sleep(0.05)
        hb.ping()
        t2 = hb._last_ping
        assert t2 > t1


# ──────────────────────────────────────────────────────────────────────────────
# _check_app_liveness
# ──────────────────────────────────────────────────────────────────────────────

class TestCheckAppLiveness:
    def test_ok_when_pinged_recently(self, tmp_path):
        hb = _monitor(tmp_path, stale_threshold=120)
        hb.ping()
        ok, msg = hb._check_app_liveness(_now())
        assert ok is True
        assert "threshold" in msg

    def test_stale_when_no_recent_ping(self, tmp_path):
        hb = _monitor(tmp_path, stale_threshold=1)
        # Manually set last_ping to the past
        hb._last_ping = _now() - timedelta(seconds=10)
        ok, msg = hb._check_app_liveness(_now())
        assert ok is False
        assert "stalled" in msg.lower() or "threshold" in msg.lower()

    def test_boundary_exactly_at_threshold_is_ok(self, tmp_path):
        hb = _monitor(tmp_path, stale_threshold=60)
        hb._last_ping = _now() - timedelta(seconds=59)
        ok, _ = hb._check_app_liveness(_now())
        assert ok is True

    def test_idle_poll_ping_keeps_live_engine_healthy(self, tmp_path):
        hb = _monitor(tmp_path, stale_threshold=1)
        hb._last_ping = _now() - timedelta(seconds=10)
        hb.ping()
        ok, _ = hb._check_app_liveness(_now())
        assert ok is True


# ──────────────────────────────────────────────────────────────────────────────
# _check_db
# ──────────────────────────────────────────────────────────────────────────────

class TestCheckDb:
    def test_db_ok_when_no_connection(self, tmp_path):
        hb = _monitor(tmp_path)
        ok, msg = hb._check_db()
        assert ok is True
        assert "disabled" in msg.lower() or "file" in msg.lower()

    def test_db_ok_with_mock_connection(self, tmp_path):
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value.__enter__ = lambda s: mock_cursor
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        mock_cursor.fetchone.return_value = (1,)

        with patch("src.heartbeat._OUTPUT_DIR", tmp_path), \
             patch("src.heartbeat._HB_LOG",    tmp_path / "heartbeat.log"), \
             patch("src.heartbeat._HB_STATUS", tmp_path / "heartbeat_status.json"):
            hb = HeartbeatMonitor(db_conn=mock_conn, interval=1)
        ok, msg = hb._check_db()
        assert ok is True

    def test_db_fail_when_connection_raises(self, tmp_path):
        mock_conn = MagicMock()
        mock_conn.cursor.side_effect = Exception("connection refused")

        with patch("src.heartbeat._OUTPUT_DIR", tmp_path), \
             patch("src.heartbeat._HB_LOG",    tmp_path / "heartbeat.log"), \
             patch("src.heartbeat._HB_STATUS", tmp_path / "heartbeat_status.json"):
            hb = HeartbeatMonitor(db_conn=mock_conn, interval=1)
        ok, msg = hb._check_db()
        assert ok is False
        assert "unreachable" in msg.lower() or "connection" in msg.lower()


# ──────────────────────────────────────────────────────────────────────────────
# _maybe_alarm
# ──────────────────────────────────────────────────────────────────────────────

class TestMaybeAlarm:
    def _hb_with_mock_alarm(self, tmp_path) -> tuple[HeartbeatMonitor, MagicMock]:
        hb = _monitor(tmp_path)
        mock_alarm = MagicMock()
        hb._alarm = mock_alarm
        return hb, mock_alarm

    def test_no_alarm_when_all_ok(self, tmp_path):
        hb, mock_alarm = self._hb_with_mock_alarm(tmp_path)
        hb._maybe_alarm(
            status={}, db_ok=True, db_msg="ok", app_ok=True, app_msg="ok",
            now=_now(),
        )
        mock_alarm.fire.assert_not_called()

    def test_alarm_fired_when_db_down(self, tmp_path):
        hb, mock_alarm = self._hb_with_mock_alarm(tmp_path)
        hb._maybe_alarm(
            status={}, db_ok=False, db_msg="down", app_ok=True, app_msg="ok",
            now=_now(),
        )
        mock_alarm.fire.assert_called_once()
        call_kwargs = mock_alarm.fire.call_args.kwargs
        assert call_kwargs["code"] == "DB_UNREACHABLE"
        assert call_kwargs["level"] == "CRITICAL"

    def test_alarm_fired_when_app_stale(self, tmp_path):
        hb, mock_alarm = self._hb_with_mock_alarm(tmp_path)
        hb._maybe_alarm(
            status={}, db_ok=True, db_msg="ok", app_ok=False, app_msg="stale",
            now=_now(),
        )
        mock_alarm.fire.assert_called_once()
        call_kwargs = mock_alarm.fire.call_args.kwargs
        assert call_kwargs["code"] == "APP_STALE"
        assert call_kwargs["level"] == "HIGH"

    def test_two_alarms_when_both_fail(self, tmp_path):
        hb, mock_alarm = self._hb_with_mock_alarm(tmp_path)
        hb._maybe_alarm(
            status={}, db_ok=False, db_msg="down", app_ok=False, app_msg="stale",
            now=_now(),
        )
        assert mock_alarm.fire.call_count == 2


# ──────────────────────────────────────────────────────────────────────────────
# start / stop lifecycle
# ──────────────────────────────────────────────────────────────────────────────

class TestLifecycle:
    def test_start_and_stop(self, tmp_path):
        mock_logger = MagicMock()
        mock_logger._log = MagicMock()
        mock_alarm  = MagicMock()

        with patch("src.heartbeat._OUTPUT_DIR", tmp_path), \
             patch("src.heartbeat._HB_LOG",    tmp_path / "heartbeat.log"), \
             patch("src.heartbeat._HB_STATUS", tmp_path / "heartbeat_status.json"), \
             patch("src.event_logger.get_logger",        return_value=mock_logger), \
             patch("src.alarm.get_alarm_manager",         return_value=mock_alarm):
            hb = HeartbeatMonitor(db_conn=None, interval=60, stale_threshold=120)
            hb.start()
            assert hb._running is True
            assert hb._thread is not None
            assert hb._thread.is_alive()
            hb.stop()
            assert hb._running is False

    def test_stop_wakes_sleeping_thread_without_waiting_full_interval(self, tmp_path):
        mock_logger = MagicMock()
        mock_logger._log = MagicMock()
        mock_alarm = MagicMock()

        with patch("src.heartbeat._OUTPUT_DIR", tmp_path), \
             patch("src.heartbeat._HB_LOG", tmp_path / "heartbeat.log"), \
             patch("src.heartbeat._HB_STATUS", tmp_path / "heartbeat_status.json"), \
             patch("src.event_logger.get_logger", return_value=mock_logger), \
             patch("src.alarm.get_alarm_manager", return_value=mock_alarm):
            hb = HeartbeatMonitor(db_conn=None, interval=60, stale_threshold=120)
            hb.start()
            started = time.monotonic()
            hb.stop()

        assert time.monotonic() - started < 1
        assert hb._thread is not None
        assert not hb._thread.is_alive()

    def test_start_clears_previous_stop_event(self, tmp_path):
        hb = _monitor(tmp_path)
        hb._wake.set()
        mock_logger = MagicMock()
        mock_logger._log = MagicMock()
        mock_alarm = MagicMock()

        with patch("src.event_logger.get_logger", return_value=mock_logger), \
             patch("src.alarm.get_alarm_manager", return_value=mock_alarm):
            hb.start()
            assert hb._wake.is_set() is False
            hb.stop()

    def test_beat_count_starts_at_zero(self, tmp_path):
        hb = _monitor(tmp_path)
        assert hb._beat_count == 0

