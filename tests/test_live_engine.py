"""
tests/test_live_engine.py
--------------------------
Unit tests for src/live_engine.py — FileLivePoller and LiveEngine.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch, call

import pandas as pd
import pytest

from src.live_engine import FileLivePoller, LiveEngine


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

_TS = datetime(2026, 4, 22, 10, 0, 0, tzinfo=timezone.utc)


def _trade_row(trade_id: int, instrument: str = "AAPL") -> dict:
    return {
        "trade_id": trade_id,
        "inserted_at": _TS,
        "created_at": _TS,
        "instrument": instrument,
        "price": 100.0,
        "volume": 10,
        "fee": 1.0,
        "currency": "USD",
        "trader": "Alice",
        "broker": "BrokerA",
    }


def _conf_row(conf_id: int, instrument: str = "AAPL") -> dict:
    return {
        "confirmation_id": conf_id,
        "inserted_at": _TS,
        "created_at": _TS,
        "instrument": instrument,
        "price": 100.0,
        "volume": 10,
        "fee": 1.0,
        "currency": "USD",
        "trader": "Alice",
        "broker": "BrokerA",
    }


_TRADE_COLS = ["trade_id", "inserted_at", "created_at", "instrument",
               "price", "volume", "fee", "currency", "trader", "broker"]
_CONF_COLS  = ["confirmation_id", "inserted_at", "created_at", "instrument",
               "price", "volume", "fee", "currency", "trader", "broker"]


def _make_df(rows: list[dict], kind: str = "trade") -> pd.DataFrame:
    if not rows:
        cols = _TRADE_COLS if kind == "trade" else _CONF_COLS
        return pd.DataFrame(columns=cols)
    df = pd.DataFrame(rows)
    df["inserted_at"] = pd.to_datetime(df["inserted_at"], utc=True)
    df["created_at"]  = pd.to_datetime(df["created_at"],  utc=True)
    return df


# ──────────────────────────────────────────────────────────────────────────────
# FileLivePoller
# ──────────────────────────────────────────────────────────────────────────────

class TestFileLivePoller:
    def _poller(self, tmp_path: Path) -> tuple[FileLivePoller, Path, Path]:
        trades_path = tmp_path / "trades.xlsx"
        confs_path  = tmp_path / "confs.xlsx"
        trades_path.touch()
        confs_path.touch()
        poller = FileLivePoller(trades_path, confs_path)
        return poller, trades_path, confs_path

    def _patch_read(self, trades_df: pd.DataFrame, confs_df: pd.DataFrame):
        return patch("pandas.read_excel", side_effect=[trades_df, confs_df])

    def test_first_poll_returns_all_events(self, tmp_path):
        poller, tp, cp = self._poller(tmp_path)
        trades_df = _make_df([_trade_row(1)])
        confs_df  = _make_df([_conf_row(101)])

        with self._patch_read(trades_df, confs_df):
            # Force mtime change detection by setting stored mtime to 0
            poller._trades_mtime = 0.0
            poller._confs_mtime  = 0.0
            events = poller.poll()

        assert len(events) == 2
        kinds = {e["kind"] for e in events}
        assert kinds == {"trade", "confirmation"}

    def test_second_poll_no_mtime_change_returns_empty(self, tmp_path):
        poller, tp, cp = self._poller(tmp_path)
        trades_df = _make_df([_trade_row(1)])
        confs_df  = _make_df([_conf_row(101)])

        with patch("pandas.read_excel", side_effect=[trades_df, confs_df]):
            poller._trades_mtime = 0.0
            poller._confs_mtime  = 0.0
            poller.poll()  # first poll — consumes the rows

        # Second poll with no mtime change — no new data
        with patch("pandas.read_excel") as mock_read:
            events = poller.poll()
        mock_read.assert_not_called()
        assert events == []

    def test_already_seen_ids_not_re_emitted(self, tmp_path):
        poller, tp, cp = self._poller(tmp_path)
        trades_df = _make_df([_trade_row(1)])
        confs_df  = _make_df([], kind="confirmation")

        with patch("pandas.read_excel", side_effect=[trades_df, confs_df]):
            poller._trades_mtime = 0.0
            poller._confs_mtime  = 0.0
            # Simulate trade 1 already seen
            poller._seen_trades.add(1)
            events = poller.poll()
        assert not any(e["id"] == 1 for e in events)

    def test_events_sorted_confirmations_first_on_tie(self, tmp_path):
        poller, tp, cp = self._poller(tmp_path)
        trades_df = _make_df([_trade_row(1)])
        confs_df  = _make_df([_conf_row(101)])

        with self._patch_read(trades_df, confs_df):
            poller._trades_mtime = 0.0
            poller._confs_mtime  = 0.0
            events = poller.poll()

        # Both have the same inserted_at — confirmation must come first
        assert events[0]["kind"] == "confirmation"
        assert events[1]["kind"] == "trade"

    def test_new_row_detected_on_mtime_change(self, tmp_path):
        poller, tp, cp = self._poller(tmp_path)
        trades_df1 = _make_df([_trade_row(1)])
        confs_df   = _make_df([], kind="confirmation")

        # First poll
        with patch("pandas.read_excel", side_effect=[trades_df1, confs_df]):
            poller._trades_mtime = 0.0
            poller._confs_mtime  = 0.0
            first = poller.poll()

        assert len(first) == 1

        # Simulate file mtime change with an extra row
        trades_df2 = _make_df([_trade_row(1), _trade_row(2)])
        confs_df2  = _make_df([], kind="confirmation")
        with patch("pandas.read_excel", side_effect=[trades_df2, confs_df2]):
            poller._trades_mtime = 0.0  # force re-read
            second = poller.poll()

        # Only the new row (id=2) should appear
        assert len(second) == 1
        assert second[0]["id"] == 2

    def test_new_confirmation_detected_when_only_confirmation_file_changes(self, tmp_path):
        poller, tp, cp = self._poller(tmp_path)
        trades_df = _make_df([_trade_row(1)])
        confs_df1 = _make_df([], kind="confirmation")

        with patch("pandas.read_excel", side_effect=[trades_df, confs_df1]):
            poller._trades_mtime = 0.0
            poller._confs_mtime = 0.0
            poller.poll()

        confs_df2 = _make_df([_conf_row(101)], kind="confirmation")
        with patch("pandas.read_excel", return_value=confs_df2) as mock_read:
            poller._confs_mtime = 0.0
            events = poller.poll()

        mock_read.assert_called_once_with(cp)
        assert len(events) == 1
        assert events[0]["kind"] == "confirmation"
        assert events[0]["id"] == 101

    def test_row_values_are_normalized(self, tmp_path):
        poller, _, _ = self._poller(tmp_path)
        trades_df = _make_df([{
            **_trade_row(1),
            "instrument": " AAPL ",
            "price": "100.5",
            "volume": "10",
            "fee": "1.25",
            "currency": " USD ",
            "trader": " Alice ",
            "broker": " BrokerA ",
        }])
        confs_df = _make_df([], kind="confirmation")

        with patch("pandas.read_excel", side_effect=[trades_df, confs_df]):
            poller._trades_mtime = 0.0
            poller._confs_mtime = 0.0
            event = poller.poll()[0]

        assert event["instrument"] == "AAPL"
        assert event["price"] == 100.5
        assert event["volume"] == 10
        assert event["fee"] == 1.25
        assert event["currency"] == "USD"
        assert event["trader"] == "Alice"
        assert event["broker"] == "BrokerA"


# ──────────────────────────────────────────────────────────────────────────────
# LiveEngine — alarm mode management
# ──────────────────────────────────────────────────────────────────────────────

class TestLiveEngineAlarmMode:
    def _engine(self) -> tuple[LiveEngine, MagicMock, MagicMock]:
        reconciler = MagicMock()
        reporter   = MagicMock()
        heartbeat  = MagicMock()
        mock_log   = MagicMock()
        mock_log._log = MagicMock()

        engine = LiveEngine(
            reconciler=reconciler,
            reporter=reporter,
            heartbeat=heartbeat,
            poll_interval=0,
            log=mock_log,
        )
        return engine, reconciler, reporter

    def test_run_enables_live_mode(self):
        engine, _, _ = self._engine()
        mock_alarm = MagicMock()

        with patch("src.alarm.get_alarm_manager", return_value=mock_alarm):
            engine._running = False

            def _fake_poll():
                engine._running = False

            engine._poll = _fake_poll
            engine.run()

        mock_alarm.enable_live_mode.assert_called_once()

    def test_shutdown_disables_live_mode(self):
        engine, _, reporter = self._engine()
        mock_alarm = MagicMock()

        with patch("src.alarm.get_alarm_manager", return_value=mock_alarm):
            engine._shutdown()

        mock_alarm.disable_live_mode.assert_called_once()

    def test_shutdown_calls_reporter_finalize(self):
        engine, _, reporter = self._engine()
        mock_alarm = MagicMock()

        with patch("src.alarm.get_alarm_manager", return_value=mock_alarm):
            engine._shutdown()

        reporter.finalize.assert_called_once()

    def test_shutdown_disables_alarms_after_final_flush_and_finalize(self):
        engine, reconciler, reporter = self._engine()
        mock_alarm = MagicMock()
        events = []

        reconciler.flush.side_effect = lambda **_: events.append("flush")
        reporter.finalize.side_effect = lambda: events.append("finalize")
        mock_alarm.disable_live_mode.side_effect = lambda: events.append("disable")

        with patch("src.alarm.get_alarm_manager", return_value=mock_alarm):
            engine._shutdown()

        assert events == ["flush", "finalize", "disable"]


# ──────────────────────────────────────────────────────────────────────────────
# LiveEngine — polling logic
# ──────────────────────────────────────────────────────────────────────────────

class TestLiveEnginePolling:
    def _engine_with_poller(self, mock_poller=None):
        reconciler = MagicMock()
        reporter   = MagicMock()
        heartbeat  = MagicMock()
        mock_log   = MagicMock()
        mock_log._log = MagicMock()

        engine = LiveEngine(
            reconciler=reconciler,
            reporter=reporter,
            heartbeat=heartbeat,
            poll_interval=0,
            file_poller=mock_poller or MagicMock(),
            log=mock_log,
        )
        return engine, reconciler, heartbeat

    def test_poll_calls_reconciler_for_each_event(self):
        mock_poller = MagicMock()
        mock_poller.poll.return_value = [
            {"kind": "trade", "id": 1, "inserted_at": _TS},
            {"kind": "confirmation", "id": 101, "inserted_at": _TS},
        ]
        engine, reconciler, hb = self._engine_with_poller(mock_poller)
        engine._poll()
        assert reconciler.process.call_count == 2

    def test_poll_calls_hb_ping_for_each_event(self):
        mock_poller = MagicMock()
        mock_poller.poll.return_value = [
            {"kind": "trade", "id": 1, "inserted_at": _TS},
        ]
        engine, _, hb = self._engine_with_poller(mock_poller)
        engine._poll()
        hb.ping.assert_called_once()

    def test_poll_no_events_skips_flush(self):
        mock_poller = MagicMock()
        mock_poller.poll.return_value = []
        engine, reconciler, _ = self._engine_with_poller(mock_poller)
        engine._poll()
        reconciler.flush.assert_not_called()
        reconciler.sweep.assert_called_once()

    def test_poll_with_events_calls_sweep_not_flush(self):
        mock_poller = MagicMock()
        mock_poller.poll.return_value = [
            {"kind": "trade", "id": 1, "inserted_at": _TS},
        ]
        engine, reconciler, _ = self._engine_with_poller(mock_poller)
        engine._poll()
        reconciler.sweep.assert_called_once()
        reconciler.flush.assert_not_called()

    def test_poll_no_events_still_pings_heartbeat(self):
        mock_poller = MagicMock()
        mock_poller.poll.return_value = []
        engine, _, hb = self._engine_with_poller(mock_poller)
        engine._poll()
        hb.ping.assert_called_once()

    def test_pending_records_survive_across_polls(self):
        first_poll = [{"kind": "trade", "id": 1, "inserted_at": _TS}]
        second_poll = [{"kind": "confirmation", "id": 101, "inserted_at": _TS}]
        mock_poller = MagicMock()
        mock_poller.poll.side_effect = [first_poll, second_poll]

        engine, reconciler, _ = self._engine_with_poller(mock_poller)
        engine._poll()
        reconciler.flush.assert_not_called()

        engine._poll()

        assert reconciler.process.call_args_list == [call(first_poll[0]), call(second_poll[0])]
        reconciler.flush.assert_not_called()

    def test_total_events_incremented(self):
        mock_poller = MagicMock()
        mock_poller.poll.return_value = [
            {"kind": "trade", "id": 1, "inserted_at": _TS},
            {"kind": "trade", "id": 2, "inserted_at": _TS},
        ]
        engine, _, _ = self._engine_with_poller(mock_poller)
        engine._poll()
        assert engine._total_events == 2

    def test_poll_error_fires_alarm(self):
        """When _poll() raises, run() should call alarms.fire() with POLL_ERROR."""
        mock_poller = MagicMock()
        engine, _, _ = self._engine_with_poller(mock_poller)

        mock_alarm = MagicMock()
        fired_codes = []

        def _capturing_fire(**kw):
            fired_codes.append(kw.get("code"))
            engine._running = False  # stop loop after first alarm

        mock_alarm.fire.side_effect = _capturing_fire
        mock_alarm.enable_live_mode = MagicMock()

        # Make _poll_files raise so the loop catches it and fires an alarm
        engine._file_poller.poll.side_effect = RuntimeError("file locked")

        with patch("src.alarm.get_alarm_manager", return_value=mock_alarm):
            engine.run()

        assert "POLL_ERROR" in fired_codes

    def test_checkpoint_advances_to_latest_inserted_at(self):
        from datetime import timedelta
        ts2 = _TS + timedelta(minutes=5)
        mock_poller = MagicMock()
        mock_poller.poll.return_value = [
            {"kind": "trade", "id": 1, "inserted_at": _TS},
            {"kind": "confirmation", "id": 2, "inserted_at": ts2},
        ]
        engine, _, _ = self._engine_with_poller(mock_poller)
        engine._poll()
        assert engine._checkpoint == (ts2, -1, 2)

    def test_checkpoint_uses_sort_order_and_id_on_same_timestamp(self):
        mock_poller = MagicMock()
        mock_poller.poll.return_value = [
            {"kind": "confirmation", "id": 101, "inserted_at": _TS},
            {"kind": "trade", "id": 1, "inserted_at": _TS},
            {"kind": "trade", "id": 2, "inserted_at": _TS},
        ]
        engine, _, _ = self._engine_with_poller(mock_poller)
        engine._poll()
        assert engine._checkpoint == (_TS, 0, 2)

    def test_checkpoint_does_not_move_backwards_for_out_of_order_batch(self):
        from datetime import timedelta
        ts2 = _TS + timedelta(minutes=5)
        mock_poller = MagicMock()
        mock_poller.poll.return_value = [
            {"kind": "trade", "id": 1, "inserted_at": ts2},
            {"kind": "confirmation", "id": 101, "inserted_at": _TS},
        ]
        engine, _, _ = self._engine_with_poller(mock_poller)
        engine._poll()
        assert engine._checkpoint == (ts2, 0, 1)

    def test_db_poll_uses_composite_checkpoint(self):
        mock_log = MagicMock()
        mock_log._log = MagicMock()
        conn = MagicMock()
        engine = LiveEngine(
            reconciler=MagicMock(),
            reporter=MagicMock(),
            heartbeat=MagicMock(),
            db_conn=conn,
            log=mock_log,
        )
        engine._checkpoint = (_TS, -1, 101)

        with patch("src.db.poll_new_events", return_value=[]) as mock_poll:
            engine._poll_db()

        mock_poll.assert_called_once_with(conn, since=(_TS, -1, 101))

    def test_db_poll_reconnects_and_retries_once(self):
        mock_log = MagicMock()
        mock_log._log = MagicMock()
        old_conn = MagicMock()
        new_conn = MagicMock()
        heartbeat = MagicMock()
        persister = MagicMock()

        engine = LiveEngine(
            reconciler=MagicMock(),
            reporter=MagicMock(),
            heartbeat=heartbeat,
            db_conn=old_conn,
            result_persister=persister,
            log=mock_log,
        )
        engine._checkpoint = (_TS, -1, 101)

        with patch("src.db.poll_new_events", side_effect=[RuntimeError("db down"), []]) as mock_poll, \
             patch("src.db.get_connection", return_value=new_conn):
            result = engine._poll_db()

        assert result == []
        assert engine._conn is new_conn
        old_conn.close.assert_called_once()
        persister.set_connection.assert_called_once_with(new_conn)
        heartbeat.set_connection.assert_called_once_with(new_conn)
        assert mock_poll.call_args_list == [
            call(old_conn, since=(_TS, -1, 101)),
            call(new_conn, since=(_TS, -1, 101)),
        ]

    def test_result_flush_reconnects_and_retries_once(self):
        mock_log = MagicMock()
        mock_log._log = MagicMock()
        old_conn = MagicMock()
        new_conn = MagicMock()
        heartbeat = MagicMock()
        persister = MagicMock()
        persister.flush.side_effect = [RuntimeError("db down"), 2]

        engine = LiveEngine(
            reconciler=MagicMock(),
            reporter=MagicMock(),
            heartbeat=heartbeat,
            db_conn=old_conn,
            result_persister=persister,
            log=mock_log,
        )

        with patch("src.db.get_connection", return_value=new_conn):
            saved = engine._flush_results_with_retry(context="live poll")

        assert saved == 2
        assert persister.flush.call_count == 2
        old_conn.close.assert_called_once()
        persister.set_connection.assert_called_once_with(new_conn)
        heartbeat.set_connection.assert_called_once_with(new_conn)
        assert engine._conn is new_conn


# ──────────────────────────────────────────────────────────────────────────────
# LiveEngine — stop()
# ──────────────────────────────────────────────────────────────────────────────

class TestLiveEngineStop:
    def test_stop_sets_running_false(self):
        mock_log = MagicMock()
        mock_log._log = MagicMock()
        engine = LiveEngine(
            reconciler=MagicMock(),
            reporter=MagicMock(),
            heartbeat=MagicMock(),
            log=mock_log,
        )
        engine._running = True
        engine.stop()
        assert engine._running is False

    def test_shutdown_flushes_reconciler_before_reporter_finalize(self):
        mock_log = MagicMock()
        mock_log._log = MagicMock()
        reconciler = MagicMock()
        reporter = MagicMock()
        engine = LiveEngine(
            reconciler=reconciler,
            reporter=reporter,
            heartbeat=MagicMock(),
            log=mock_log,
        )

        mock_alarm = MagicMock()
        with patch("src.alarm.get_alarm_manager", return_value=mock_alarm):
            engine._shutdown()

        reconciler.flush.assert_called_once()
        reporter.finalize.assert_called_once()
