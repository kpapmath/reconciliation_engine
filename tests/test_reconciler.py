"""
tests/test_reconciler.py
------------------------
Unit tests for src/reconciler.py — Reconciler core matching engine.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import List
from unittest.mock import MagicMock, patch

import pytest

from src.reconciler import Reconciler, SLA_HOURS, MATCH_FIELDS


# ──────────────────────────────────────────────────────────────────────────────
# Event factory helpers
# ──────────────────────────────────────────────────────────────────────────────

_BASE_TS = datetime(2026, 4, 22, 10, 0, 0, tzinfo=timezone.utc)


def _trade(
    trade_id: int = 1,
    instrument: str = "AAPL",
    price: float = 100.0,
    volume: int = 50,
    fee: float = 1.0,
    currency: str = "USD",
    trader: str = "Alice",
    broker: str = "BrokerA",
    inserted_at: datetime | None = None,
    created_at: datetime | None = None,
) -> dict:
    return {
        "kind": "trade",
        "id": trade_id,
        "inserted_at": inserted_at or _BASE_TS,
        "created_at": created_at or _BASE_TS,
        "instrument": instrument,
        "price": price,
        "volume": volume,
        "fee": fee,
        "currency": currency,
        "trader": trader,
        "broker": broker,
    }


def _conf(
    conf_id: int = 101,
    instrument: str = "AAPL",
    price: float = 100.0,
    volume: int = 50,
    fee: float = 1.0,
    currency: str = "USD",
    trader: str = "Alice",
    broker: str = "BrokerA",
    inserted_at: datetime | None = None,
    created_at: datetime | None = None,
) -> dict:
    return {
        "kind": "confirmation",
        "id": conf_id,
        "inserted_at": inserted_at or _BASE_TS,
        "created_at": created_at or (_BASE_TS + timedelta(minutes=1)),
        "instrument": instrument,
        "price": price,
        "volume": volume,
        "fee": fee,
        "currency": currency,
        "trader": trader,
        "broker": broker,
    }


def _collect_results(events: list[dict]) -> List[dict]:
    results = []
    rec = Reconciler(on_result=results.append)
    for e in events:
        rec.process(e)
    return results


# ──────────────────────────────────────────────────────────────────────────────
# Happy path — PROCESSED
# ──────────────────────────────────────────────────────────────────────────────

class TestProcessed:
    def test_trade_then_conf_matches(self):
        t = _trade(
            created_at=_BASE_TS,
            inserted_at=_BASE_TS + timedelta(minutes=2),
        )
        c = _conf(
            created_at=_BASE_TS + timedelta(minutes=1),
            inserted_at=_BASE_TS + timedelta(minutes=3),
        )
        results = _collect_results([t, c])
        assert len(results) == 1
        assert results[0]["status"] == "PROCESSED"
        assert results[0]["trade_id"] == 1
        assert results[0]["confirmation_id"] == 101

    def test_conf_then_trade_matches(self):
        c = _conf(
            inserted_at=_BASE_TS,
            created_at=_BASE_TS - timedelta(minutes=1),
        )
        t = _trade(
            inserted_at=_BASE_TS + timedelta(minutes=1),
            created_at=_BASE_TS - timedelta(minutes=2),
        )
        results = _collect_results([c, t])
        assert len(results) == 1
        assert results[0]["status"] == "PROCESSED"

    def test_multiple_independent_pairs(self):
        t1 = _trade(trade_id=1, instrument="AAPL", created_at=_BASE_TS, inserted_at=_BASE_TS + timedelta(minutes=2))
        c1 = _conf(conf_id=101, instrument="AAPL", created_at=_BASE_TS + timedelta(minutes=1), inserted_at=_BASE_TS + timedelta(minutes=3))
        t2 = _trade(trade_id=2, instrument="MSFT", created_at=_BASE_TS + timedelta(minutes=10), inserted_at=_BASE_TS + timedelta(minutes=12))
        c2 = _conf(conf_id=102, instrument="MSFT", created_at=_BASE_TS + timedelta(minutes=11), inserted_at=_BASE_TS + timedelta(minutes=13))
        results = _collect_results([t1, c1, t2, c2])
        statuses = [r["status"] for r in results]
        assert statuses.count("PROCESSED") == 2

    def test_float_price_rounding_tolerance(self):
        """price=100.00001 should still match price=100.0 after rounding to 4dp."""
        t = _trade(price=100.0, created_at=_BASE_TS, inserted_at=_BASE_TS + timedelta(minutes=2))
        c = _conf(price=100.00004, created_at=_BASE_TS + timedelta(minutes=1), inserted_at=_BASE_TS + timedelta(minutes=3))  # rounds to 100.0000
        results = _collect_results([t, c])
        assert results[0]["status"] == "PROCESSED"

    def test_pick_best_prefers_closest_created_at_candidate(self):
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)
        t1 = _trade(trade_id=1, created_at=_BASE_TS - timedelta(minutes=5))
        t2 = _trade(trade_id=2, created_at=_BASE_TS - timedelta(minutes=1))
        c = _conf(conf_id=101, created_at=_BASE_TS)

        for e in [t1, t2, c]:
            rec.process(e)

        assert results[-1]["status"] == "PROCESSED"
        assert results[-1]["trade_id"] == 2
        assert 1 in rec._pending_trades
        assert 2 not in rec._pending_trades

    def test_processed_trade_id_is_terminal(self):
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)
        t = _trade(trade_id=1, inserted_at=_BASE_TS, created_at=_BASE_TS)
        c = _conf(conf_id=101, inserted_at=_BASE_TS + timedelta(minutes=1))
        duplicate_trade = _trade(
            trade_id=1,
            inserted_at=_BASE_TS + timedelta(hours=SLA_HOURS + 1),
            created_at=_BASE_TS + timedelta(hours=SLA_HOURS + 1),
            instrument="MSFT",
        )

        for event in [t, c, duplicate_trade]:
            rec.process(event)
        rec.flush(as_of=_BASE_TS + timedelta(hours=SLA_HOURS + 2))

        statuses_for_trade = [r["status"] for r in results if r["trade_id"] == 1]
        assert statuses_for_trade == ["PROCESSED", "POST_PROCESSED_UPDATE"]
        assert "already PROCESSED" in results[-1]["reason"]
        assert duplicate_trade["id"] not in rec._pending_trades

    def test_processed_confirmation_id_is_terminal(self):
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)
        t = _trade(trade_id=1, inserted_at=_BASE_TS, created_at=_BASE_TS)
        c = _conf(conf_id=101, inserted_at=_BASE_TS + timedelta(minutes=1))
        duplicate_conf = _conf(
            conf_id=101,
            inserted_at=_BASE_TS + timedelta(hours=SLA_HOURS + 1),
            created_at=_BASE_TS + timedelta(hours=SLA_HOURS + 1),
            instrument="MSFT",
        )

        for event in [t, c, duplicate_conf]:
            rec.process(event)
        rec.flush(as_of=_BASE_TS + timedelta(hours=SLA_HOURS + 2))

        statuses_for_conf = [r["status"] for r in results if r["confirmation_id"] == 101]
        assert statuses_for_conf == ["PROCESSED", "POST_PROCESSED_UPDATE"]
        assert "already PROCESSED" in results[-1]["reason"]
        assert duplicate_conf["id"] not in rec._pending_confs


# ──────────────────────────────────────────────────────────────────────────────
# Field mismatch → no match
# ──────────────────────────────────────────────────────────────────────────────

class TestFieldMismatch:
    @pytest.mark.parametrize("field,bad_value", [
        ("instrument", "MSFT"),
        ("price",      200.0),
        ("volume",     99),
        ("fee",        9.9),
        ("currency",   "EUR"),
        ("trader",     "Bob"),
        ("broker",     "OtherBroker"),
    ])
    def test_single_field_mismatch_prevents_match(self, field, bad_value):
        t = _trade()
        c_kwargs = {field: bad_value}
        c = _conf(**c_kwargs)
        results = _collect_results([t, c])
        # No PROCESSED — both go to pending (or SLA at end)
        assert not any(r["status"] == "PROCESSED" for r in results)

    def test_created_at_gap_over_24h_prevents_match(self):
        t = _trade(created_at=datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc))
        c = _conf(created_at=datetime(2026, 4, 23, 10, 0, 1, tzinfo=timezone.utc))
        results = _collect_results([t, c])
        assert not any(r["status"] == "PROCESSED" for r in results)

    def test_cross_midnight_within_24h_still_matches(self):
        t = _trade(
            created_at=datetime(2026, 4, 22, 23, 30, tzinfo=timezone.utc),
            inserted_at=datetime(2026, 4, 22, 23, 31, tzinfo=timezone.utc),
        )
        c = _conf(
            created_at=datetime(2026, 4, 23, 0, 15, tzinfo=timezone.utc),
            inserted_at=datetime(2026, 4, 23, 0, 16, tzinfo=timezone.utc),
        )
        results = _collect_results([t, c])
        assert any(r["status"] == "PROCESSED" for r in results)

    def test_exactly_24h_apart_is_allowed(self):
        t = _trade(
            created_at=datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc),
            inserted_at=datetime(2026, 4, 22, 10, 5, tzinfo=timezone.utc),
        )
        c = _conf(
            created_at=datetime(2026, 4, 23, 10, 0, tzinfo=timezone.utc),
            inserted_at=datetime(2026, 4, 23, 10, 10, tzinfo=timezone.utc),
        )
        results = _collect_results([t, c])
        assert any(r["status"] == "PROCESSED" for r in results)


# ──────────────────────────────────────────────────────────────────────────────
# SLA breach
# ──────────────────────────────────────────────────────────────────────────────

class TestSLABreach:
    def test_trade_sla_breach(self):
        early = _BASE_TS
        late  = _BASE_TS + timedelta(hours=SLA_HOURS + 1)
        t = _trade(inserted_at=early)
        # A later unrelated event to trigger the SLA sweep
        trigger = _conf(conf_id=999, instrument="TRIGGER",
                        inserted_at=late, created_at=late)
        results = _collect_results([t, trigger])
        assert any(r["status"] == "SLA_BREACH" and r["trade_id"] == 1
                   for r in results)

    def test_conf_sla_breach(self):
        early = _BASE_TS
        late  = _BASE_TS + timedelta(hours=SLA_HOURS + 1)
        c = _conf(inserted_at=early, created_at=early - timedelta(minutes=1))
        trigger = _trade(trade_id=999, instrument="TRIGGER",
                         inserted_at=late, created_at=late)
        results = _collect_results([c, trigger])
        assert any(r["status"] == "SLA_BREACH_CONFIRMATION"
                   and r["confirmation_id"] == 101
                   for r in results)

    def test_sla_breach_is_emitted_once_and_not_finalized_again_at_flush(self):
        """After SLA breach the record stays matchable but is not finalized again."""
        early = _BASE_TS
        late  = _BASE_TS + timedelta(hours=SLA_HOURS + 1)
        t = _trade(inserted_at=early)
        trigger = _conf(conf_id=999, instrument="TRIGGER",
                        inserted_at=late, created_at=late)
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)
        rec.process(t)
        rec.process(trigger)
        rec.flush(as_of=late)
        sla_breaches = [r for r in results if r["status"] == "SLA_BREACH"
                        and r["trade_id"] == 1]
        assert len(sla_breaches) == 1  # emitted exactly once
        assert not any(r["status"] == "UNMATCHED" and r["trade_id"] == 1
                       for r in results)

    def test_public_sweep_applies_sla_without_finalizing_pending(self):
        early = _BASE_TS
        late = _BASE_TS + timedelta(hours=SLA_HOURS + 1)
        t = _trade(inserted_at=early)
        c = _conf(conf_id=500, instrument="MSFT", inserted_at=late, created_at=late)
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)

        rec.process(t)
        rec.process(c)
        rec.sweep(as_of=late)

        assert any(r["status"] == "SLA_BREACH" for r in results)
        assert not any(r["status"] == "UNMATCHED" for r in results)

    def test_sla_is_emitted_before_processing_later_event(self):
        early = _BASE_TS
        late = _BASE_TS + timedelta(hours=SLA_HOURS, minutes=1)
        stale_trade = _trade(trade_id=1, inserted_at=early, created_at=early)
        pending_conf = _conf(
            conf_id=201,
            instrument="MSFT",
            inserted_at=early + timedelta(minutes=31),
            created_at=early + timedelta(minutes=30),
        )
        later_trade = _trade(
            trade_id=2,
            instrument="MSFT",
            inserted_at=late,
            created_at=early + timedelta(minutes=29),
        )
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)

        for event in [stale_trade, pending_conf, later_trade]:
            rec.process(event)

        statuses = [r["status"] for r in results]
        assert statuses == ["SLA_BREACH", "PROCESSED"]
        assert results[0]["trade_id"] == 1
        assert results[1]["trade_id"] == 2

    def test_late_confirmation_can_match_after_trade_sla_breach(self):
        early = _BASE_TS
        sla_trigger_time = _BASE_TS + timedelta(hours=SLA_HOURS, minutes=1)
        late_conf_time = sla_trigger_time + timedelta(minutes=5)
        t = _trade(inserted_at=early, created_at=early)
        trigger = _conf(
            conf_id=999,
            instrument="TRIGGER",
            inserted_at=sla_trigger_time,
            created_at=sla_trigger_time,
        )
        late_conf = _conf(
            conf_id=101,
            inserted_at=late_conf_time,
            created_at=early + timedelta(minutes=1),
        )
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)

        for event in [t, trigger, late_conf]:
            rec.process(event)
        rec.flush(as_of=late_conf_time)

        statuses_for_trade = [r["status"] for r in results if r["trade_id"] == 1]
        assert statuses_for_trade == ["SLA_BREACH", "PROCESSED"]
        assert not any(r["status"] == "UNMATCHED" and r["trade_id"] == 1
                       for r in results)

    def test_late_trade_can_match_after_confirmation_sla_breach(self):
        early = _BASE_TS
        sla_trigger_time = _BASE_TS + timedelta(hours=SLA_HOURS, minutes=1)
        late_trade_time = sla_trigger_time + timedelta(minutes=5)
        c = _conf(
            conf_id=101,
            inserted_at=early + timedelta(minutes=1),
            created_at=early + timedelta(minutes=1),
        )
        trigger = _trade(
            trade_id=999,
            instrument="TRIGGER",
            inserted_at=sla_trigger_time,
            created_at=sla_trigger_time,
        )
        late_trade = _trade(
            trade_id=1,
            inserted_at=late_trade_time,
            created_at=early,
        )
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)

        for event in [c, trigger, late_trade]:
            rec.process(event)
        rec.flush(as_of=late_trade_time)

        statuses_for_conf = [r["status"] for r in results if r["confirmation_id"] == 101]
        assert statuses_for_conf == ["SLA_BREACH_CONFIRMATION", "PROCESSED"]
        assert not any(r["status"] == "UNCONFIRMED_CONFIRMATION"
                       and r["confirmation_id"] == 101 for r in results)


# ──────────────────────────────────────────────────────────────────────────────
# Ambiguous match
# ──────────────────────────────────────────────────────────────────────────────

class TestAmbiguous:
    def test_duplicate_trade_economics_logs_warning_within_24h(self):
        results: list[dict] = []
        mock_logger = MagicMock()
        rec = Reconciler(on_result=results.append)
        t1 = _trade(trade_id=1, created_at=_BASE_TS)
        t2_created = _BASE_TS + timedelta(hours=23, minutes=59)
        t2 = _trade(
            trade_id=2,
            created_at=t2_created,
            inserted_at=t2_created + timedelta(minutes=1),
        )

        with patch("src.event_logger.get_logger", return_value=mock_logger):
            rec.process(t1)
            rec.process(t2)

        mock_logger.trade_duplicate_economics.assert_called_once()
        duplicate_call = mock_logger.trade_duplicate_economics.call_args.args
        assert duplicate_call[0]["id"] == 2
        assert [t["id"] for t in duplicate_call[1]] == [1]

    def test_duplicate_trade_economics_not_logged_at_24h_boundary(self):
        results: list[dict] = []
        mock_logger = MagicMock()
        rec = Reconciler(on_result=results.append)
        t1 = _trade(trade_id=1, created_at=_BASE_TS)
        t2_created = _BASE_TS + timedelta(hours=24)
        t2 = _trade(
            trade_id=2,
            created_at=t2_created,
            inserted_at=t2_created + timedelta(minutes=1),
        )

        with patch("src.event_logger.get_logger", return_value=mock_logger):
            rec.process(t1)
            rec.process(t2)

        mock_logger.trade_duplicate_economics.assert_not_called()

    def test_ambiguous_when_two_identical_trades(self):
        """Two trades with identical terms, one confirmation → AMBIGUOUS."""
        t1 = _trade(trade_id=1, created_at=_BASE_TS, inserted_at=_BASE_TS + timedelta(minutes=2))
        t2 = _trade(trade_id=2, created_at=_BASE_TS, inserted_at=_BASE_TS + timedelta(minutes=2))
        c  = _conf(conf_id=101,
                   created_at=_BASE_TS + timedelta(minutes=1),
                   inserted_at=_BASE_TS + timedelta(minutes=3))
        results = _collect_results([t1, t2, c])
        assert any(r["status"] == "AMBIGUOUS" for r in results)

    def test_ambiguous_trade_stays_pending(self):
        """After AMBIGUOUS the trade must stay in the pending queue."""
        t1 = _trade(trade_id=1)
        t2 = _trade(trade_id=2)
        c  = _conf(conf_id=101,
                   inserted_at=_BASE_TS + timedelta(seconds=1))
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)
        for e in [t1, t2, c]:
            rec.process(e)
        # Both trades still pending
        assert 1 in rec._pending_trades or 2 in rec._pending_trades


# ──────────────────────────────────────────────────────────────────────────────
# flush() — end-of-stream
# ──────────────────────────────────────────────────────────────────────────────

class TestFlush:
    def test_unmatched_trade_at_flush(self):
        t = _trade()
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)
        rec.process(t)
        rec.flush(as_of=_BASE_TS + timedelta(minutes=30))
        assert any(r["status"] == "UNMATCHED" and r["trade_id"] == 1
                   for r in results)

    def test_orphan_conf_at_flush(self):
        c = _conf(created_at=_BASE_TS - timedelta(minutes=1), inserted_at=_BASE_TS)
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)
        rec.process(c)
        rec.flush(as_of=_BASE_TS + timedelta(minutes=30))
        assert any(r["status"] == "UNCONFIRMED_CONFIRMATION"
                   and r["confirmation_id"] == 101
                   for r in results)

    def test_pending_queues_empty_after_flush(self):
        t = _trade()
        c = _conf(conf_id=999, instrument="OTHER")
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)
        rec.process(t)
        rec.process(c)
        rec.flush(as_of=_BASE_TS + timedelta(hours=1))
        assert rec._pending_trades == {}
        assert rec._pending_confs == {}

    def test_flush_emits_nothing_when_queues_already_empty(self):
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)
        rec.flush(as_of=_BASE_TS)
        assert results == []


# ──────────────────────────────────────────────────────────────────────────────
# Data quality
# ──────────────────────────────────────────────────────────────────────────────

class TestDataQualityEnforcement:
    def test_invalid_trade_emits_data_quality_and_is_not_queued(self):
        bad_trade = _trade(
            inserted_at=_BASE_TS,
            created_at=_BASE_TS + timedelta(minutes=1),
        )
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)

        rec.process(bad_trade)

        assert results == [results[0]]
        assert results[0]["status"] == "DATA_QUALITY_ERROR"
        assert results[0]["trade_id"] == 1
        assert rec._pending_trades == {}

    def test_invalid_confirmation_emits_data_quality_and_is_not_queued(self):
        bad_conf = _conf(
            inserted_at=_BASE_TS,
            created_at=_BASE_TS + timedelta(minutes=1),
        )
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)

        rec.process(bad_conf)

        assert results[0]["status"] == "DATA_QUALITY_ERROR"
        assert results[0]["confirmation_id"] == 101
        assert rec._pending_confs == {}

    def test_confirmation_created_before_trade_can_still_match(self):
        results: list[dict] = []
        rec = Reconciler(on_result=results.append)
        t = _trade(created_at=_BASE_TS)
        c = _conf(
            conf_id=101,
            created_at=_BASE_TS - timedelta(minutes=1),
            inserted_at=_BASE_TS + timedelta(minutes=1),
        )

        rec.process(t)
        rec.process(c)

        assert len(results) == 1
        assert results[0]["status"] == "PROCESSED"
        assert results[0]["confirmation_id"] == 101


# ──────────────────────────────────────────────────────────────────────────────
# Candidate helpers
# ──────────────────────────────────────────────────────────────────────────────

class TestHelperMethods:
    def test_within_24_hours_false_just_over_boundary(self):
        a = _BASE_TS
        b = _BASE_TS + timedelta(hours=24, seconds=1)
        assert Reconciler._within_24_hours(a, b) is False


# ──────────────────────────────────────────────────────────────────────────────
# _field_eq static method
# ──────────────────────────────────────────────────────────────────────────────

class TestFieldEq:
    def test_field_eq(self):
        assert Reconciler._field_eq("AAPL", "AAPL") is True

    def test_unequal_strings(self):
        assert Reconciler._field_eq("AAPL", "MSFT") is False

    def test_equal_integers(self):
        assert Reconciler._field_eq(100, 100) is True

    def test_equal_floats_within_4dp(self):
        assert Reconciler._field_eq(1.00001, 1.00002) is True  # both round to 1.0000

    def test_unequal_floats_beyond_4dp(self):
        assert Reconciler._field_eq(1.0001, 1.0002) is False

    def test_float_exact_match(self):
        assert Reconciler._field_eq(100.5, 100.5) is True


# ──────────────────────────────────────────────────────────────────────────────
# _pick_best static method
# ──────────────────────────────────────────────────────────────────────────────

class TestPickBest:
    def test_picks_closest_created_at(self):
        event = _trade(created_at=_BASE_TS)
        near  = _conf(conf_id=1, created_at=_BASE_TS + timedelta(minutes=5))
        far   = _conf(conf_id=2, created_at=_BASE_TS + timedelta(hours=1))
        best, ambiguous = Reconciler._pick_best(event, [near, far])
        assert best["id"] == 1
        assert ambiguous is False

    def test_ambiguous_when_equidistant(self):
        event = _trade(created_at=_BASE_TS)
        c1 = _conf(conf_id=1, created_at=_BASE_TS + timedelta(minutes=10))
        c2 = _conf(conf_id=2, created_at=_BASE_TS - timedelta(minutes=10))
        best, ambiguous = Reconciler._pick_best(event, [c1, c2])
        assert ambiguous is True

    def test_single_candidate_not_ambiguous(self):
        event = _trade(created_at=_BASE_TS)
        c1 = _conf(conf_id=1, created_at=_BASE_TS)
        best, ambiguous = Reconciler._pick_best(event, [c1])
        assert ambiguous is False
        assert best["id"] == 1


# ──────────────────────────────────────────────────────────────────────────────
# Data Quality Checks
# ──────────────────────────────────────────────────────────────────────────────

class TestDataQuality:
    def test_created_at_after_inserted_at_is_rejected(self):
        """Events with created_at > inserted_at should emit DATA_QUALITY_ERROR."""
        bad_event = {
            "kind": "trade",
            "id": 999,
            "inserted_at": _BASE_TS,
            "created_at": _BASE_TS + timedelta(hours=1),  # ← AFTER inserted_at!
            "instrument": "APPLE",
            "price": 100.0,
            "volume": 50,
            "fee": 1.0,
            "currency": "USD",
            "trader": "Alice",
            "broker": "BrokerA",
        }
        results = []
        rec = Reconciler(on_result=results.append)
        rec.process(bad_event)
        
        assert len(results) == 1
        assert results[0]["status"] == "DATA_QUALITY_ERROR"
        assert "created_at" in results[0]["reason"]
        assert "after inserted_at" in results[0]["reason"]

    def test_created_at_after_inserted_at_prevents_matching(self):
        """Bad trade with created_at > inserted_at should not be added to pending."""
        bad_trade = {
            "kind": "trade",
            "id": 999,
            "inserted_at": _BASE_TS,
            "created_at": _BASE_TS + timedelta(hours=1),  # ← AFTER inserted_at!
            "instrument": "APPLE",
            "price": 100.0,
            "volume": 50,
            "fee": 1.0,
            "currency": "USD",
            "trader": "Alice",
            "broker": "BrokerA",
        }
        results = []
        rec = Reconciler(on_result=results.append)
        rec.process(bad_trade)
        
        # Trade should not be in pending queue
        assert 999 not in rec._pending_trades

    def test_valid_trade_with_created_at_before_inserted_at_is_accepted(self):
        """Valid trade with created_at ≤ inserted_at should process normally."""
        good_event = {
            "kind": "trade",
            "id": 42,
            "inserted_at": _BASE_TS + timedelta(minutes=5),
            "created_at": _BASE_TS,  # ← BEFORE inserted_at ✓
            "instrument": "APPLE",
            "price": 100.0,
            "volume": 50,
            "fee": 1.0,
            "currency": "USD",
            "trader": "Alice",
            "broker": "BrokerA",
        }
        results = []
        rec = Reconciler(on_result=results.append)
        rec.process(good_event)
        
        # No DATA_QUALITY_ERROR
        assert not any(r["status"] == "DATA_QUALITY_ERROR" for r in results)
        # Trade added to pending
        assert 42 in rec._pending_trades


class TestCreatedAtOrdering:
    def test_confirmation_created_before_trade_matches(self):
        trade = _trade(
            trade_id=1,
            created_at=datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc),
            inserted_at=datetime(2026, 4, 22, 10, 5, tzinfo=timezone.utc),
        )
        conf = _conf(
            conf_id=101,
            created_at=datetime(2026, 4, 22, 9, 30, tzinfo=timezone.utc),
            inserted_at=datetime(2026, 4, 22, 10, 6, tzinfo=timezone.utc),
        )
        results = _collect_results([trade, conf])
        assert any(r["status"] == "PROCESSED" for r in results)

    def test_equal_created_at_matches(self):
        trade = _trade(
            trade_id=1,
            created_at=datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc),
            inserted_at=datetime(2026, 4, 22, 10, 5, tzinfo=timezone.utc),
        )
        conf = _conf(
            conf_id=101,
            created_at=datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc),
            inserted_at=datetime(2026, 4, 22, 10, 6, tzinfo=timezone.utc),
        )
        results = _collect_results([trade, conf])
        assert any(r["status"] == "PROCESSED" for r in results)

    def test_closest_created_at_still_breaks_ties_without_directional_rule(self):
        trade = _trade(
            trade_id=1,
            created_at=datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc),
            inserted_at=datetime(2026, 4, 22, 10, 5, tzinfo=timezone.utc),
        )
        closer_conf = _conf(
            conf_id=101,
            created_at=datetime(2026, 4, 22, 9, 55, tzinfo=timezone.utc),
            inserted_at=datetime(2026, 4, 22, 10, 6, tzinfo=timezone.utc),
        )
        farther_conf = _conf(
            conf_id=102,
            created_at=datetime(2026, 4, 22, 10, 30, tzinfo=timezone.utc),
            inserted_at=datetime(2026, 4, 22, 10, 31, tzinfo=timezone.utc),
        )
        results = _collect_results([trade, closer_conf, farther_conf])
        assert any(r["status"] == "PROCESSED" and r["confirmation_id"] == 101 for r in results)
