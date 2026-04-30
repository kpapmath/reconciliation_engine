"""
alarm.py
--------
Real-time dummy alarm system for the Reconciliation Engine.

Every alarm is:
  1. Printed immediately to stdout with a distinct visual banner.
  2. Appended to output/alarms.log (append-only, survives restarts).
  3. Passed to every registered Notifier (stub implementations for
     Slack, PagerDuty, and email are included; replace the stubs with
     real HTTP calls to make this production-ready).

Alarm severity levels
~~~~~~~~~~~~~~~~~~~~~
  CRITICAL  System crash, data loss risk, irrecoverable state.
  HIGH      SLA breach, unmatched trade, orphan confirmation.
  MEDIUM    Ambiguous match, SLA breach on confirmation side.
  LOW       Engine restart, graceful shutdown, informational.

Alarm categories
~~~~~~~~~~~~~~~~
  RECONCILIATION   Triggered by a reconciliation result.
  SYSTEM           Triggered by engine lifecycle events.

Usage
~~~~~
    from src.alarm import get_alarm_manager
    alarms = get_alarm_manager()

    # Reconciliation alarms (called from reporter.py)
    alarms.recon_sla_breach(trade_id, instrument, trader, broker, reason)
    alarms.recon_ambiguous(record_id, kind, instrument, reason)
    alarms.recon_unmatched(trade_id, instrument, trader, broker, reason)
    alarms.recon_orphan_conf(conf_id, instrument, trader, broker, reason)

    # System alarms (called from event_logger.py)
    alarms.system_restart(reason)
    alarms.system_crash(exc)
    alarms.system_interrupt()
    alarms.system_terminate()
"""

from __future__ import annotations

import json
import os
import traceback
from datetime import datetime
from pathlib import Path
from typing import Optional, cast

_OUTPUT_DIR = Path(__file__).parent.parent / "output"
_ALARM_LOG  = _OUTPUT_DIR / "alarms.log"

# ── ANSI colours ──────────────────────────────────────────────────────────────
_RED    = "\033[91m"
_ORANGE = "\033[93m"
_YELLOW = "\033[33m"
_BLUE   = "\033[94m"
_BOLD   = "\033[1m"
_RESET  = "\033[0m"

_LEVEL_COLOUR = {
    "CRITICAL": _RED    + _BOLD,
    "HIGH":     _RED,
    "MEDIUM":   _ORANGE,
    "LOW":      _BLUE,
}

_LEVEL_ICON = {
    "CRITICAL": "🔴",
    "HIGH":     "🟠",
    "MEDIUM":   "🟡",
    "LOW":      "🔵",
}


# ──────────────────────────────────────────────────────────────────────────────
# Notifier interface — swap stubs for real implementations
# ──────────────────────────────────────────────────────────────────────────────

class BaseNotifier:
    """Override send() to integrate with a real alerting backend."""
    name: str = "base"

    def send(self, alarm: dict) -> None:
        raise NotImplementedError


class SlackNotifier(BaseNotifier):
    """
    Stub: posts a message to a Slack channel via Incoming Webhook.
    To activate set SLACK_WEBHOOK_URL in the environment.
    """
    name = "slack"

    def __init__(self):
        self._webhook = os.environ.get("SLACK_WEBHOOK_URL", "")

    def send(self, alarm: dict) -> None:
        if not self._webhook:
            # Not configured — skip silently
            return
        # --- production implementation ---
        # import urllib.request, json as _json
        # payload = json.dumps({"text": self._format(alarm)}).encode()
        # req = urllib.request.Request(self._webhook, data=payload,
        #                              headers={"Content-Type": "application/json"})
        # urllib.request.urlopen(req, timeout=5)
        print(f"  [SLACK stub] would POST to {self._webhook[:40]}…  alarm={alarm['alarm_id']}")

    def _format(self, alarm: dict) -> str:
        icon = _LEVEL_ICON.get(alarm["level"], "⚠️")
        return (
            f"{icon} *[{alarm['level']}] {alarm['category']} — {alarm['code']}*\n"
            f"> {alarm['message']}\n"
            f"_alarm_id: {alarm['alarm_id']}  fired_at: {alarm['fired_at']}_"
        )


class PagerDutyNotifier(BaseNotifier):
    """
    Stub: creates a PagerDuty incident via Events API v2.
    To activate set PAGERDUTY_ROUTING_KEY in the environment.
    """
    name = "pagerduty"

    def __init__(self):
        self._key = os.environ.get("PAGERDUTY_ROUTING_KEY", "")

    def send(self, alarm: dict) -> None:
        if not self._key:
            return
        # --- production implementation ---
        # severity_map = {"CRITICAL": "critical", "HIGH": "error",
        #                 "MEDIUM": "warning", "LOW": "info"}
        # payload = {
        #     "routing_key": self._key,
        #     "event_action": "trigger",
        #     "dedup_key": alarm["alarm_id"],
        #     "payload": {
        #         "summary": alarm["message"],
        #         "severity": severity_map.get(alarm["level"], "warning"),
        #         "source": "recon-engine",
        #         "custom_details": alarm,
        #     },
        # }
        print(f"  [PAGERDUTY stub] would trigger incident  alarm={alarm['alarm_id']}")


