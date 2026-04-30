"""
db.py
-----
PostgreSQL integration for the Reconciliation Engine.

Responsibilities
~~~~~~~~~~~~~~~~
  1. Connect to Postgres using environment variables (or defaults).
  2. Create the schema (tables) if they do not exist — idempotent DDL.
  3. Load internal trades and broker confirmations from Excel files into
     their respective tables using ON CONFLICT DO NOTHING — safe to run
     multiple times without double-inserting.
  4. Stream events from the DB in inserted_at order (same contract as
     loader.event_stream).
  5. Persist reconciliation results to the reconciliation_results table.

Environment variables
~~~~~~~~~~~~~~~~~~~~~
  POSTGRES_HOST      default: localhost
  POSTGRES_PORT      default: 5432
  POSTGRES_DB        default: recon
  POSTGRES_USER      default: recon
  POSTGRES_PASSWORD  default: recon
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import psycopg2
import psycopg2.extras
import pandas as pd


# ──────────────────────────────────────────────────────────────────────────────
# Connection
# ──────────────────────────────────────────────────────────────────────────────

def get_connection():
    """Return an open psycopg2 connection using environment variables."""
    return psycopg2.connect(
        host=os.environ.get("POSTGRES_HOST", "localhost"),
        port=int(os.environ.get("POSTGRES_PORT", 5432)),
        dbname=os.environ.get("POSTGRES_DB", "recon"),
        user=os.environ.get("POSTGRES_USER", "recon"),
        password=os.environ.get("POSTGRES_PASSWORD", "recon"),
    )


# ──────────────────────────────────────────────────────────────────────────────
# Schema
# ──────────────────────────────────────────────────────────────────────────────

_DDL = """
-- Internal trades sourced from the firm's booking system
CREATE TABLE IF NOT EXISTS internal_trades (
    trade_id     BIGINT PRIMARY KEY,
    inserted_at  TIMESTAMPTZ NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL,
    instrument   TEXT        NOT NULL,
    price        NUMERIC     NOT NULL,
    volume       INTEGER     NOT NULL,
    fee          NUMERIC     NOT NULL,
    currency     TEXT        NOT NULL,
    trader       TEXT        NOT NULL,
    broker       TEXT        NOT NULL
);

-- Broker confirmations received from counterparties
CREATE TABLE IF NOT EXISTS external_confirmations (
    confirmation_id  BIGINT PRIMARY KEY,
    inserted_at      TIMESTAMPTZ NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL,
    instrument       TEXT        NOT NULL,
    price            NUMERIC     NOT NULL,
    volume           INTEGER     NOT NULL,
    fee              NUMERIC     NOT NULL,
    currency         TEXT        NOT NULL,
    trader           TEXT        NOT NULL,
    broker           TEXT        NOT NULL
);

-- Output: one row per reconciliation result per engine run
CREATE TABLE IF NOT EXISTS reconciliation_results (
    id               SERIAL PRIMARY KEY,
    run_id           UUID        NOT NULL,   -- groups all results from one run
    run_at           TIMESTAMPTZ NOT NULL,
    status           TEXT        NOT NULL,
    trade_id         BIGINT,
    confirmation_id  BIGINT,
    triggered_at     TIMESTAMPTZ,
    reason           TEXT,
    instrument       TEXT,
    currency         TEXT,
    price            NUMERIC,
    volume           INTEGER,
    fee              NUMERIC,
    trader           TEXT,
    broker           TEXT
);

