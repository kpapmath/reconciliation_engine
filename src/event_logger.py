"""
event_logger.py
---------------
Centralised structured event logger for the Reconciliation Engine.

Writes to:
  output/events.log   — append-only, persists across restarts
  stdout              — live tail during a run

Log categories
~~~~~~~~~~~~~~
  [TRADE_INGESTED]       A new record was read from internal_trades
  [CONF_INGESTED]        A new record was read from external_confirmations
  [TRADE_DUPLICATE_ECONOMICS]
                         Trade has same economics as an earlier trade within 24h
  [ENGINE_START]         The reconciliation engine started a run
  [ENGINE_STOP]          The engine finished cleanly
  [ENGINE_RESTART]       The engine detected it is resuming after a previous run
  [ENGINE_INTERRUPT]     SIGINT received (Ctrl-C)
  [ENGINE_TERMINATE]     SIGTERM received (OS / container stop)
  [ENGINE_CRASH]         An unhandled exception caused the engine to exit
  [RECON_POST_PROCESSED_UPDATE]
                         Update arrived after terminal PROCESSED status

Usage
~~~~~
    from src.event_logger import get_logger
    log = get_logger()
    log.trade_ingested(event)
    log.conf_ingested(event)
    log.engine_start(trades_path, confs_path)
    log.engine_stop(total_events)
    log.engine_restart(reason)
    log.engine_interrupt()
    log.engine_terminate()
    log.engine_crash(exc)
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional, cast

_OUTPUT_DIR = Path(__file__).parent.parent / "output"
_LOG_FILE = _OUTPUT_DIR / "events.log"

# Max 5 MB per file, keep 3 rotated backups
_MAX_BYTES = 5 * 1024 * 1024
_BACKUP_COUNT = 3

_LOGGER_NAME = "recon.events"


# ──────────────────────────────────────────────────────────────────────────────
# Internal logging setup
# ──────────────────────────────────────────────────────────────────────────────

def _build_logger() -> logging.Logger:
    _OUTPUT_DIR.mkdir(exist_ok=True)

    logger = logging.getLogger(_LOGGER_NAME)
    if logger.handlers:
        # Already initialised (e.g. during testing)
        return logger

    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    fmt = logging.Formatter(
        fmt="%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Rotating file handler — append mode so history survives restarts
    fh = RotatingFileHandler(
        _LOG_FILE,
        mode="a",
        maxBytes=_MAX_BYTES,
        backupCount=_BACKUP_COUNT,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    fh.setLevel(logging.DEBUG)

    # Console handler
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    ch.setLevel(logging.INFO)

    logger.addHandler(fh)
    logger.addHandler(ch)

    return logger


# ──────────────────────────────────────────────────────────────────────────────
# Structured message helpers
# ──────────────────────────────────────────────────────────────────────────────

def _event_summary(event: dict) -> str:
    """One-line summary of a trade / confirmation event dict."""
    return (
        f"id={event['id']}  "
        f"instrument={event['instrument']}  "
        f"price={event['price']}  "
        f"volume={event['volume']}  "
        f"fee={event['fee']}  "
        f"currency={event['currency']}  "
        f"trader={event['trader']}  "
        f"broker={event['broker']}  "
        f"created_at={event['created_at']}  "
        f"inserted_at={event['inserted_at']}"
    )


def _json_event(category: str, payload: dict) -> str:
    """Compact JSON line appended after the human-readable entry."""
    return "  JSON=" + json.dumps({"category": category, **payload}, default=str)


# ──────────────────────────────────────────────────────────────────────────────
# Public facade
# ──────────────────────────────────────────────────────────────────────────────

class EventLogger:
    """Thin facade over the Python logger; one instance per process."""

    def __init__(self):
        self._log = _build_logger()

    # ── ingestion events ──────────────────────────────────────────────────────

    def trade_ingested(self, event: dict) -> None:
        msg = f"[TRADE_INGESTED]    {_event_summary(event)}"
        self._log.info(msg)
        self._log.debug(_json_event("TRADE_INGESTED", {
            "trade_id": event["id"],
            "instrument": event["instrument"],
            "price": event["price"],
            "volume": event["volume"],
            "fee": event["fee"],
            "currency": event["currency"],
            "trader": event["trader"],
            "broker": event["broker"],
            "created_at": str(event["created_at"]),
            "inserted_at": str(event["inserted_at"]),
        }))

    def conf_ingested(self, event: dict) -> None:
        msg = f"[CONF_INGESTED]     {_event_summary(event)}"
        self._log.info(msg)
        self._log.debug(_json_event("CONF_INGESTED", {
            "confirmation_id": event["id"],
            "instrument": event["instrument"],
            "price": event["price"],
            "volume": event["volume"],
            "fee": event["fee"],
            "currency": event["currency"],
            "trader": event["trader"],
            "broker": event["broker"],
            "created_at": str(event["created_at"]),
            "inserted_at": str(event["inserted_at"]),
        }))

    def trade_duplicate_economics(self, trade: dict, duplicates: list[dict], triggered_at) -> None:
        """Trade has the same economic terms as earlier trades within 24 hours."""
        duplicate_ids = [d["id"] for d in duplicates]
        closest = min(
            duplicates,
            key=lambda d: abs((d["created_at"] - trade["created_at"]).total_seconds()),
        )
        msg = (
            f"[TRADE_DUPLICATE_ECONOMICS]  "
            f"trade_id={trade['id']}  duplicate_trade_ids={duplicate_ids}  "
            f"closest_trade_id={closest['id']}  "
            f"instrument={trade['instrument']}  "
            f"currency={trade['currency']}  price={trade['price']}  "
            f"volume={trade['volume']}  fee={trade['fee']}  "
            f"trader={trade['trader']}  broker={trade['broker']}  "
            f"created_at={trade['created_at']}  inserted_at={trade['inserted_at']}  "
            f"triggered_at={triggered_at}  "
            f"reason='Trade {trade['id']} has the same economics as existing trade(s) "
            f"{duplicate_ids} within 24 hours. Reconciliation will use normal matching rules: "
            f"closest created_at wins if unique; equal closest candidates become AMBIGUOUS.'"
        )
        self._log.warning(msg)
        self._log.debug(_json_event("TRADE_DUPLICATE_ECONOMICS", {
            "trade_id": trade["id"],
            "duplicate_trade_ids": duplicate_ids,
            "closest_trade_id": closest["id"],
            "instrument": trade["instrument"],
            "currency": trade["currency"],
            "price": trade["price"],
            "volume": trade["volume"],
            "fee": trade["fee"],
            "trader": trade["trader"],
            "broker": trade["broker"],
            "created_at": str(trade["created_at"]),
            "inserted_at": str(trade["inserted_at"]),
            "triggered_at": str(triggered_at),
        }))

    # ── reconciliation result events ──────────────────────────────────────────

    def trade_processed(self, trade: dict, conf: dict, triggered_at) -> None:
        """Trade successfully matched with a broker confirmation."""
        msg = (
            f"[RECON_PROCESSED]         "
            f"trade_id={trade['id']}  confirmation_id={conf['id']}  "
            f"instrument={trade['instrument']}  "
            f"currency={trade['currency']}  price={trade['price']}  "
            f"volume={trade['volume']}  fee={trade['fee']}  "
            f"trader={trade['trader']}  broker={trade['broker']}  "
            f"trade_created_at={trade['created_at']}  "
            f"conf_created_at={conf['created_at']}  "
            f"triggered_at={triggered_at}"
        )
        self._log.info(msg)
        self._log.debug(_json_event("RECON_PROCESSED", {
            "trade_id": trade["id"],
            "confirmation_id": conf["id"],
            "instrument": trade["instrument"],
            "currency": trade["currency"],
            "price": trade["price"],
            "volume": trade["volume"],
            "fee": trade["fee"],
            "trader": trade["trader"],
            "broker": trade["broker"],
            "trade_created_at": str(trade["created_at"]),
            "conf_created_at": str(conf["created_at"]),
            "triggered_at": str(triggered_at),
        }))

    def trade_sla_breach(self, trade: dict, triggered_at, reason: str) -> None:
        """Internal trade exceeded the 2-hour SLA without a matching confirmation."""
        msg = (
            f"[RECON_SLA_BREACH]        "
            f"trade_id={trade['id']}  instrument={trade['instrument']}  "
            f"currency={trade['currency']}  price={trade['price']}  "
            f"volume={trade['volume']}  fee={trade['fee']}  "
            f"trader={trade['trader']}  broker={trade['broker']}  "
            f"inserted_at={trade['inserted_at']}  triggered_at={triggered_at}  "
            f"reason={reason!r}"
        )
        self._log.warning(msg)
        self._log.debug(_json_event("RECON_SLA_BREACH", {
            "trade_id": trade["id"],
            "instrument": trade["instrument"],
            "currency": trade["currency"],
            "price": trade["price"],
            "volume": trade["volume"],
            "fee": trade["fee"],
            "trader": trade["trader"],
            "broker": trade["broker"],
            "inserted_at": str(trade["inserted_at"]),
            "triggered_at": str(triggered_at),
            "reason": reason,
        }))

    def conf_sla_breach(self, conf: dict, triggered_at, reason: str) -> None:
        """Broker confirmation exceeded the 2-hour SLA without a matching trade."""
        msg = (
            f"[RECON_SLA_BREACH_CONF]   "
            f"confirmation_id={conf['id']}  instrument={conf['instrument']}  "
            f"currency={conf['currency']}  price={conf['price']}  "
            f"volume={conf['volume']}  fee={conf['fee']}  "
            f"trader={conf['trader']}  broker={conf['broker']}  "
            f"inserted_at={conf['inserted_at']}  triggered_at={triggered_at}  "
            f"reason={reason!r}"
        )
        self._log.warning(msg)
        self._log.debug(_json_event("RECON_SLA_BREACH_CONF", {
            "confirmation_id": conf["id"],
            "instrument": conf["instrument"],
            "currency": conf["currency"],
            "price": conf["price"],
            "volume": conf["volume"],
            "fee": conf["fee"],
            "trader": conf["trader"],
            "broker": conf["broker"],
            "inserted_at": str(conf["inserted_at"]),
            "triggered_at": str(triggered_at),
            "reason": reason,
        }))

    def trade_ambiguous(self, trade_or_conf: dict, kind: str, triggered_at, reason: str) -> None:
        """Multiple match candidates found — manual review required."""
        id_key = "trade_id" if kind == "trade" else "confirmation_id"
        msg = (
            f"[RECON_AMBIGUOUS]         "
            f"{id_key}={trade_or_conf['id']}  "
            f"instrument={trade_or_conf['instrument']}  "
            f"currency={trade_or_conf['currency']}  price={trade_or_conf['price']}  "
            f"volume={trade_or_conf['volume']}  "
            f"triggered_at={triggered_at}  "
            f"reason={reason!r}"
        )
        self._log.warning(msg)
        self._log.debug(_json_event("RECON_AMBIGUOUS", {
            id_key: trade_or_conf["id"],
            "instrument": trade_or_conf["instrument"],
            "currency": trade_or_conf["currency"],
            "price": trade_or_conf["price"],
            "volume": trade_or_conf["volume"],
            "triggered_at": str(triggered_at),
            "reason": reason,
        }))

    def trade_unmatched(self, trade: dict, triggered_at, reason: str) -> None:
        """Internal trade reached end-of-stream with no confirmation ever found."""
        msg = (
            f"[RECON_UNMATCHED]         "
            f"trade_id={trade['id']}  instrument={trade['instrument']}  "
            f"currency={trade['currency']}  price={trade['price']}  "
            f"volume={trade['volume']}  fee={trade['fee']}  "
            f"trader={trade['trader']}  broker={trade['broker']}  "
            f"inserted_at={trade['inserted_at']}  triggered_at={triggered_at}  "
            f"reason={reason!r}"
        )
        self._log.error(msg)
        self._log.debug(_json_event("RECON_UNMATCHED", {
            "trade_id": trade["id"],
            "instrument": trade["instrument"],
            "currency": trade["currency"],
            "price": trade["price"],
            "volume": trade["volume"],
            "fee": trade["fee"],
            "trader": trade["trader"],
            "broker": trade["broker"],
            "inserted_at": str(trade["inserted_at"]),
            "triggered_at": str(triggered_at),
            "reason": reason,
        }))

    def conf_orphan(self, conf: dict, triggered_at, reason: str) -> None:
        """Broker confirmation reached end-of-stream with no matching trade."""
        msg = (
            f"[RECON_ORPHAN_CONF]       "
            f"confirmation_id={conf['id']}  instrument={conf['instrument']}  "
            f"currency={conf['currency']}  price={conf['price']}  "
            f"volume={conf['volume']}  fee={conf['fee']}  "
            f"trader={conf['trader']}  broker={conf['broker']}  "
            f"inserted_at={conf['inserted_at']}  triggered_at={triggered_at}  "
            f"reason={reason!r}"
        )
        self._log.error(msg)
        self._log.debug(_json_event("RECON_ORPHAN_CONF", {
            "confirmation_id": conf["id"],
            "instrument": conf["instrument"],
            "currency": conf["currency"],
            "price": conf["price"],
            "volume": conf["volume"],
            "fee": conf["fee"],
            "trader": conf["trader"],
            "broker": conf["broker"],
            "inserted_at": str(conf["inserted_at"]),
            "triggered_at": str(triggered_at),
            "reason": reason,
        }))

    def post_processed_update(self, event: dict, triggered_at, reason: str) -> None:
        """A trade or confirmation update arrived after the entity was processed."""
        id_key = "trade_id" if event["kind"] == "trade" else "confirmation_id"
        msg = (
            f"[RECON_POST_PROCESSED_UPDATE]  "
            f"{id_key}={event['id']}  kind={event['kind']}  "
            f"instrument={event['instrument']}  "
            f"currency={event['currency']}  price={event['price']}  "
            f"volume={event['volume']}  fee={event['fee']}  "
            f"trader={event['trader']}  broker={event['broker']}  "
            f"inserted_at={event['inserted_at']}  triggered_at={triggered_at}  "
            f"reason={reason!r}"
        )
        self._log.error(msg)
        self._log.debug(_json_event("RECON_POST_PROCESSED_UPDATE", {
            id_key: event["id"],
            "kind": event["kind"],
            "instrument": event["instrument"],
            "currency": event["currency"],
            "price": event["price"],
            "volume": event["volume"],
            "fee": event["fee"],
            "trader": event["trader"],
            "broker": event["broker"],
            "inserted_at": str(event["inserted_at"]),
            "triggered_at": str(triggered_at),
            "reason": reason,
        }))

    # ── engine lifecycle events ───────────────────────────────────────────────

    def engine_start(self, trades_path: Path, confs_path: Path) -> None:
        self._log.info(
            f"[ENGINE_START]      "
            f"trades={trades_path}  confirmations={confs_path}  "
            f"pid={os.getpid()}  at={datetime.now().isoformat()}"
        )

    def engine_stop(self, total_events: int) -> None:
        self._log.info(
            f"[ENGINE_STOP]       "
            f"total_events_processed={total_events}  "
            f"at={datetime.now().isoformat()}"
        )

    def engine_restart(self, reason: str = "previous log file detected") -> None:
        self._log.warning(
            f"[ENGINE_RESTART]    "
            f"reason='{reason}'  "
            f"pid={os.getpid()}  at={datetime.now().isoformat()}  "
            f"NOTE: engine resumes — no double-counting will occur."
        )
        # Fire system alarm so Operations is notified immediately
        from src.alarm import get_alarm_manager
        get_alarm_manager().system_restart(reason)

    def engine_interrupt(self) -> None:
        self._log.warning(
            f"[ENGINE_INTERRUPT]  "
            f"SIGINT (Ctrl-C) received  "
            f"pid={os.getpid()}  at={datetime.now().isoformat()}  "
            f"NOTE: partial run — results may be incomplete."
        )
        from src.alarm import get_alarm_manager
        get_alarm_manager().system_interrupt()

    def engine_terminate(self) -> None:
        self._log.warning(
            f"[ENGINE_TERMINATE]  "
            f"SIGTERM received  "
            f"pid={os.getpid()}  at={datetime.now().isoformat()}  "
            f"NOTE: engine was stopped externally (OS / container shutdown)."
        )
        from src.alarm import get_alarm_manager
        get_alarm_manager().system_terminate()

    def engine_crash(self, exc: BaseException) -> None:
        self._log.critical(
            f"[ENGINE_CRASH]      "
            f"exception={type(exc).__name__}: {exc}  "
            f"pid={os.getpid()}  at={datetime.now().isoformat()}",
            exc_info=exc,
        )
        from src.alarm import get_alarm_manager
        get_alarm_manager().system_crash(exc)


# ──────────────────────────────────────────────────────────────────────────────
# Module-level singleton
# ──────────────────────────────────────────────────────────────────────────────

_instance: Optional[EventLogger] = None


def get_logger() -> EventLogger:
    """Return the process-wide EventLogger singleton."""
    global _instance
    if _instance is None:
        _instance = EventLogger()
    return cast(EventLogger, _instance)
