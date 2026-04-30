"""
reconciler.py
-------------
Core reconciliation engine.

Processing model
~~~~~~~~~~~~~~~~
Events are consumed one-by-one in inserted_at order (simulating a live stream).

On each new event:
  1.  Sweep pending records up to the incoming event's inserted_at, so an SLA
      status is emitted before later events are processed.
  2.  If it is a CONFIRMATION  → try to match it against a pending TRADE.
    3.  If it is a TRADE         → try to match it against a pending CONFIRMATION.
    4.  If the event ID already reached PROCESSED, emit POST_PROCESSED_UPDATE.
        PROCESSED is terminal, so the event is not matched or queued.

Matching rules
~~~~~~~~~~~~~~
Two records match when ALL of the following agree:
  - instrument, price, volume, fee, currency, trader, broker  (exact)
  - created_at values fall within a 24-hour interval

Edge cases
~~~~~~~~~~
- Multiple candidates: choose the one whose created_at is closest to the
  incoming event's created_at.  Flag ambiguity if more than one candidate
  survives after tie-breaking.
- Duplicate internal trades: if two trades share the same economic terms on
  a rolling 24-hour interval, the engine logs the duplicate relationship. It
  either flags ambiguity or picks the closest candidate and leaves the other
  pending for SLA/final handling.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Callable

SLA_HOURS = 2
MATCH_FIELDS = ["instrument", "price", "volume", "fee", "currency", "trader", "broker"]


class Reconciler:
    def __init__(self, on_result: Callable[[dict], None]):
        """
        Parameters
        ----------
        on_result : callable
            Called with a result dict every time a status is produced.
            Result dict keys:
              status          : 'PROCESSED' | 'UNMATCHED' | 'AMBIGUOUS' |
                                'UNCONFIRMED_CONFIRMATION' | 'SLA_BREACH' |
                                'SLA_BREACH_CONFIRMATION' |
                                'DATA_QUALITY_ERROR' | 'POST_PROCESSED_UPDATE'
              trade_id        : int | None
              confirmation_id : int | None
              trade_event     : dict | None
              conf_event      : dict | None
              reason          : str
              triggered_at    : datetime  (inserted_at of the event that triggered this)
        """
        self._on_result = on_result
        # pending queues: id -> event dict
        self._pending_trades: dict[int, dict] = {}
        self._pending_confs: dict[int, dict] = {}
        # IDs whose SLA breach was already emitted. Keep them pending so a late
        # matching record can still supersede the earlier SLA status.
        self._sla_breached_trades: set[int] = set()
        self._sla_breached_confs: set[int] = set()
        # Once an entity is processed it is terminal: no later duplicate event
        # with the same ID can re-enter pending queues or emit another status.
        self._processed_trades: set[int] = set()
        self._processed_confs: set[int] = set()
        # All valid trades seen in this run, used for duplicate-economics logs.
        self._seen_trades: dict[int, dict] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def process(self, event: dict) -> None:
        """Process a single event from the stream."""
        # Emit any statuses due before this event is handled. This guarantees
        # a 13:00 pending trade gets an SLA status before a 15:00+ event is
        # processed.
        self._sweep_sla(event["inserted_at"])

        if self._is_processed_event(event):
            self._emit_post_processed_update(event)
            return

        # Data quality check: created_at must not be after inserted_at
        if event["created_at"] > event["inserted_at"]:
            self._emit(
                status="DATA_QUALITY_ERROR",
                trade_event=event if event["kind"] == "trade" else None,
                conf_event=event if event["kind"] == "confirmation" else None,
                triggered_at=event["inserted_at"],
                reason=(
                    f"{event['kind'].capitalize()} {event['id']} has created_at ({event['created_at']}) "
                    f"after inserted_at ({event['inserted_at']}). This indicates a data quality issue. "
                    f"Records cannot be logged before they are created."
                ),
            )
            return  # Skip further processing for invalid records

        if event["kind"] == "trade":
            self._log_duplicate_trade_economics(event)
            self._seen_trades[event["id"]] = event
            self._handle_trade(event)
        else:
            self._handle_confirmation(event)

    def flush(self, as_of) -> None:
        """
        Called at end-of-stream to emit final statuses for pending records that
        have not already emitted an SLA breach.
        """
        for trade in list(self._pending_trades.values()):
            if trade["id"] not in self._sla_breached_trades:
                self._emit(
                    status="UNMATCHED",
                    trade_event=trade,
                    conf_event=None,
                    triggered_at=as_of,
                    reason=(
                        f"Trade {trade['id']} ({trade['instrument']}) was never matched "
                        f"by a broker confirmation. No confirmation found with identical "
                        f"economic terms on {trade['created_at'].date()}."
                    ),
                )
            del self._pending_trades[trade["id"]]
            self._sla_breached_trades.discard(trade["id"])

        for conf in list(self._pending_confs.values()):
            if conf["id"] not in self._sla_breached_confs:
                self._emit(
                    status="UNCONFIRMED_CONFIRMATION",
                    trade_event=None,
                    conf_event=conf,
                    triggered_at=as_of,
                    reason=(
                        f"Confirmation {conf['id']} ({conf['instrument']}) has no "
                        f"matching internal trade. It may be a duplicate, a mis-booking, "
                        f"or a trade the desk forgot to record."
                    ),
                )
            del self._pending_confs[conf["id"]]
            self._sla_breached_confs.discard(conf["id"])

    def sweep(self, as_of) -> None:
        """
        Run the SLA sweep without finalizing pending records.
        This is used by live mode so unmatched items can survive across polls
        until they either breach the SLA or eventually match.
        """
        self._sweep_sla(as_of)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _handle_trade(self, trade: dict) -> None:
        candidates = self._find_candidates(trade, self._pending_confs)

        if not candidates:
            self._pending_trades[trade["id"]] = trade
            return

        best, ambiguous = self._pick_best(trade, candidates)

        if ambiguous:
            # Keep trade pending and flag ambiguity – ops must resolve manually
            self._pending_trades[trade["id"]] = trade
            conf_ids = [c["id"] for c in candidates]
            self._emit(
                status="AMBIGUOUS",
                trade_event=trade,
                conf_event=None,
                triggered_at=trade["inserted_at"],
                reason=(
                    f"Trade {trade['id']} ({trade['instrument']}) has MULTIPLE "
                    f"matching confirmations: {conf_ids}. "
                    f"Operations should verify which confirmation belongs to this trade "
                    f"and remove the duplicate."
                ),
            )
        else:
            del self._pending_confs[best["id"]]
            self._sla_breached_confs.discard(best["id"])
            self._mark_processed(trade, best)
            self._emit(
                status="PROCESSED",
                trade_event=trade,
                conf_event=best,
                triggered_at=trade["inserted_at"],
                reason="",
            )

    def _handle_confirmation(self, conf: dict) -> None:
        candidates = self._find_candidates(conf, self._pending_trades)

        if not candidates:
            self._pending_confs[conf["id"]] = conf
            return

        best, ambiguous = self._pick_best(conf, candidates)

        if ambiguous:
            self._pending_confs[conf["id"]] = conf
            trade_ids = [c["id"] for c in candidates]
            self._emit(
                status="AMBIGUOUS",
                trade_event=None,
                conf_event=conf,
                triggered_at=conf["inserted_at"],
                reason=(
                    f"Confirmation {conf['id']} ({conf['instrument']}) matches "
                    f"MULTIPLE internal trades: {trade_ids}. "
                    f"This may indicate duplicate trade bookings. "
                    f"Operations should identify the correct trade and cancel the duplicate."
                ),
            )
        else:
            del self._pending_trades[best["id"]]
            self._sla_breached_trades.discard(best["id"])
            self._mark_processed(best, conf)
            self._emit(
                status="PROCESSED",
                trade_event=best,
                conf_event=conf,
                triggered_at=conf["inserted_at"],
                reason="",
            )

    def _find_candidates(self, event: dict, pool: dict[int, dict]) -> list[dict]:
        """Return valid candidates for event."""
        candidates = []
        for other in pool.values():
            if not self._within_24_hours(event["created_at"], other["created_at"]):
                continue
            if all(
                self._field_eq(event[f], other[f]) for f in MATCH_FIELDS
            ):
                candidates.append(other)
        return candidates

    @staticmethod
    def _within_24_hours(a, b) -> bool:
        return abs((a - b).total_seconds()) <= 24 * 60 * 60

    def _is_processed_event(self, event: dict) -> bool:
        if event["kind"] == "trade":
            return event["id"] in self._processed_trades
        return event["id"] in self._processed_confs

    def _mark_processed(self, trade: dict, conf: dict) -> None:
        self._processed_trades.add(trade["id"])
        self._processed_confs.add(conf["id"])

    def _emit_post_processed_update(self, event: dict) -> None:
        kind = event["kind"]
        noun = "Trade" if kind == "trade" else "Confirmation"
        self._emit(
            status="POST_PROCESSED_UPDATE",
            trade_event=event if kind == "trade" else None,
            conf_event=event if kind == "confirmation" else None,
            triggered_at=event["inserted_at"],
            reason=(
                f"{noun} {event['id']} received an update after it was already PROCESSED. "
                f"PROCESSED is terminal, so this update was rejected and did not change reconciliation state."
            ),
        )

    @staticmethod
    def _field_eq(a, b) -> bool:
        """Exact equality; floats compared to 4 decimal places to avoid fp noise."""
        if isinstance(a, float) and isinstance(b, float):
            return round(a, 4) == round(b, 4)
        return a == b

    def _log_duplicate_trade_economics(self, trade: dict) -> None:
        duplicates = self._find_duplicate_trades(trade)
        if not duplicates:
            return

        from src.event_logger import get_logger
        get_logger().trade_duplicate_economics(trade, duplicates, trade["inserted_at"])

    def _find_duplicate_trades(self, trade: dict) -> list[dict]:
        duplicates = []
        for other in self._seen_trades.values():
            if other["id"] == trade["id"]:
                continue
            if not self._within_less_than_24_hours(trade["created_at"], other["created_at"]):
                continue
            if all(self._field_eq(trade[f], other[f]) for f in MATCH_FIELDS):
                duplicates.append(other)
        return duplicates

    @staticmethod
    def _pick_best(event: dict, candidates: list[dict]) -> tuple[dict, bool]:
        """
        Choose the candidate whose created_at is closest to event's created_at.
        Returns (best_candidate, is_ambiguous).
        is_ambiguous is True when two or more candidates are equally close.
        """
        def delta(c):
            return abs((c["created_at"] - event["created_at"]).total_seconds())

        sorted_cands = sorted(candidates, key=delta)
        best = sorted_cands[0]
        ambiguous = len(sorted_cands) > 1 and delta(sorted_cands[1]) == delta(best)
        return best, ambiguous

    @staticmethod
    def _within_less_than_24_hours(a, b) -> bool:
        return abs((a - b).total_seconds()) < 24 * 60 * 60

    def _sweep_sla(self, now) -> None:
        """Emit SLA statuses for pending records that have exceeded the SLA window."""
        cutoff = now - timedelta(hours=SLA_HOURS)

        for trade_id in list(self._pending_trades.keys()):
            trade = self._pending_trades[trade_id]
            if trade["inserted_at"] <= cutoff and trade_id not in self._sla_breached_trades:
                self._emit(
                    status="SLA_BREACH",
                    trade_event=trade,
                    conf_event=None,
                    triggered_at=now,
                    reason=(
                        f"Trade {trade['id']} ({trade['instrument']}, "
                        f"{trade['currency']} {trade['price']} x {trade['volume']}, "
                        f"trader={trade['trader']}, broker={trade['broker']}) "
                        f"has been pending for more than {SLA_HOURS}h without a matching "
                        f"confirmation. Last check at {now}. "
                        f"Possible causes: confirmation not yet sent by broker, "
                        f"data entry error, or trade not agreed. "
                        f"ACTION: contact {trade['broker']} to obtain confirmation."
                    ),
                )
                self._sla_breached_trades.add(trade_id)

        for conf_id in list(self._pending_confs.keys()):
            conf = self._pending_confs[conf_id]
            if conf["inserted_at"] <= cutoff and conf_id not in self._sla_breached_confs:
                self._emit(
                    status="SLA_BREACH_CONFIRMATION",
                    trade_event=None,
                    conf_event=conf,
                    triggered_at=now,
                    reason=(
                        f"Confirmation {conf['id']} ({conf['instrument']}, "
                        f"{conf['currency']} {conf['price']} x {conf['volume']}, "
                        f"trader={conf['trader']}, broker={conf['broker']}) "
                        f"has been pending for more than {SLA_HOURS}h without a matching "
                        f"internal trade. "
                        f"Possible causes: trader has not booked the trade yet, "
                        f"or the confirmation contains incorrect terms. "
                        f"ACTION: verify with {conf['trader']} that the trade was booked."
                    ),
                )
                self._sla_breached_confs.add(conf_id)

    def _emit(self, *, status, trade_event, conf_event, triggered_at, reason) -> None:
        self._on_result(
            {
                "status": status,
                "trade_id": trade_event["id"] if trade_event else None,
                "confirmation_id": conf_event["id"] if conf_event else None,
                "trade_event": trade_event,
                "conf_event": conf_event,
                "triggered_at": triggered_at,
                "reason": reason,
            }
        )