-- Index for fast queries by run or by status
CREATE INDEX IF NOT EXISTS idx_recon_results_run_id ON reconciliation_results(run_id);
CREATE INDEX IF NOT EXISTS idx_recon_results_status  ON reconciliation_results(status);
CREATE INDEX IF NOT EXISTS idx_recon_results_trade   ON reconciliation_results(trade_id);
CREATE INDEX IF NOT EXISTS idx_recon_results_conf    ON reconciliation_results(confirmation_id);
"""


def ensure_schema(conn) -> None:
    """Create all tables and indexes if they do not already exist."""
    with conn.cursor() as cur:
        cur.execute(_DDL)
    conn.commit()


# ──────────────────────────────────────────────────────────────────────────────
# Data ingestion (Excel → PostgreSQL)
# ──────────────────────────────────────────────────────────────────────────────

def _df_to_dicts(df: pd.DataFrame) -> list[dict]:
    records = df.to_dict(orient="records")
    # Convert pandas Timestamps to native Python datetimes
    for r in records:
        for k, v in r.items():
            if hasattr(v, "to_pydatetime"):
                r[k] = v.to_pydatetime()
    return records


def load_trades_from_excel(path: str | Path, conn) -> int:
    """
    Read internal_trades.xlsx and INSERT rows into internal_trades.
    Uses ON CONFLICT DO NOTHING — safe to call multiple times.
    Returns the number of newly inserted rows.
    """
    from src.event_logger import get_logger

    df = pd.read_excel(path)
    df["inserted_at"] = pd.to_datetime(df["inserted_at"])
    df["created_at"] = pd.to_datetime(df["created_at"])

    # Data quality check: created_at should not be after inserted_at
    invalid = df[df["created_at"] > df["inserted_at"]]
    if len(invalid) > 0:
        log = get_logger()
        log._log.warning(
            f"[DB_LOAD_TRADES]    {len(invalid)} trade row(s) have created_at > inserted_at. "
            f"Example IDs: {invalid['trade_id'].head(3).tolist()}"
        )

    records = _df_to_dicts(df)

    sql = """
        INSERT INTO internal_trades
            (trade_id, inserted_at, created_at, instrument,
             price, volume, fee, currency, trader, broker)
        VALUES
            (%(trade_id)s, %(inserted_at)s, %(created_at)s, %(instrument)s,
             %(price)s, %(volume)s, %(fee)s, %(currency)s, %(trader)s, %(broker)s)
        ON CONFLICT (trade_id) DO NOTHING
    """
    with conn.cursor() as cur:
        psycopg2.extras.execute_batch(cur, sql, records)
        inserted = cur.rowcount  # rows actually inserted (not skipped)
    conn.commit()
    return max(inserted, 0)


def load_confirmations_from_excel(path: str | Path, conn) -> int:
    """
    Read external_confirmations.xlsx and INSERT rows into external_confirmations.
    Uses ON CONFLICT DO NOTHING — safe to call multiple times.
    Returns the number of newly inserted rows.
    """
    from src.event_logger import get_logger

    df = pd.read_excel(path)
    df["inserted_at"] = pd.to_datetime(df["inserted_at"])
    df["created_at"] = pd.to_datetime(df["created_at"])

    # Data quality check: created_at should not be after inserted_at
    invalid = df[df["created_at"] > df["inserted_at"]]
    if len(invalid) > 0:
        log = get_logger()
        log._log.warning(
            f"[DB_LOAD_CONFS]     {len(invalid)} confirmation row(s) have created_at > inserted_at. "
            f"Example IDs: {invalid['confirmation_id'].head(3).tolist()}"
        )

    records = _df_to_dicts(df)

    sql = """
        INSERT INTO external_confirmations
            (confirmation_id, inserted_at, created_at, instrument,
             price, volume, fee, currency, trader, broker)
        VALUES
            (%(confirmation_id)s, %(inserted_at)s, %(created_at)s, %(instrument)s,
             %(price)s, %(volume)s, %(fee)s, %(currency)s, %(trader)s, %(broker)s)
        ON CONFLICT (confirmation_id) DO NOTHING
    """
    with conn.cursor() as cur:
        psycopg2.extras.execute_batch(cur, sql, records)
        inserted = cur.rowcount
    conn.commit()
    return max(inserted, 0)


# ──────────────────────────────────────────────────────────────────────────────
# Incremental poll (used by live engine)
# ──────────────────────────────────────────────────────────────────────────────

_POLL_SQL = """
WITH events AS (
    SELECT
        'trade'     AS kind,
        trade_id    AS id,
        inserted_at,
        created_at,
        instrument,
        price,
        volume,
        fee,
        currency,
        trader,
        broker,
        0           AS sort_order
    FROM internal_trades

    UNION ALL

    SELECT
        'confirmation'   AS kind,
        confirmation_id  AS id,
        inserted_at,
        created_at,
        instrument,
        price,
        volume,
        fee,
        currency,
        trader,
        broker,
        -1               AS sort_order
    FROM external_confirmations
)
SELECT
    kind,
    id,
    inserted_at,
    created_at,
    instrument,
    price,
    volume,
    fee,
    currency,
    trader,
    broker,
    sort_order
FROM events
WHERE (inserted_at, sort_order, id) > (
    %(since_inserted_at)s,
    %(since_sort_order)s,
    %(since_id)s
)
ORDER BY inserted_at ASC, sort_order ASC, id ASC
"""


def poll_new_events(conn, since) -> list[dict]:
    """
    Return all events after the composite checkpoint `(inserted_at, sort_order, id)`.
    `since` should be a tuple of `(datetime, int, int)`.
    Returns the same dict structure as event_stream_from_db.
    """
    since_inserted_at, since_sort_order, since_id = since
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            _POLL_SQL,
            {
                "since_inserted_at": since_inserted_at,
                "since_sort_order": since_sort_order,
                "since_id": since_id,
            },
        )
        rows = cur.fetchall()
    return [
        {
            "kind":        row["kind"],
            "id":          int(row["id"]),
            "inserted_at": row["inserted_at"],
            "created_at":  row["created_at"],
            "instrument":  str(row["instrument"]).strip(),
            "price":       float(row["price"]),
            "volume":      int(row["volume"]),
            "fee":         float(row["fee"]),
            "currency":    str(row["currency"]).strip(),
            "trader":      str(row["trader"]).strip(),
            "broker":      str(row["broker"]).strip(),
            "raw":         dict(row),
        }
        for row in rows
    ]


# ──────────────────────────────────────────────────────────────────────────────
# Event stream from DB
# ──────────────────────────────────────────────────────────────────────────────

_STREAM_SQL = """
SELECT
    'trade'     AS kind,
    trade_id    AS id,
    inserted_at,
    created_at,
    instrument,
    price,
    volume,
    fee,
    currency,
    trader,
    broker,
    0           AS sort_order   -- confirmations sort before trades on ties
