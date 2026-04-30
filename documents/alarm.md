# `src/alarm.py` — Real-Time Alarm System

## Plain-English Summary

`alarm.py` is the **alerting system**. Whenever something goes wrong — a trade is unmatched, the database goes down, or the engine crashes — this module immediately notifies the Operations team through multiple channels simultaneously.

Think of it like the fire alarm system in an office building. When a smoke detector triggers (a reconciliation problem occurs), it:
1. Rings the alarm bell (prints to the console)
2. Records it in the fire log (writes to `output/alarms.log`)
3. Calls the fire brigade (sends to Slack, PagerDuty, or email)

> **Critical rule:** Alarms only fire in **live mode**. In offline (batch) mode the alarm manager is fully initialised but all calls are silent no-ops. This prevents false positives during historical data processing.

---

## Live Mode Gate

```python
def fire(self, *, level, category, code, message, payload=None) -> dict:
    if not self._live_mode:
        return {}   # ← silent no-op in offline mode
    ...
```

| Method | Effect |
|--------|--------|
| `enable_live_mode()` | Alarms start firing. Called by `LiveEngine.run()` at startup. |
| `disable_live_mode()` | Alarms go silent again. Called by `LiveEngine._shutdown()` at stop. |

---

## Alarm Severity Levels

| Level | Icon | Colour | When used |
|-------|------|--------|-----------|
| `CRITICAL` | 🔴 | Red + bold | Engine crash, database unreachable |
| `HIGH` | 🟠 | Red | SLA breach on a trade, application stalled |
| `MEDIUM` | 🟡 | Orange | SLA breach on confirmation, ambiguous match, orphan confirmation |
| `LOW` | 🔵 | Blue | Engine restart, graceful shutdown |

---

## Alarm Categories

| Category | Used for |
|----------|---------|
| `RECONCILIATION` | Matching and SLA outcomes |
| `SYSTEM` | Engine lifecycle and infrastructure |

---

## Console Output Example

When an alarm fires, a bold banner is printed immediately:

```
════════════════════════════════════════════════════════════════════════
🟠  ALARM  [ALARM-0003]  [HIGH]  [RECONCILIATION]  SLA_BREACH
  2026-04-22T21:11:38.529409
  Trade 3961 (TESLA) has exceeded the 2-hour SLA with no matching confirmation.
  Trader: Alice | Broker: MegaBroker. ACTION REQUIRED: contact MegaBroker immediately.
════════════════════════════════════════════════════════════════════════
```

---

## Log File Format (`output/alarms.log`)

Each alarm is appended as a JSON line:

```json
{
  "alarm_id":  "ALARM-0003",
  "fired_at":  "2026-04-22T21:11:38.529409",
  "level":     "HIGH",
  "category":  "RECONCILIATION",
  "code":      "SLA_BREACH",
  "message":   "Trade 3961 (TESLA) has exceeded the 2-hour SLA ...",
  "payload":   {
    "trade_id": 3961,
    "instrument": "TESLA",
    "trader": "Alice",
    "broker": "MegaBroker",
    "detail": "Trade 3961 (TESLA, USD 890.0 x 200 ...) has been pending..."
  }
}
```

The file is append-only. Alarm IDs are sequential within a single run (`ALARM-0001`, `ALARM-0002`, ...).

---

## Reconciliation Alarm Helpers

These are called automatically by `reporter.py` — you do not call them directly in normal usage.

### `recon_sla_breach(trade_id, instrument, trader, broker, reason)`
- **Level:** HIGH
- **Code:** `SLA_BREACH`
- **When:** A trade has been waiting > 2 hours with no matching confirmation

```
"Trade 3961 (TESLA) has exceeded the 2-hour SLA with no matching confirmation.
 Trader: Alice | Broker: MegaBroker. ACTION REQUIRED: contact MegaBroker immediately."
```

### `recon_sla_breach_conf(conf_id, instrument, trader, broker, reason)`
- **Level:** MEDIUM
- **Code:** `SLA_BREACH_CONF`
- **When:** A confirmation has been waiting > 2 hours with no matching trade

