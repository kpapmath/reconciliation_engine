"""
loader.py
---------
Loads internal trades and broker confirmations from Excel files and
produces a single time-ordered event stream (sorted by inserted_at).

Each event is a dict with:
  - 'kind'        : 'trade' | 'confirmation'
  - 'id'          : trade_id or confirmation_id
  - 'inserted_at' : datetime
  - 'created_at'  : datetime
  - 'instrument'  : str
  - 'price'       : float
  - 'volume'      : int
  - 'fee'         : float
  - 'currency'    : str
  - 'trader'      : str
  - 'broker'      : str
  - 'raw'         : original dict of the row
"""

from __future__ import annotations

import pandas as pd
from pathlib import Path
from typing import Iterator

from src.event_logger import get_logger


TRADE_COLS = [
    "trade_id", "inserted_at", "created_at",
    "instrument", "price", "volume", "fee", "currency", "trader", "broker",
]
CONFIRMATION_COLS = [
    "confirmation_id", "inserted_at", "created_at",
    "instrument", "price", "volume", "fee", "currency", "trader", "broker",
]
MATCH_FIELDS = ["instrument", "price", "volume", "fee", "currency", "trader", "broker"]


def _load_trades(path: str | Path) -> pd.DataFrame:
    df = pd.read_excel(path, usecols=TRADE_COLS)
    df["inserted_at"] = pd.to_datetime(df["inserted_at"])
    df["created_at"] = pd.to_datetime(df["created_at"])
    return df.sort_values("inserted_at").reset_index(drop=True)


def _load_confirmations(path: str | Path) -> pd.DataFrame:
    df = pd.read_excel(path, usecols=CONFIRMATION_COLS)
    df["inserted_at"] = pd.to_datetime(df["inserted_at"])
    df["created_at"] = pd.to_datetime(df["created_at"])
    return df.sort_values("inserted_at").reset_index(drop=True)


def _row_to_event(row: dict, kind: str) -> dict:
    id_key = "trade_id" if kind == "trade" else "confirmation_id"
    created_at = row["created_at"]
    inserted_at = row["inserted_at"]

    # Data quality check
    if created_at > inserted_at:
        log = get_logger()
        log._log.warning(
            f"[DATA_QUALITY]  {kind} {int(row[id_key])} has created_at ({created_at}) "
            f"after inserted_at ({inserted_at}). This record will be marked as invalid."
        )

    return {
        "kind": kind,
        "id": int(row[id_key]),
        "inserted_at": inserted_at,
        "created_at": created_at,
        "instrument": str(row["instrument"]).strip(),
        "price": float(row["price"]),
        "volume": int(row["volume"]),
        "fee": float(row["fee"]),
        "currency": str(row["currency"]).strip(),
        "trader": str(row["trader"]).strip(),
        "broker": str(row["broker"]).strip(),
        "raw": row,
    }


def event_stream(
    trades_path: str | Path,
    confirmations_path: str | Path,
) -> Iterator[dict]:
    """
    Yields events in ascending inserted_at order.
    Ties are broken so that confirmations come before trades
    (gives them a slight head-start in the matching window).
    """
    trades = _load_trades(trades_path)
    confirmations = _load_confirmations(confirmations_path)

    trade_events = [
        _row_to_event(row, "trade") for row in trades.to_dict(orient="records")
    ]
    conf_events = [
        _row_to_event(row, "confirmation")
        for row in confirmations.to_dict(orient="records")
    ]

    all_events = trade_events + conf_events
    # stable sort: confirmations with equal inserted_at come first
    all_events.sort(key=lambda e: (e["inserted_at"], 0 if e["kind"] == "confirmation" else 1))

    log = get_logger()
    for event in all_events:
        if event["kind"] == "trade":
            log.trade_ingested(event)
        else:
            log.conf_ingested(event)
        yield event