class EmailNotifier(BaseNotifier):
    """
    Stub: sends an email alert via SMTP.
    To activate set ALERT_EMAIL_TO in the environment.
    """
    name = "email"

    def __init__(self):
        self._to = os.environ.get("ALERT_EMAIL_TO", "")

    def send(self, alarm: dict) -> None:
        if not self._to:
            return
        # --- production implementation ---
        # import smtplib, email.mime.text as _mime
        # msg = _mime.MIMEText(json.dumps(alarm, indent=2, default=str))
        # msg["Subject"] = f"[RECON ALARM] [{alarm['level']}] {alarm['code']}"
        # msg["From"] = "recon-engine@yourdomain.com"
        # msg["To"] = self._to
        # with smtplib.SMTP("localhost") as s:
        #     s.send_message(msg)
        print(f"  [EMAIL stub] would send to {self._to}  alarm={alarm['alarm_id']}")


# ──────────────────────────────────────────────────────────────────────────────
# AlarmManager
# ──────────────────────────────────────────────────────────────────────────────

class AlarmManager:
    """
    Central alarm manager.  Call fire() directly or use the
    domain-specific helpers (recon_*, system_*).
    """

    def __init__(self):
        _OUTPUT_DIR.mkdir(exist_ok=True)
        self._notifiers: list[BaseNotifier] = [
            SlackNotifier(),
            PagerDutyNotifier(),
            EmailNotifier(),
        ]
        self._alarm_count = 0
        self._live_mode: bool = False

    def enable_live_mode(self) -> None:
        """Enable alarm firing.  Must be called when entering live mode."""
        self._live_mode = True

    def disable_live_mode(self) -> None:
        """Disable alarm firing (offline / batch mode)."""
        self._live_mode = False

    # ── Core dispatcher ───────────────────────────────────────────────────────

    def fire(
        self,
        *,
        level: str,
        category: str,
        code: str,
        message: str,
        payload: dict | None = None,
    ) -> dict:
        """
        Fire an alarm.  Writes to console + alarms.log + all notifiers.
        Returns the alarm dict.  No-op in offline/batch mode.
        """
        if not self._live_mode:
            return {}
        self._alarm_count += 1
        alarm = {
            "alarm_id":  f"ALARM-{self._alarm_count:04d}",
            "fired_at":  datetime.now().isoformat(),
            "level":     level,
            "category":  category,
            "code":      code,
            "message":   message,
            "payload":   payload or {},
        }

        self._print(alarm)
        self._log(alarm)

        for notifier in self._notifiers:
            try:
                notifier.send(alarm)
            except Exception as e:
                print(f"  ⚠️  Notifier '{notifier.name}' failed: {e}")

        return alarm

    # ── Reconciliation alarms ─────────────────────────────────────────────────

    def recon_sla_breach(
        self, trade_id: int, instrument: str, trader: str, broker: str, reason: str
    ) -> None:
        self.fire(
            level="HIGH",
            category="RECONCILIATION",
            code="SLA_BREACH",
            message=(
                f"Trade {trade_id} ({instrument}) has exceeded the 2-hour SLA "
                f"with no matching confirmation. "
                f"Trader: {trader} | Broker: {broker}. "
                f"ACTION REQUIRED: contact {broker} immediately."
            ),
            payload={"trade_id": trade_id, "instrument": instrument,
                     "trader": trader, "broker": broker, "detail": reason},
        )

    def recon_sla_breach_conf(
        self, conf_id: int, instrument: str, trader: str, broker: str, reason: str
    ) -> None:
        self.fire(
            level="MEDIUM",
            category="RECONCILIATION",
            code="SLA_BREACH_CONF",
            message=(
                f"Confirmation {conf_id} ({instrument}) has exceeded the 2-hour SLA "
                f"with no matching internal trade. "
                f"Trader: {trader} | Broker: {broker}. "
                f"ACTION REQUIRED: verify with {trader} that the trade was booked."
            ),
            payload={"confirmation_id": conf_id, "instrument": instrument,
                     "trader": trader, "broker": broker, "detail": reason},
        )

    def recon_ambiguous(
        self, record_id: int, kind: str, instrument: str, reason: str
    ) -> None:
        self.fire(
            level="MEDIUM",
            category="RECONCILIATION",
            code="AMBIGUOUS_MATCH",
            message=(
                f"{kind.capitalize()} {record_id} ({instrument}) matched multiple "
                f"candidates — cannot auto-resolve. "
                f"MANUAL REVIEW REQUIRED: {reason}"
            ),
            payload={"record_id": record_id, "kind": kind,
                     "instrument": instrument, "detail": reason},
        )

    def recon_unmatched(
        self, trade_id: int, instrument: str, trader: str, broker: str, reason: str
    ) -> None:
        self.fire(
            level="HIGH",
            category="RECONCILIATION",
            code="UNMATCHED_TRADE",
            message=(
                f"Trade {trade_id} ({instrument}) reached end-of-stream with NO "
                f"confirmation ever received. "
                f"Trader: {trader} | Broker: {broker}. "
                f"ACTION REQUIRED: escalate to Operations."
            ),
            payload={"trade_id": trade_id, "instrument": instrument,
                     "trader": trader, "broker": broker, "detail": reason},
        )

    def recon_orphan_conf(
        self, conf_id: int, instrument: str, trader: str, broker: str, reason: str
    ) -> None:
        self.fire(
            level="MEDIUM",
            category="RECONCILIATION",
            code="ORPHAN_CONFIRMATION",
            message=(
                f"Confirmation {conf_id} ({instrument}) has no matching internal trade "
                f"at end of stream. Possible duplicate or missing booking. "
                f"Trader: {trader} | Broker: {broker}. "
                f"ACTION REQUIRED: verify with {trader}."
            ),
            payload={"confirmation_id": conf_id, "instrument": instrument,
                     "trader": trader, "broker": broker, "detail": reason},
        )

    def recon_post_processed_update(
        self,
        record_id: int,
        kind: str,
        instrument: str,
        trader: str,
        broker: str,
        reason: str,
    ) -> None:
        self.fire(
            level="HIGH",
            category="RECONCILIATION",
            code="POST_PROCESSED_UPDATE",
            message=(
                f"{kind.capitalize()} {record_id} ({instrument}) received an update after it was already processed. "
                f"Processed records are terminal and cannot be changed. "
                f"Trader: {trader} | Broker: {broker}. "
                f"ACTION REQUIRED: investigate the duplicate or late source-system update."
            ),
            payload={
                "record_id": record_id,
                "kind": kind,
                "instrument": instrument,
                "trader": trader,
                "broker": broker,
                "detail": reason,
            },
        )

    # ── System alarms ─────────────────────────────────────────────────────────

    def system_restart(self, reason: str) -> None:
        self.fire(
            level="LOW",
            category="SYSTEM",
            code="ENGINE_RESTART",
            message=(
                f"Reconciliation engine has restarted. "
                f"Reason: {reason}. "
                f"NOTE: no data loss — engine uses idempotent ingestion."
            ),
            payload={"reason": reason},
        )

    def system_crash(self, exc: BaseException) -> None:
        self.fire(
            level="CRITICAL",
            category="SYSTEM",
            code="ENGINE_CRASH",
            message=(
                f"Reconciliation engine CRASHED with "
                f"{type(exc).__name__}: {exc}. "
                f"IMMEDIATE ACTION REQUIRED: check logs and restart."
            ),
            payload={
                "exception_type": type(exc).__name__,
                "exception_msg":  str(exc),
                "traceback":      traceback.format_exc(),
            },
        )

    def system_interrupt(self) -> None:
        self.fire(
            level="LOW",
            category="SYSTEM",
            code="ENGINE_INTERRUPT",
            message=(
                "Reconciliation engine received SIGINT (Ctrl-C). "
                "Run may be incomplete — check output/run.log."
            ),
        )

    def system_terminate(self) -> None:
        self.fire(
            level="LOW",
            category="SYSTEM",
            code="ENGINE_TERMINATE",
            message=(
                "Reconciliation engine received SIGTERM (graceful shutdown). "
                "Run may be incomplete — check output/run.log."
            ),
        )

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _print(self, alarm: dict) -> None:
        colour = _LEVEL_COLOUR.get(alarm["level"], "")
        icon   = _LEVEL_ICON.get(alarm["level"], "⚠️")
        width  = 72
        border = "═" * width
        print(
            f"\n{colour}{border}{_RESET}\n"
            f"{colour}{icon}  ALARM  [{alarm['alarm_id']}]  "
            f"[{alarm['level']}]  [{alarm['category']}]  {alarm['code']}{_RESET}\n"
            f"  {alarm['fired_at']}\n"
            f"  {alarm['message']}\n"
            f"{colour}{border}{_RESET}"
        )

    def _log(self, alarm: dict) -> None:
        line = json.dumps(alarm, default=str) + "\n"
        with open(_ALARM_LOG, "a", encoding="utf-8") as f:
            f.write(line)


# ──────────────────────────────────────────────────────────────────────────────
# Module-level singleton
# ──────────────────────────────────────────────────────────────────────────────

_instance: Optional[AlarmManager] = None


def get_alarm_manager() -> AlarmManager:
    global _instance
    if _instance is None:
        _instance = AlarmManager()
    return cast(AlarmManager, _instance)