### `recon_ambiguous(record_id, kind, instrument, reason)`
- **Level:** MEDIUM
- **Code:** `AMBIGUOUS_MATCH`
- **When:** Multiple match candidates — Operations must decide which is correct

### `recon_unmatched(trade_id, instrument, trader, broker, reason)`
- **Level:** HIGH
- **Code:** `UNMATCHED_TRADE`
- **When:** A trade reached end-of-stream with absolutely no confirmation ever received

### `recon_orphan_conf(conf_id, instrument, trader, broker, reason)`
- **Level:** MEDIUM
- **Code:** `ORPHAN_CONFIRMATION`
- **When:** A confirmation reached end-of-stream with no matching trade

### `recon_post_processed_update(record_id, kind, instrument, trader, broker, reason)`
- **Level:** HIGH
- **Code:** `POST_PROCESSED_UPDATE`
- **When:** A trade or confirmation update arrives after that entity already reached terminal `PROCESSED`

## System Alarm Helpers

Called automatically by `event_logger.py` and `live_engine.py`.

| Method | Level | Code | Trigger |
|--------|-------|------|---------|
| `system_restart(reason)` | LOW | `ENGINE_RESTART` | Previous log detected on startup |
| `system_interrupt()` | LOW | `ENGINE_INTERRUPT` | Ctrl-C received |
| `system_terminate()` | LOW | `ENGINE_TERMINATE` | SIGTERM received |
| `system_crash(exc)` | CRITICAL | `ENGINE_CRASH` | Unhandled exception |

---

## Notifier Backends

Three pluggable notifier stubs ship out of the box. Each checks for an environment variable — if not set, the notifier skips silently.

### `SlackNotifier`
```bash
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/XXX/YYY/ZZZ python main.py --mode live
```
Replace the stub with a real `urllib.request` POST to send alarm messages to a Slack channel.

### `PagerDutyNotifier`
```bash
PAGERDUTY_ROUTING_KEY=your_routing_key python main.py --mode live
```
Replace the stub with a POST to the PagerDuty Events API v2 to trigger incidents with automatic escalation.

### `EmailNotifier`
```bash
ALERT_EMAIL_TO=ops-team@yourfirm.com python main.py --mode live
```
Replace the stub with `smtplib.SMTP` to send email alerts.

**Adding a custom notifier:**

```python
from src.alarm import BaseNotifier, get_alarm_manager

class TeamsNotifier(BaseNotifier):
    name = "teams"

    def send(self, alarm: dict) -> None:
        # POST to a Microsoft Teams webhook
        pass

# Register it
mgr = get_alarm_manager()
mgr._notifiers.append(TeamsNotifier())
```

---

## Singleton Pattern

The module uses a module-level singleton so every part of the codebase shares the same `AlarmManager` instance:

```python
from src.alarm import get_alarm_manager

alarms = get_alarm_manager()   # always the same instance
alarms.fire(level="HIGH", category="RECONCILIATION", code="TEST", message="Hello")
```

This ensures alarm IDs are sequential across the entire run and only one file handle is used for `alarms.log`.

---

## Practical Example — Custom Direct Usage

```python
from src.alarm import get_alarm_manager

alarms = get_alarm_manager()
alarms.enable_live_mode()   # required — no-op otherwise

# Fire a custom alarm
alarms.fire(
    level    = "HIGH",
    category = "RECONCILIATION",
    code     = "RATE_SPIKE",
    message  = "Unusual number of SLA breaches detected in the last 5 minutes.",
    payload  = {"breach_count": 8, "threshold": 3},
)
```

---

## Technical Notes

- **Notifier failures are isolated.** If Slack is down, PagerDuty and email still fire. A warning is printed to stdout but the engine continues.
- **Log file is append-only.** Never truncated. Safe across restarts.
- **Thread safety:** `fire()` is called from the main thread. The alarm count increment is not protected by a lock — avoid calling from multiple threads simultaneously.
- **`fired_at`** uses `datetime.now()` (local time), not UTC. For production, consider `datetime.now(tz=timezone.utc).isoformat()`.