FROM internal_trades

UNION ALL

SELECT
    'confirmation'   AS kind,
    confirmation_id  AS id,
    inserted_at,
    created_at,
    instrument,
    price,
    volume,
    fee,
    currency,
    trader,
    broker,
    -1               AS sort_order
FROM external_confirmations

ORDER BY inserted_at ASC, sort_order ASC, id ASC
"""


def event_stream_from_db(conn) -> Iterator[dict]:
    """
    Yield events in inserted_at order from PostgreSQL.
    Produces the same dict structure as loader.event_stream so the
    Reconciler can consume either source transparently.
    """
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(_STREAM_SQL)
        for row in cur:
            yield {
                "kind":        row["kind"],
                "id":          int(row["id"]),
                "inserted_at": row["inserted_at"],
                "created_at":  row["created_at"],
                "instrument":  str(row["instrument"]).strip(),
                "price":       float(row["price"]),
                "volume":      int(row["volume"]),
                "fee":         float(row["fee"]),
                "currency":    str(row["currency"]).strip(),
                "trader":      str(row["trader"]).strip(),
                "broker":      str(row["broker"]).strip(),
                "raw":         dict(row),
            }


# ──────────────────────────────────────────────────────────────────────────────
# Result persistence
# ──────────────────────────────────────────────────────────────────────────────

_INSERT_RESULT_SQL = """
    INSERT INTO reconciliation_results
        (run_id, run_at, status, trade_id, confirmation_id,
         triggered_at, reason,
         instrument, currency, price, volume, fee, trader, broker)
    VALUES
        (%(run_id)s, %(run_at)s, %(status)s, %(trade_id)s, %(confirmation_id)s,
         %(triggered_at)s, %(reason)s,
         %(instrument)s, %(currency)s, %(price)s, %(volume)s, %(fee)s,
         %(trader)s, %(broker)s)
"""


class ResultPersister:
    """
    Wraps the DB connection and buffers result rows for efficient batch insert.
    Call flush() at end-of-run to write everything.
    """

    def __init__(self, conn, run_id: str | None = None):
        self._conn = conn
        self._run_id = run_id or str(uuid.uuid4())
        self._run_at = datetime.now(timezone.utc)
        self._buffer: list[dict] = []

    @property
    def run_id(self) -> str:
        return self._run_id

    def set_connection(self, conn) -> None:
        """Replace the underlying DB connection after a reconnect."""
        self._conn = conn

    def save(self, result: dict) -> None:
        """Buffer a reconciliation result dict for DB insertion."""
        # Pick economic fields from whichever event is available
        evt = result.get("trade_event") or result.get("conf_event") or {}
        self._buffer.append({
            "run_id":          self._run_id,
            "run_at":          self._run_at,
            "status":          result["status"],
            "trade_id":        result.get("trade_id"),
            "confirmation_id": result.get("confirmation_id"),
            "triggered_at":    result.get("triggered_at"),
            "reason":          result.get("reason", ""),
            "instrument":      evt.get("instrument"),
            "currency":        evt.get("currency"),
            "price":           evt.get("price"),
            "volume":          evt.get("volume"),
            "fee":             evt.get("fee"),
            "trader":          evt.get("trader"),
            "broker":          evt.get("broker"),
        })

    def flush(self) -> int:
        """Write buffered results to DB. Returns number of rows inserted."""
        if not self._buffer:
            return 0
        try:
            with self._conn.cursor() as cur:
                psycopg2.extras.execute_batch(cur, _INSERT_RESULT_SQL, self._buffer)
            self._conn.commit()
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass
            raise
        count = len(self._buffer)
        self._buffer.clear()
        return count


# ──────────────────────────────────────────────────────────────────────────────
# Convenience query helpers (for inspection / debugging)
# ──────────────────────────────────────────────────────────────────────────────

def count_rows(conn) -> dict:
    """Return row counts for all three tables."""
    with conn.cursor() as cur:
        counts = {}
        for table in ("internal_trades", "external_confirmations", "reconciliation_results"):
            cur.execute(f"SELECT COUNT(*) FROM {table}")
            counts[table] = cur.fetchone()[0]
    return counts
