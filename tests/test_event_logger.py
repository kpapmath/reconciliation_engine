"""
tests/test_event_logger.py
---------------------------
Unit tests for src/event_logger.py — EventLogger structured logging.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch, call

import pytest

from src.event_logger import EventLogger, _event_summary, _json_event


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

_TS = datetime(2026, 4, 22, 10, 0, 0, tzinfo=timezone.utc)


def _make_logger() -> tuple[EventLogger, MagicMock]:
    """Return an EventLogger with its inner _log replaced by a MagicMock."""
    with patch("src.event_logger._build_logger") as mock_build:
        mock_inner = MagicMock(spec=logging.Logger)
        mock_build.return_value = mock_inner
        el = EventLogger()
    return el, mock_inner


def _trade_event(**kw) -> dict:
    base = dict(
        kind="trade", id=1, inserted_at=_TS, created_at=_TS,
        instrument="AAPL", price=100.0, volume=50,
        fee=1.0, currency="USD", trader="Alice", broker="BrokerA",
    )
    base.update(kw)
    return base


def _conf_event(**kw) -> dict:
    base = dict(
        kind="confirmation", id=101, inserted_at=_TS, created_at=_TS,
        instrument="AAPL", price=100.0, volume=50,
        fee=1.0, currency="USD", trader="Alice", broker="BrokerA",
    )
    base.update(kw)
    return base


# ──────────────────────────────────────────────────────────────────────────────
# Module-level helpers
# ──────────────────────────────────────────────────────────────────────────────

class TestEventSummary:
    def test_contains_id(self):
        e = _trade_event()
        summary = _event_summary(e)
        assert "id=1" in summary

    def test_contains_instrument(self):
        e = _trade_event()
        assert "instrument=AAPL" in _event_summary(e)

    def test_contains_price(self):
        e = _trade_event()
        assert "price=100.0" in _event_summary(e)


class TestJsonEvent:
    def test_json_line_starts_with_json_prefix(self):
        line = _json_event("TRADE_INGESTED", {"trade_id": 1})
        assert line.startswith("  JSON=")

    def test_json_line_contains_category(self):
        line = _json_event("CONF_INGESTED", {"confirmation_id": 99})
        assert "CONF_INGESTED" in line

    def test_json_line_contains_payload_keys(self):
        line = _json_event("TEST", {"foo": "bar"})
        assert "foo" in line


# ──────────────────────────────────────────────────────────────────────────────
# Ingestion events
# ──────────────────────────────────────────────────────────────────────────────

class TestIngestionEvents:
    def test_trade_ingested_logs_info(self):
        el, mock_log = _make_logger()
        el.trade_ingested(_trade_event())
        mock_log.info.assert_called_once()
        msg = mock_log.info.call_args.args[0]
        assert "[TRADE_INGESTED]" in msg

    def test_trade_ingested_logs_debug_json(self):
        el, mock_log = _make_logger()
        el.trade_ingested(_trade_event())
        mock_log.debug.assert_called_once()
        debug_msg = mock_log.debug.call_args.args[0]
        assert "TRADE_INGESTED" in debug_msg

    def test_conf_ingested_logs_info(self):
        el, mock_log = _make_logger()
        el.conf_ingested(_conf_event())
        mock_log.info.assert_called_once()
        msg = mock_log.info.call_args.args[0]
        assert "[CONF_INGESTED]" in msg

    def test_trade_duplicate_economics_logs_warning(self):
        el, mock_log = _make_logger()
        trade = _trade_event(id=2)
        duplicate = _trade_event(id=1)
        el.trade_duplicate_economics(trade, [duplicate], _TS)
        mock_log.warning.assert_called_once()
        assert "[TRADE_DUPLICATE_ECONOMICS]" in mock_log.warning.call_args.args[0]


# ──────────────────────────────────────────────────────────────────────────────
# Reconciliation result events
# ──────────────────────────────────────────────────────────────────────────────

class TestReconEvents:
    def test_trade_processed_logs_info(self):
        el, mock_log = _make_logger()
        el.trade_processed(_trade_event(), _conf_event(), _TS)
        mock_log.info.assert_called_once()
        assert "[RECON_PROCESSED]" in mock_log.info.call_args.args[0]

    def test_trade_sla_breach_logs_warning(self):
        el, mock_log = _make_logger()
        el.trade_sla_breach(_trade_event(), _TS, "timeout reason")
        mock_log.warning.assert_called_once()
        assert "[RECON_SLA_BREACH]" in mock_log.warning.call_args.args[0]

    def test_conf_sla_breach_logs_warning(self):
        el, mock_log = _make_logger()
        el.conf_sla_breach(_conf_event(), _TS, "timeout reason")
        mock_log.warning.assert_called_once()
        assert "[RECON_SLA_BREACH_CONF]" in mock_log.warning.call_args.args[0]

    def test_trade_ambiguous_logs_warning(self):
        el, mock_log = _make_logger()
        el.trade_ambiguous(_trade_event(), "trade", _TS, "two candidates")
        mock_log.warning.assert_called_once()
        assert "[RECON_AMBIGUOUS]" in mock_log.warning.call_args.args[0]

    def test_trade_unmatched_logs_error(self):
        el, mock_log = _make_logger()
        el.trade_unmatched(_trade_event(), _TS, "no match found")
        mock_log.error.assert_called_once()
        assert "[RECON_UNMATCHED]" in mock_log.error.call_args.args[0]

    def test_conf_orphan_logs_error(self):
        el, mock_log = _make_logger()
        el.conf_orphan(_conf_event(), _TS, "no trade found")
        mock_log.error.assert_called_once()
        assert "[RECON_ORPHAN_CONF]" in mock_log.error.call_args.args[0]

    def test_post_processed_update_logs_error(self):
        el, mock_log = _make_logger()
        el.post_processed_update(_trade_event(), _TS, "already processed")
        mock_log.error.assert_called_once()
        assert "[RECON_POST_PROCESSED_UPDATE]" in mock_log.error.call_args.args[0]

# ──────────────────────────────────────────────────────────────────────────────
# Engine lifecycle events
# ──────────────────────────────────────────────────────────────────────────────

class TestLifecycleEvents:
    def test_engine_start_logs_info(self):
        el, mock_log = _make_logger()
        el.engine_start(Path("trades.xlsx"), Path("confs.xlsx"))
        mock_log.info.assert_called_once()
        assert "[ENGINE_START]" in mock_log.info.call_args.args[0]

    def test_engine_stop_logs_info(self):
        el, mock_log = _make_logger()
        el.engine_stop(total_events=100)
        mock_log.info.assert_called_once()
        assert "[ENGINE_STOP]" in mock_log.info.call_args.args[0]

    def test_engine_restart_logs_warning(self):
        el, mock_log = _make_logger()
        mock_alarm = MagicMock()
        with patch("src.alarm.get_alarm_manager", return_value=mock_alarm):
            el.engine_restart("log detected")
        mock_log.warning.assert_called_once()
        assert "[ENGINE_RESTART]" in mock_log.warning.call_args.args[0]

    def test_engine_restart_calls_alarm(self):
        el, _ = _make_logger()
        mock_alarm = MagicMock()
        with patch("src.alarm.get_alarm_manager", return_value=mock_alarm):
            el.engine_restart("log detected")
        mock_alarm.system_restart.assert_called_once_with("log detected")

    def test_engine_interrupt_logs_warning(self):
        el, mock_log = _make_logger()
        mock_alarm = MagicMock()
        with patch("src.alarm.get_alarm_manager", return_value=mock_alarm):
            el.engine_interrupt()
        mock_log.warning.assert_called_once()
        assert "[ENGINE_INTERRUPT]" in mock_log.warning.call_args.args[0]

    def test_engine_terminate_logs_warning(self):
        el, mock_log = _make_logger()
        mock_alarm = MagicMock()
        with patch("src.alarm.get_alarm_manager", return_value=mock_alarm):
            el.engine_terminate()
        mock_log.warning.assert_called_once()
        assert "[ENGINE_TERMINATE]" in mock_log.warning.call_args.args[0]

    def test_engine_crash_logs_critical(self):
        el, mock_log = _make_logger()
        mock_alarm = MagicMock()
        with patch("src.alarm.get_alarm_manager", return_value=mock_alarm):
            el.engine_crash(RuntimeError("boom"))
        mock_log.critical.assert_called_once()
        assert "[ENGINE_CRASH]" in mock_log.critical.call_args.args[0]

    def test_engine_crash_calls_alarm(self):
        el, _ = _make_logger()
        mock_alarm = MagicMock()
        exc = RuntimeError("test crash")
        with patch("src.alarm.get_alarm_manager", return_value=mock_alarm):
            el.engine_crash(exc)
        mock_alarm.system_crash.assert_called_once_with(exc)
