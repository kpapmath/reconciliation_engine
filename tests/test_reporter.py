"""
tests/test_reporter.py
-----------------------
Unit tests for src/reporter.py — Reporter formatting and output.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.reporter import Reporter, _fmt_ts


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────

_TS = datetime(2026, 4, 22, 10, 0, 0, tzinfo=timezone.utc)


def _make_reporter(tmp_path: Path) -> Reporter:
    """Return a Reporter whose output files go to tmp_path."""
    with patch("src.reporter.OUTPUT_DIR", tmp_path), \
         patch("src.reporter.get_logger", return_value=MagicMock()), \
         patch("src.reporter.get_alarm_manager", return_value=MagicMock()):
        r = Reporter()
    r._log_path  = tmp_path / "run.log"
    r._json_path = tmp_path / "results.json"
    return r


def _make_reporter_for_period(tmp_path: Path, report_start=None, report_end=None) -> Reporter:
    with patch("src.reporter.OUTPUT_DIR", tmp_path), \
         patch("src.reporter.get_logger", return_value=MagicMock()), \
         patch("src.reporter.get_alarm_manager", return_value=MagicMock()):
        r = Reporter(report_start=report_start, report_end=report_end)
    r._log_path = tmp_path / "run.log"
    r._json_path = tmp_path / "results.json"
    r._final_summary_path = tmp_path / "final_summary.json"
    return r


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


def _result(status: str, trade=None, conf=None, reason: str = "") -> dict:
    return {
        "status": status,
        "trade_id": trade["id"] if trade else None,
        "confirmation_id": conf["id"] if conf else None,
        "trade_event": trade,
        "conf_event": conf,
        "triggered_at": _TS,
        "reason": reason,
    }


def _result_at(status: str, triggered_at, trade=None, conf=None, reason: str = "") -> dict:
    result = _result(status, trade=trade, conf=conf, reason=reason)
    result["triggered_at"] = triggered_at
    return result


# ──────────────────────────────────────────────────────────────────────────────
# _fmt_ts helper
# ──────────────────────────────────────────────────────────────────────────────

class TestFmtTs:
    def test_formats_datetime(self):
        assert _fmt_ts(_TS) == "2026-04-22 10:00:00"

    def test_returns_na_for_none(self):
        assert _fmt_ts(None) == "N/A"

    def test_returns_str_for_string_input(self):
        assert _fmt_ts("some string") == "some string"


# ──────────────────────────────────────────────────────────────────────────────
# handle_result — status routing
# ──────────────────────────────────────────────────────────────────────────────

class TestHandleResult:
    def test_processed_is_recorded(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("PROCESSED", trade=_trade_event(), conf=_conf_event()))
        assert len(r._records) == 1
        assert r._records[0]["status"] == "PROCESSED"

    def test_sla_breach_is_recorded(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("SLA_BREACH", trade=_trade_event()))
        assert r._records[0]["status"] == "SLA_BREACH"

    def test_sla_breach_confirmation_is_recorded(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("SLA_BREACH_CONFIRMATION", conf=_conf_event()))
        assert r._records[0]["status"] == "SLA_BREACH_CONFIRMATION"

    def test_ambiguous_trade_is_recorded(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("AMBIGUOUS", trade=_trade_event()))
        assert r._records[0]["status"] == "AMBIGUOUS"

    def test_ambiguous_conf_is_recorded(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("AMBIGUOUS", conf=_conf_event()))
        assert r._records[0]["status"] == "AMBIGUOUS"

    def test_unmatched_is_recorded(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("UNMATCHED", trade=_trade_event()))
        assert r._records[0]["status"] == "UNMATCHED"

    def test_orphan_conf_is_recorded(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("UNCONFIRMED_CONFIRMATION", conf=_conf_event()))
        assert r._records[0]["status"] == "UNCONFIRMED_CONFIRMATION"

    def test_post_processed_update_is_recorded(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(
            _result(
                "POST_PROCESSED_UPDATE",
                trade=_trade_event(),
                reason="already processed",
            )
        )
        assert r._records[0]["status"] == "POST_PROCESSED_UPDATE"
        r._alarms.recon_post_processed_update.assert_called_once()

    def test_multiple_results_accumulated(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("PROCESSED", trade=_trade_event(), conf=_conf_event()))
        r.handle_result(_result("SLA_BREACH", trade=_trade_event(id=2)))
        assert len(r._records) == 2

# ──────────────────────────────────────────────────────────────────────────────
# finalize() — file output
# ──────────────────────────────────────────────────────────────────────────────

class TestFinalize:
    def test_run_log_written(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("PROCESSED", trade=_trade_event(), conf=_conf_event()))
        r.finalize()
        assert r._log_path.exists()

    def test_results_json_written(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("PROCESSED", trade=_trade_event(), conf=_conf_event()))
        r.finalize()
        assert r._json_path.exists()

    def test_results_json_valid_structure(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("PROCESSED", trade=_trade_event(), conf=_conf_event()))
        r.finalize()
        data = json.loads(r._json_path.read_text())
        assert "total" in data
        assert "results" in data
        assert data["total"] == 1
        assert data["results"][0]["status"] == "PROCESSED"

    def test_finalize_empty_run(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.finalize()
        data = json.loads(r._json_path.read_text())
        assert data["total"] == 0
        assert data["results"] == []

    def test_final_summary_json_written(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("PROCESSED", trade=_trade_event(), conf=_conf_event()))
        r.finalize()
        assert r._final_summary_path.exists()


# ──────────────────────────────────────────────────────────────────────────────
# _build_summary
# ──────────────────────────────────────────────────────────────────────────────

class TestBuildSummary:
    def test_summary_counts(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("PROCESSED", trade=_trade_event(), conf=_conf_event()))
        r.handle_result(_result("SLA_BREACH", trade=_trade_event(id=2)))
        r.handle_result(_result("AMBIGUOUS", trade=_trade_event(id=3)))
        r.handle_result(_result("POST_PROCESSED_UPDATE", trade=_trade_event(id=4)))
        summary = r._build_summary()
        assert "PROCESSED             : 1" in summary
        assert "SLA_BREACH (trades)   : 1" in summary
        assert "AMBIGUOUS             : 1" in summary
        assert "POST_PROCESSED updates: 1" in summary

    def test_summary_zero_counts_shown(self, tmp_path):
        r = _make_reporter(tmp_path)
        summary = r._build_summary()
        assert "Total results emitted : 0" in summary


# ──────────────────────────────────────────────────────────────────────────────
# _build_final_summary
# ──────────────────────────────────────────────────────────────────────────────

class TestBuildFinalSummary:
    def test_final_summary_uses_latest_status_per_entity(self, tmp_path):
        r = _make_reporter(tmp_path)
        trade = _trade_event(id=1)
        conf = _conf_event(id=101)
        r.handle_result(_result_at("SLA_BREACH", _TS, trade=trade))
        r.handle_result(
            _result_at(
                "PROCESSED",
                datetime(2026, 4, 22, 11, 0, tzinfo=timezone.utc),
                trade=trade,
                conf=conf,
            )
        )

        summary = r._build_final_summary()

        trade_row = next(e for e in summary["final_results"]
                         if e["entity_type"] == "trade" and e["entity_id"] == 1)
        assert trade_row["final_status"] == "PROCESSED"
        assert trade_row["status_changes"] == 1
        assert summary["status_changes"]["entities_with_changes"] == 1
        assert summary["status_changes"]["trades_with_changes"] == 1
        assert summary["status_changes"]["trades"][0]["entity_id"] == 1

    def test_period_filter_limits_considered_results(self, tmp_path):
        r = _make_reporter_for_period(
            tmp_path,
            report_start="2026-04-22T10:30:00",
            report_end="2026-04-22T11:30:00",
        )
        r.handle_result(_result_at("UNMATCHED", _TS, trade=_trade_event(id=1)))
        r.handle_result(
            _result_at(
                "PROCESSED",
                datetime(2026, 4, 22, 11, 0, tzinfo=timezone.utc),
                trade=_trade_event(id=2),
                conf=_conf_event(id=102),
            )
        )

        summary = r._build_final_summary()

        assert summary["audit_results_considered"] == 1
        assert {e["entity_id"] for e in summary["final_results"]} == {2, 102}

    def test_processed_is_terminal_in_final_summary(self, tmp_path):
        r = _make_reporter(tmp_path)
        trade = _trade_event(id=1)
        conf = _conf_event(id=101)
        r.handle_result(_result_at("PROCESSED", _TS, trade=trade, conf=conf))
        r.handle_result(
            _result_at(
                "POST_PROCESSED_UPDATE",
                datetime(2026, 4, 22, 12, 30, tzinfo=timezone.utc),
                trade=trade,
            )
        )

        summary = r._build_final_summary()

        trade_row = next(e for e in summary["final_results"]
                         if e["entity_type"] == "trade" and e["entity_id"] == 1)
        assert trade_row["final_status"] == "PROCESSED"
        assert trade_row["status_changes"] == 0
        assert [h["status"] for h in trade_row["history"]] == ["PROCESSED"]
        assert summary["status_changes"]["entities_with_changes"] == 0

    def test_sla_can_still_update_to_terminal_processed(self, tmp_path):
        r = _make_reporter(tmp_path)
        trade = _trade_event(id=1)
        conf = _conf_event(id=101)
        r.handle_result(_result_at("SLA_BREACH", _TS, trade=trade))
        r.handle_result(
            _result_at(
                "PROCESSED",
                datetime(2026, 4, 22, 11, 0, tzinfo=timezone.utc),
                trade=trade,
                conf=conf,
            )
        )
        r.handle_result(
            _result_at(
                "UNMATCHED",
                datetime(2026, 4, 22, 12, 0, tzinfo=timezone.utc),
                trade=trade,
            )
        )

        summary = r._build_final_summary()

        trade_row = next(e for e in summary["final_results"]
                         if e["entity_type"] == "trade" and e["entity_id"] == 1)
        assert trade_row["final_status"] == "PROCESSED"
        assert trade_row["status_changes"] == 1
        assert [h["status"] for h in trade_row["history"]] == ["SLA_BREACH", "PROCESSED"]

    def test_finalize_writes_final_summary_payload(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("SLA_BREACH", trade=_trade_event(id=1)))
        r.handle_result(_result("PROCESSED", trade=_trade_event(id=1), conf=_conf_event(id=101)))

        r.finalize()

        data = json.loads(r._final_summary_path.read_text())
        assert data["status_changes"]["entities_with_changes"] == 1
        assert data["final_status_counts"]["PROCESSED"] == 1
        assert "matched trade/confirmation pairs" in data["counting_note"]

    def test_processed_final_count_uses_pairs_not_entities(self, tmp_path):
        r = _make_reporter(tmp_path)
        r.handle_result(_result("PROCESSED", trade=_trade_event(id=1), conf=_conf_event(id=101)))

        summary = r._build_final_summary()

        assert summary["entities"] == 2
        assert summary["final_status_counts"]["PROCESSED"] == 1


# ──────────────────────────────────────────────────────────────────────────────
# _strip_ansi
# ──────────────────────────────────────────────────────────────────────────────

class TestStripAnsi:
    def test_removes_colour_codes(self):
        coloured = "\033[92mHello\033[0m World"
        assert Reporter._strip_ansi(coloured) == "Hello World"

    def test_plain_text_unchanged(self):
        assert Reporter._strip_ansi("plain text") == "plain text"


# ──────────────────────────────────────────────────────────────────────────────
# _to_json_record
# ──────────────────────────────────────────────────────────────────────────────

class TestToJsonRecord:
    def test_processed_record_keys(self):
        result = _result("PROCESSED", trade=_trade_event(), conf=_conf_event())
        rec = Reporter._to_json_record(result)
        assert rec["status"] == "PROCESSED"
        assert rec["trade_id"] == 1
        assert rec["confirmation_id"] == 101
        assert rec["trade"] is not None
        assert rec["confirmation"] is not None

    def test_raw_key_excluded_from_json(self):
        t = _trade_event()
        t["raw"] = {"should": "not appear"}
        result = _result("PROCESSED", trade=t, conf=_conf_event())
        rec = Reporter._to_json_record(result)
        assert "raw" not in (rec["trade"] or {})

    def test_none_trade_in_conf_only_result(self):
        result = _result("UNCONFIRMED_CONFIRMATION", conf=_conf_event())
        rec = Reporter._to_json_record(result)
        assert rec["trade"] is None
        assert rec["confirmation"] is not None
