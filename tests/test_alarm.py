"""
tests/test_alarm.py
-------------------
Unit tests for src/alarm.py — AlarmManager and notifier stubs.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.alarm import AlarmManager, SlackNotifier, PagerDutyNotifier, EmailNotifier


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

def _manager(tmp_path: Path) -> AlarmManager:
    """Return a fresh AlarmManager whose output is redirected to tmp_path."""
    with patch("src.alarm._OUTPUT_DIR", tmp_path), \
         patch("src.alarm._ALARM_LOG", tmp_path / "alarms.log"):
        mgr = AlarmManager()
    # Patch instance's log path directly so _log() writes to tmp_path
    mgr._alarm_log = tmp_path / "alarms.log"
    # Monkey-patch _log to use our temp file
    def _patched_log(alarm):
        line = json.dumps(alarm, default=str) + "\n"
        with open(mgr._alarm_log, "a", encoding="utf-8") as f:
            f.write(line)
    mgr._log = _patched_log
    return mgr


# ──────────────────────────────────────────────────────────────────────────────
# Live-mode gate
# ──────────────────────────────────────────────────────────────────────────────

class TestLiveMode:
    def test_fire_returns_empty_dict_when_offline(self, tmp_path):
        mgr = _manager(tmp_path)
        result = mgr.fire(level="HIGH", category="TEST", code="X", message="hello")
        assert result == {}, "fire() must be a no-op when live mode is disabled"

    def test_alarm_count_not_incremented_when_offline(self, tmp_path):
        mgr = _manager(tmp_path)
        mgr.fire(level="HIGH", category="TEST", code="X", message="hello")
        assert mgr._alarm_count == 0

    def test_fire_returns_alarm_dict_when_live(self, tmp_path):
        mgr = _manager(tmp_path)
        mgr.enable_live_mode()
        result = mgr.fire(level="HIGH", category="TEST", code="PING", message="live!")
        assert result["code"] == "PING"
        assert result["level"] == "HIGH"
        assert result["alarm_id"] == "ALARM-0001"

    def test_alarm_count_increments_in_live_mode(self, tmp_path):
        mgr = _manager(tmp_path)
        mgr.enable_live_mode()
        mgr.fire(level="LOW", category="SYSTEM", code="A", message="a")
        mgr.fire(level="LOW", category="SYSTEM", code="B", message="b")
        assert mgr._alarm_count == 2

    def test_disable_live_mode_stops_firing(self, tmp_path):
        mgr = _manager(tmp_path)
        mgr.enable_live_mode()
        mgr.fire(level="LOW", category="SYSTEM", code="A", message="a")
        mgr.disable_live_mode()
        result = mgr.fire(level="HIGH", category="TEST", code="X", message="nope")
        assert result == {}
        assert mgr._alarm_count == 1  # only the first fire counted

    def test_enable_live_mode_flag(self, tmp_path):
        mgr = _manager(tmp_path)
        assert mgr._live_mode is False
        mgr.enable_live_mode()
        assert mgr._live_mode is True
        mgr.disable_live_mode()
        assert mgr._live_mode is False


# ──────────────────────────────────────────────────────────────────────────────
# fire() payload structure
# ──────────────────────────────────────────────────────────────────────────────

class TestFirePayload:
    def _live_manager(self, tmp_path):
        mgr = _manager(tmp_path)
        mgr.enable_live_mode()
        return mgr

    def test_alarm_has_required_keys(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        alarm = mgr.fire(level="MEDIUM", category="RECONCILIATION",
                         code="TEST_CODE", message="test message",
                         payload={"k": "v"})
        for key in ("alarm_id", "fired_at", "level", "category", "code",
                    "message", "payload"):
            assert key in alarm

    def test_payload_defaults_to_empty_dict(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        alarm = mgr.fire(level="LOW", category="SYSTEM", code="X", message="m")
        assert alarm["payload"] == {}

    def test_custom_payload_preserved(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        alarm = mgr.fire(level="LOW", category="SYSTEM", code="X", message="m",
                         payload={"trade_id": 42})
        assert alarm["payload"]["trade_id"] == 42

    def test_alarm_ids_are_sequential(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        a1 = mgr.fire(level="LOW", category="SYSTEM", code="A", message="a")
        a2 = mgr.fire(level="LOW", category="SYSTEM", code="B", message="b")
        assert a1["alarm_id"] == "ALARM-0001"
        assert a2["alarm_id"] == "ALARM-0002"


# ──────────────────────────────────────────────────────────────────────────────
# Reconciliation helper methods
# ──────────────────────────────────────────────────────────────────────────────

class TestReconHelpers:
    def _live_manager(self, tmp_path):
        mgr = _manager(tmp_path)
        mgr.enable_live_mode()
        return mgr

    def test_recon_sla_breach(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        mgr.recon_sla_breach(1001, "TESLA", "Alice", "BrokerA", "timeout")
        assert mgr._alarm_count == 1

    def test_recon_sla_breach_conf(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        mgr.recon_sla_breach_conf(2002, "APPLE", "Bob", "BrokerB", "timeout")
        assert mgr._alarm_count == 1

    def test_recon_ambiguous(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        mgr.recon_ambiguous(3003, "trade", "MSFT", "two candidates")
        assert mgr._alarm_count == 1

    def test_recon_unmatched(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        mgr.recon_unmatched(4004, "NVDA", "Carol", "BrokerC", "end-of-stream")
        assert mgr._alarm_count == 1

    def test_recon_orphan_conf(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        mgr.recon_orphan_conf(5005, "AMZN", "Dave", "BrokerD", "no trade found")
        assert mgr._alarm_count == 1

    def test_recon_post_processed_update(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        mgr.recon_post_processed_update(6006, "trade", "AMZN", "Dave", "BrokerD", "already processed")
        assert mgr._alarm_count == 1

    def test_recon_sla_breach_level_is_high(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        alarm = mgr.fire.__wrapped__ if hasattr(mgr.fire, "__wrapped__") else None
        # Check via direct fire inspection
        calls = []
        original_fire = mgr.fire
        def capturing_fire(**kw):
            calls.append(kw)
            return original_fire(**kw)
        mgr.fire = capturing_fire
        mgr.recon_sla_breach(1, "X", "T", "B", "r")
        assert calls[0]["level"] == "HIGH"
        assert calls[0]["code"] == "SLA_BREACH"

    def test_recon_sla_breach_conf_level_is_medium(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        calls = []
        original_fire = mgr.fire
        def capturing_fire(**kw):
            calls.append(kw)
            return original_fire(**kw)
        mgr.fire = capturing_fire
        mgr.recon_sla_breach_conf(1, "X", "T", "B", "r")
        assert calls[0]["level"] == "MEDIUM"
        assert calls[0]["code"] == "SLA_BREACH_CONF"

    def test_recon_post_processed_update_level_is_high(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        calls = []
        original_fire = mgr.fire
        def capturing_fire(**kw):
            calls.append(kw)
            return original_fire(**kw)
        mgr.fire = capturing_fire
        mgr.recon_post_processed_update(1, "trade", "X", "T", "B", "r")
        assert calls[0]["level"] == "HIGH"
        assert calls[0]["code"] == "POST_PROCESSED_UPDATE"

    def test_helpers_are_noop_in_offline_mode(self, tmp_path):
        mgr = _manager(tmp_path)  # live mode off
        mgr.recon_sla_breach(1, "X", "T", "B", "r")
        mgr.recon_unmatched(2, "Y", "T", "B", "r")
        mgr.recon_post_processed_update(3, "trade", "Z", "T", "B", "r")
        assert mgr._alarm_count == 0


# ──────────────────────────────────────────────────────────────────────────────
# System helper methods
# ──────────────────────────────────────────────────────────────────────────────

class TestSystemHelpers:
    def _live_manager(self, tmp_path):
        mgr = _manager(tmp_path)
        mgr.enable_live_mode()
        return mgr

    def test_system_restart(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        mgr.system_restart("log file detected")
        assert mgr._alarm_count == 1

    def test_system_interrupt(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        mgr.system_interrupt()
        assert mgr._alarm_count == 1

    def test_system_terminate(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        mgr.system_terminate()
        assert mgr._alarm_count == 1

    def test_system_crash(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        mgr.system_crash(RuntimeError("boom"))
        assert mgr._alarm_count == 1

    def test_system_crash_level_is_critical(self, tmp_path):
        mgr = self._live_manager(tmp_path)
        calls = []
        original_fire = mgr.fire
        def capturing_fire(**kw):
            calls.append(kw)
            return original_fire(**kw)
        mgr.fire = capturing_fire
        mgr.system_crash(ValueError("oops"))
        assert calls[0]["level"] == "CRITICAL"
        assert calls[0]["code"] == "ENGINE_CRASH"


# ──────────────────────────────────────────────────────────────────────────────
# Notifiers
# ──────────────────────────────────────────────────────────────────────────────

class TestNotifiers:
    def _dummy_alarm(self):
        return {
            "alarm_id": "ALARM-0001",
            "fired_at": "2026-04-22T10:00:00",
            "level": "HIGH",
            "category": "TEST",
            "code": "PING",
            "message": "test",
            "payload": {},
        }

    def test_slack_skips_when_no_webhook(self, monkeypatch):
        monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
        notifier = SlackNotifier()
        # Should not raise
        notifier.send(self._dummy_alarm())

    def test_pagerduty_skips_when_no_key(self, monkeypatch):
        monkeypatch.delenv("PAGERDUTY_ROUTING_KEY", raising=False)
        notifier = PagerDutyNotifier()
        notifier.send(self._dummy_alarm())

    def test_email_skips_when_no_to(self, monkeypatch):
        monkeypatch.delenv("ALERT_EMAIL_TO", raising=False)
        notifier = EmailNotifier()
        notifier.send(self._dummy_alarm())

    def test_notifier_failure_does_not_crash_fire(self, tmp_path, capsys):
        mgr = _manager(tmp_path)
        mgr.enable_live_mode()
        bad_notifier = MagicMock()
        bad_notifier.name = "bad"
        bad_notifier.send.side_effect = RuntimeError("network down")
        mgr._notifiers = [bad_notifier]
        # Should not raise
        mgr.fire(level="LOW", category="SYSTEM", code="X", message="m")
        captured = capsys.readouterr()
        assert "Notifier 'bad' failed" in captured.out
