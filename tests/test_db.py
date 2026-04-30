from __future__ import annotations

from datetime import datetime, timezone
import sys
import types
from unittest.mock import MagicMock

import pytest

if "psycopg2" not in sys.modules:
    psycopg2_stub = types.ModuleType("psycopg2")
    extras_stub = types.ModuleType("psycopg2.extras")
    extras_stub.RealDictCursor = object
    extras_stub.execute_batch = MagicMock()
    psycopg2_stub.extras = extras_stub
    psycopg2_stub.connect = MagicMock()
    sys.modules["psycopg2"] = psycopg2_stub
    sys.modules["psycopg2.extras"] = extras_stub

from src.db import ResultPersister, poll_new_events


def _mock_conn(rows):
    conn = MagicMock()
    cursor = MagicMock()
    cursor.fetchall.return_value = rows
    conn.cursor.return_value.__enter__.return_value = cursor
    conn.cursor.return_value.__exit__.return_value = False
    return conn, cursor


def test_poll_new_events_uses_composite_checkpoint():
    since = (datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc), -1, 101)
    conn, cursor = _mock_conn([])

    poll_new_events(conn, since=since)

    params = cursor.execute.call_args.args[1]
    assert params == {
        "since_inserted_at": since[0],
        "since_sort_order": since[1],
        "since_id": since[2],
    }


def test_poll_new_events_returns_events_with_same_timestamp_after_checkpoint():
    ts = datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc)
    since = (ts, -1, 101)
    conn, _ = _mock_conn([
        {
            "kind": "trade",
            "id": 1,
            "inserted_at": ts,
            "created_at": ts,
            "instrument": "AAPL",
            "price": 100.0,
            "volume": 10,
            "fee": 1.0,
            "currency": "USD",
            "trader": "Alice",
            "broker": "BrokerA",
            "sort_order": 0,
        }
    ])

    events = poll_new_events(conn, since=since)

    assert len(events) == 1
    assert events[0]["kind"] == "trade"
    assert events[0]["id"] == 1
    assert events[0]["inserted_at"] == ts


def test_poll_new_events_normalizes_row_values():
    ts = datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc)
    conn, _ = _mock_conn([
        {
            "kind": "confirmation",
            "id": "101",
            "inserted_at": ts,
            "created_at": ts,
            "instrument": " AAPL ",
            "price": "100.50",
            "volume": "10",
            "fee": "1.25",
            "currency": " USD ",
            "trader": " Alice ",
            "broker": " BrokerA ",
            "sort_order": -1,
        }
    ])

    event = poll_new_events(conn, since=(ts, -2, -1))[0]

    assert event["id"] == 101
    assert event["instrument"] == "AAPL"
    assert event["price"] == 100.5
    assert event["volume"] == 10
    assert event["fee"] == 1.25
    assert event["currency"] == "USD"
    assert event["trader"] == "Alice"
    assert event["broker"] == "BrokerA"


def test_poll_sql_uses_composite_tuple_comparison():
    ts = datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc)
    conn, cursor = _mock_conn([])

    poll_new_events(conn, since=(ts, -2, -1))

    sql = cursor.execute.call_args.args[0]
    assert "WHERE (inserted_at, sort_order, id)" in sql
    assert "ORDER BY inserted_at ASC, sort_order ASC, id ASC" in sql


def test_result_persister_flush_rolls_back_and_keeps_buffer_on_failure():
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = MagicMock()
    conn.cursor.return_value.__exit__.return_value = False

    persister = ResultPersister(conn, run_id="run-1")
    persister.save({
        "status": "SLA_BREACH",
        "trade_id": 1,
        "confirmation_id": None,
        "triggered_at": datetime(2026, 4, 22, 10, 0, tzinfo=timezone.utc),
        "reason": "pending too long",
        "trade_event": {
            "instrument": "AAPL",
            "currency": "USD",
            "price": 100.0,
            "volume": 10,
            "fee": 1.0,
            "trader": "Alice",
            "broker": "BrokerA",
        },
    })

    psycopg2_stub.extras.execute_batch.side_effect = RuntimeError("db down")
    try:
        with pytest.raises(RuntimeError, match="db down"):
            persister.flush()
    finally:
        psycopg2_stub.extras.execute_batch.side_effect = None

    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    assert len(persister._buffer) == 1


def test_result_persister_can_switch_connection():
    old_conn = MagicMock()
    new_conn = MagicMock()
    persister = ResultPersister(old_conn, run_id="run-1")

    persister.set_connection(new_conn)

    assert persister._conn is new_conn
