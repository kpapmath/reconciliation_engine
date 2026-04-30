"""
tests/test_loader.py
---------------------
Unit tests for src/loader.py — event stream builder.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from src.loader import _row_to_event, MATCH_FIELDS, TRADE_COLS, CONFIRMATION_COLS


# ──────────────────────────────────────────────────────────────────────────────
# _row_to_event
# ──────────────────────────────────────────────────────────────────────────────

_TS = datetime(2026, 4, 22, 10, 0, 0, tzinfo=timezone.utc)

_TRADE_ROW = {
    "trade_id": 42,
    "inserted_at": _TS,
    "created_at": _TS,
    "instrument": " AAPL ",
    "price": 150.5,
    "volume": 100,
    "fee": 2.5,
    "currency": " USD ",
    "trader": " Alice ",
    "broker": " BrokerA ",
}

_CONF_ROW = {
    "confirmation_id": 999,
    "inserted_at": _TS,
    "created_at": _TS,
    "instrument": " AAPL ",
    "price": 150.5,
    "volume": 100,
    "fee": 2.5,
    "currency": " USD ",
    "trader": " Alice ",
    "broker": " BrokerA ",
}


class TestRowToEvent:
    def test_trade_event_kind(self):
        e = _row_to_event(_TRADE_ROW, "trade")
        assert e["kind"] == "trade"

    def test_trade_event_id(self):
        e = _row_to_event(_TRADE_ROW, "trade")
        assert e["id"] == 42

    def test_conf_event_kind(self):
        e = _row_to_event(_CONF_ROW, "confirmation")
        assert e["kind"] == "confirmation"

    def test_conf_event_id(self):
        e = _row_to_event(_CONF_ROW, "confirmation")
        assert e["id"] == 999

    def test_strings_are_stripped(self):
        e = _row_to_event(_TRADE_ROW, "trade")
        assert e["instrument"] == "AAPL"
        assert e["currency"] == "USD"
        assert e["trader"] == "Alice"
        assert e["broker"] == "BrokerA"

    def test_price_is_float(self):
        e = _row_to_event(_TRADE_ROW, "trade")
        assert isinstance(e["price"], float)

    def test_volume_is_int(self):
        e = _row_to_event(_TRADE_ROW, "trade")
        assert isinstance(e["volume"], int)

    def test_fee_is_float(self):
        e = _row_to_event(_TRADE_ROW, "trade")
        assert isinstance(e["fee"], float)

    def test_raw_key_present(self):
        e = _row_to_event(_TRADE_ROW, "trade")
        assert "raw" in e
        assert e["raw"] is _TRADE_ROW

    def test_all_match_fields_present(self):
        e = _row_to_event(_TRADE_ROW, "trade")
        for f in MATCH_FIELDS:
            assert f in e

    def test_timestamps_preserved(self):
        e = _row_to_event(_TRADE_ROW, "trade")
        assert e["inserted_at"] == _TS
        assert e["created_at"] == _TS


# ──────────────────────────────────────────────────────────────────────────────
# event_stream — ordering and kind assignment
# ──────────────────────────────────────────────────────────────────────────────

_TRADE_COLS    = ["trade_id", "inserted_at", "created_at", "instrument",
                  "price", "volume", "fee", "currency", "trader", "broker"]
_CONF_COLS     = ["confirmation_id", "inserted_at", "created_at", "instrument",
                  "price", "volume", "fee", "currency", "trader", "broker"]


def _make_trades_df(*timestamps) -> pd.DataFrame:
    rows = []
    for i, ts in enumerate(timestamps, start=1):
        rows.append({
            "trade_id": i, "inserted_at": ts, "created_at": ts,
            "instrument": "AAPL", "price": 100.0, "volume": 10,
            "fee": 1.0, "currency": "USD", "trader": "T", "broker": "B",
        })
    if rows:
        return pd.DataFrame(rows)
    return pd.DataFrame(columns=_TRADE_COLS)


def _make_confs_df(*timestamps) -> pd.DataFrame:
    rows = []
    for i, ts in enumerate(timestamps, start=100):
        rows.append({
            "confirmation_id": i, "inserted_at": ts, "created_at": ts,
            "instrument": "AAPL", "price": 100.0, "volume": 10,
            "fee": 1.0, "currency": "USD", "trader": "T", "broker": "B",
        })
    if rows:
        return pd.DataFrame(rows)
    return pd.DataFrame(columns=_CONF_COLS)


class TestEventStream:
    def _stream(self, trades_df: pd.DataFrame, confs_df: pd.DataFrame) -> list[dict]:
        mock_logger = MagicMock()
        mock_logger.trade_ingested = MagicMock()
        mock_logger.conf_ingested = MagicMock()

        with patch("src.loader.pd.read_excel", side_effect=[trades_df, confs_df]), \
             patch("src.loader.get_logger", return_value=mock_logger):
            from src.loader import event_stream
            return list(event_stream("fake_trades.xlsx", "fake_confs.xlsx"))

    def test_events_sorted_by_inserted_at(self):
        t1 = datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 4, 22, 11, 0, tzinfo=timezone.utc)
        t3 = datetime(2026, 4, 22, 12, 0, tzinfo=timezone.utc)
        events = self._stream(
            _make_trades_df(t3, t1),
            _make_confs_df(t2),
        )
        ts_list = [e["inserted_at"] for e in events]
        assert ts_list == sorted(ts_list)

    def test_confirmation_before_trade_on_tie(self):
        ts = datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc)
        events = self._stream(
            _make_trades_df(ts),
            _make_confs_df(ts),
        )
        kinds = [e["kind"] for e in events]
        # confirmation should come first when timestamps tie
        assert kinds[0] == "confirmation"
        assert kinds[1] == "trade"

    def test_trade_events_have_correct_kind(self):
        ts = datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc)
        events = self._stream(_make_trades_df(ts), _make_confs_df())
        trade_events = [e for e in events if e["kind"] == "trade"]
        assert len(trade_events) == 1

    def test_conf_events_have_correct_kind(self):
        ts = datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc)
        events = self._stream(_make_trades_df(), _make_confs_df(ts))
        conf_events = [e for e in events if e["kind"] == "confirmation"]
        assert len(conf_events) == 1

    def test_total_event_count(self):
        ts = datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc)
        events = self._stream(
            _make_trades_df(ts, ts),
            _make_confs_df(ts, ts, ts),
        )
        assert len(events) == 5

    def test_logger_called_for_each_event(self):
        ts = datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc)
        mock_logger = MagicMock()
        with patch("src.loader.pd.read_excel",
                   side_effect=[_make_trades_df(ts), _make_confs_df(ts)]), \
             patch("src.loader.get_logger", return_value=mock_logger):
            from src.loader import event_stream
            list(event_stream("t.xlsx", "c.xlsx"))
        mock_logger.trade_ingested.assert_called_once()
        mock_logger.conf_ingested.assert_called_once()


