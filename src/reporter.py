"""
reporter.py
-----------
Formats reconciliation results into:
  - Human-readable log lines (printed to stdout and written to output/run.log)
  - Machine-readable JSON (written to output/results.json)
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from src.event_logger import get_logger
from src.alarm import get_alarm_manager

OUTPUT_DIR = Path(__file__).parent.parent / "output"

# ANSI colours for terminal (gracefully degraded)
_GREEN  = "\033[92m"
_RED    = "\033[91m"
_YELLOW = "\033[93m"
_CYAN   = "\033[96m"
_RESET  = "\033[0m"


def _fmt_ts(ts) -> str:
    if ts is None:
        return "N/A"
    if hasattr(ts, "strftime"):
        return ts.strftime("%Y-%m-%d %H:%M:%S")
    return str(ts)


class Reporter:
    def __init__(self, report_start=None, report_end=None):
        OUTPUT_DIR.mkdir(exist_ok=True)
        self._log_path = OUTPUT_DIR / "run.log"
        self._json_path = OUTPUT_DIR / "results.json"
        self._final_summary_path = OUTPUT_DIR / "final_summary.json"
        self._report_start = self._parse_period_ts(report_start)
        self._report_end = self._parse_period_ts(report_end)
        self._log_lines: list[str] = []
        self._records: list[dict] = []
        self._elog = get_logger()     # structured event logger
        self._alarms = get_alarm_manager()  # real-time alarm system

        # Build the run header explicitly to avoid accidental string multiplication.
        header = "\n".join([
            "=" * 72,
            "  BROKER TRADES RECONCILIATION ENGINE — RUN REPORT",
            f"  Generated : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "=" * 72,
        ])
        self._write_log(header)

    # ------------------------------------------------------------------
    # Public
    # ------------------------------------------------------------------

    def handle_result(self, result: dict) -> None:
        """Receives a result dict from the Reconciler and formats it."""
        status = result["status"]

        if status == "PROCESSED":
            self._processed(result)
        elif status in ("UNMATCHED", "SLA_BREACH"):
            self._unmatched_trade(result)
        elif status in ("UNCONFIRMED_CONFIRMATION", "SLA_BREACH_CONFIRMATION"):
            self._unmatched_conf(result)
        elif status == "AMBIGUOUS":
            self._ambiguous(result)
        elif status == "POST_PROCESSED_UPDATE":
            self._post_processed_update(result)
        else:
            self._generic(result)

        self._records.append(self._to_json_record(result))

    def finalize(self) -> None:
        """Write output files."""
        summary = self._build_summary()
        final_summary = self._build_final_summary()
        self._write_log("\n" + summary)
        self._write_log("\n" + self._format_final_summary(final_summary))
        print("\n" + summary)
        print("\n" + self._format_final_summary(final_summary))

        # Flush log
        with open(self._log_path, "w", encoding="utf-8") as f:
            f.write("\n".join(self._log_lines))

        # Flush JSON
        with open(self._json_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "generated_at": datetime.now().isoformat(),
                    "total": len(self._records),
                    "results": self._records,
                },
                f,
                indent=2,
                default=str,
            )

        with open(self._final_summary_path, "w", encoding="utf-8") as f:
            json.dump(final_summary, f, indent=2, default=str)

        print(f"\n📄 Log    : {self._log_path}")
        print(f"📊 JSON   : {self._json_path}")
        print(f"📌 Final  : {self._final_summary_path}")

    # ------------------------------------------------------------------
    # Formatters
    # ------------------------------------------------------------------

    def _processed(self, r: dict) -> None:
        t, c = r["trade_event"], r["conf_event"]
        self._elog.trade_processed(t, c, r["triggered_at"])
        line = (
            f"{_GREEN}[PROCESSED]{_RESET}  "
            f"trade {t['id']:>6}  ←→  confirmation {c['id']:>6}  |  "
            f"{t['instrument']:<12} {t['currency']} {t['price']:>8.2f} "
            f"x {t['volume']:>5}  |  "
            f"trader={t['trader']}  broker={t['broker']}"
        )
        self._write_log(self._strip_ansi(line))
        print(line)

    def _unmatched_trade(self, r: dict) -> None:
        t = r["trade_event"]
        if r["status"] == "SLA_BREACH":
            self._elog.trade_sla_breach(t, r["triggered_at"], r["reason"])
            self._alarms.recon_sla_breach(
                t["id"], t["instrument"], t["trader"], t["broker"], r["reason"]
            )
            tag = "SLA_BREACH "
        else:
            self._elog.trade_unmatched(t, r["triggered_at"], r["reason"])
            self._alarms.recon_unmatched(
                t["id"], t["instrument"], t["trader"], t["broker"], r["reason"]
            )
            tag = "UNMATCHED  "
        line = (
            f"{_RED}[{tag}]{_RESET}  "
            f"trade {t['id']:>6}  |  "
            f"{t['instrument']:<12} {t['currency']} {t['price']:>8.2f} "
            f"x {t['volume']:>5}  |  "
            f"trader={t['trader']}  broker={t['broker']}\n"
            f"             ↳  {r['reason']}"
        )
        self._write_log(self._strip_ansi(line))
        print(line)

    def _unmatched_conf(self, r: dict) -> None:
        c = r["conf_event"]
        if r["status"] == "SLA_BREACH_CONFIRMATION":
            self._elog.conf_sla_breach(c, r["triggered_at"], r["reason"])
            self._alarms.recon_sla_breach_conf(
                c["id"], c["instrument"], c["trader"], c["broker"], r["reason"]
            )
            tag = "SLA_BREACH_CONF"
        else:
            self._elog.conf_orphan(c, r["triggered_at"], r["reason"])
            self._alarms.recon_orphan_conf(
                c["id"], c["instrument"], c["trader"], c["broker"], r["reason"]
            )
            tag = "ORPHAN_CONF    "
        line = (
            f"{_YELLOW}[{tag}]{_RESET}  "
            f"confirmation {c['id']:>6}  |  "
            f"{c['instrument']:<12} {c['currency']} {c['price']:>8.2f} "
            f"x {c['volume']:>5}  |  "
            f"trader={c['trader']}  broker={c['broker']}\n"
            f"             ↳  {r['reason']}"
        )
        self._write_log(self._strip_ansi(line))
        print(line)

    def _ambiguous(self, r: dict) -> None:
        if r["trade_event"]:
            obj = r["trade_event"]
            kind = "trade"
            label = f"trade {obj['id']:>6}"
        else:
            obj = r["conf_event"]
            kind = "confirmation"
            label = f"confirmation {obj['id']:>6}"
        self._elog.trade_ambiguous(obj, kind, r["triggered_at"], r["reason"])
        self._alarms.recon_ambiguous(obj["id"], kind, obj["instrument"], r["reason"])
        line = (
            f"{_CYAN}[AMBIGUOUS     ]{_RESET}  "
            f"{label}  |  "
            f"{obj['instrument']:<12} {obj['currency']} {obj['price']:>8.2f} "
            f"x {obj['volume']:>5}\n"
            f"             ↳  {r['reason']}"
        )
        self._write_log(self._strip_ansi(line))
        print(line)

    def _post_processed_update(self, r: dict) -> None:
        obj = r["trade_event"] or r["conf_event"]
        kind = obj["kind"]
        label = "trade" if kind == "trade" else "confirmation"
        self._elog.post_processed_update(obj, r["triggered_at"], r["reason"])
        self._alarms.recon_post_processed_update(
            obj["id"], kind, obj["instrument"], obj["trader"], obj["broker"], r["reason"]
        )
        line = (
            f"{_RED}[POST_PROCESSED_UPDATE]{_RESET}  "
            f"{label} {obj['id']:>6}  |  "
            f"{obj['instrument']:<12} {obj['currency']} {obj['price']:>8.2f} "
            f"x {obj['volume']:>5}  |  "
            f"trader={obj['trader']}  broker={obj['broker']}\n"
            f"             ↳  {r['reason']}"
        )
        self._write_log(self._strip_ansi(line))
        print(line)

    def _generic(self, r: dict) -> None:
        line = f"[{r['status']}]  {r['reason']}"
        self._write_log(line)
        print(line)

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------

    def _build_summary(self) -> str:
        from collections import Counter
        counts = Counter(r["status"] for r in self._records)
        lines = [
            "=" * 72,
            "  SUMMARY",
            "=" * 72,
            f"  Total results emitted : {len(self._records)}",
            f"  PROCESSED             : {counts.get('PROCESSED', 0)}",
            f"  SLA_BREACH (trades)   : {counts.get('SLA_BREACH', 0)}",
            f"  SLA_BREACH (confs)    : {counts.get('SLA_BREACH_CONFIRMATION', 0)}",
            f"  AMBIGUOUS             : {counts.get('AMBIGUOUS', 0)}",
            f"  DATA_QUALITY errors   : {counts.get('DATA_QUALITY_ERROR', 0)}",
            f"  POST_PROCESSED updates: {counts.get('POST_PROCESSED_UPDATE', 0)}",
            f"  UNMATCHED (trades)    : {counts.get('UNMATCHED', 0)}",
            f"  ORPHAN confirmations  : {counts.get('UNCONFIRMED_CONFIRMATION', 0)}",
            "=" * 72,
        ]
        return "\n".join(lines)

    def _build_final_summary(self) -> dict:
        """
        Build a current-state report from the audit-style result stream.
        The period filter is applied to result triggered_at timestamps.
        """
        records = [
            r for r in self._records
            if self._record_in_period(r)
        ]
        by_entity: dict[tuple[str, int], list[dict]] = defaultdict(list)
        for idx, record in enumerate(records):
            for entity_key in self._entity_keys(record):
                by_entity[entity_key].append({**record, "_order": idx})

        final_entities = []
        changed_entities = []
        changed_trades = []
        total_status_changes = 0

        for entity_key, history in sorted(by_entity.items(), key=lambda item: item[0]):
            history.sort(key=lambda r: (self._triggered_at_for_sort(r), r["_order"]))
            terminal_history = self._history_until_processed(history)
            compact_history = [
                {
                    "status": r["status"],
                    "triggered_at": r["triggered_at"],
                    "trade_id": r["trade_id"],
                    "confirmation_id": r["confirmation_id"],
                    "reason": r["reason"],
                }
                for r in terminal_history
            ]
            final = terminal_history[-1]
            status_changes = self._count_status_changes(terminal_history)
            total_status_changes += status_changes
            summary_row = {
                "entity_type": entity_key[0],
                "entity_id": entity_key[1],
                "trade_id": final["trade_id"],
                "confirmation_id": final["confirmation_id"],
                "final_status": final["status"],
                "status_changes": status_changes,
                "history": compact_history,
            }
            final_entities.append(summary_row)
            if status_changes:
                changed_entities.append(summary_row)
                if entity_key[0] == "trade":
                    changed_trades.append(summary_row)

        final_counts = self._build_final_outcome_counts(final_entities)

        return {
            "generated_at": datetime.now().isoformat(),
            "period": {
                "field": "triggered_at",
                "start": self._report_start.isoformat() if self._report_start else None,
                "end": self._report_end.isoformat() if self._report_end else None,
            },
            "audit_results_considered": len(records),
            "entities": len(final_entities),
            "counting_note": (
                "PROCESSED is counted as matched trade/confirmation pairs; "
                "other statuses are counted as single final outcomes. "
                "Outcome counts do not sum to Entities summarized because a processed pair contains two entities."
            ),
            "final_status_counts": dict(sorted(final_counts.items())),
            "status_changes": {
                "total": total_status_changes,
                "entities_with_changes": len(changed_entities),
                "trades_with_changes": len(changed_trades),
                "trades": changed_trades,
                "entities": changed_entities,
            },
            "final_results": final_entities,
        }

    @staticmethod
    def _format_final_summary(final_summary: dict) -> str:
        lines = [
            "=" * 72,
            "  FINAL STATUS SUMMARY",
            "=" * 72,
            f"  Period field              : {final_summary['period']['field']}",
            f"  Period start              : {final_summary['period']['start'] or 'BEGINNING'}",
            f"  Period end                : {final_summary['period']['end'] or 'END'}",
            f"  Audit results considered  : {final_summary['audit_results_considered']}",
            f"  Entities summarized       : {final_summary['entities']}",
            f"  Status changes            : {final_summary['status_changes']['total']}",
            f"  Entities with changes     : {final_summary['status_changes']['entities_with_changes']}",
            f"  Trades with changes       : {final_summary['status_changes']['trades_with_changes']}",
            "  Final outcome counts:",
        ]
        lines.append(f"  Counting note             : {final_summary['counting_note']}")
        if final_summary["final_status_counts"]:
            for status, count in final_summary["final_status_counts"].items():
                lines.append(f"    {status:<28}: {count}")
        else:
            lines.append("    (none)")

        changed = final_summary["status_changes"]["entities"]
        if changed:
            lines.append("  Entities with status changes:")
            for entity in changed:
                lines.append(
                    "    "
                    f"{entity['entity_type']} {entity['entity_id']} "
                    f"trade={entity['trade_id']} conf={entity['confirmation_id']} "
                    f"changes={entity['status_changes']} final={entity['final_status']}"
                )
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _write_log(self, line: str) -> None:
        self._log_lines.append(line)

    @staticmethod
    def _strip_ansi(s: str) -> str:
        import re
        return re.sub(r"\033\[[0-9;]*m", "", s)

    @staticmethod
    def _parse_period_ts(value):
        if value in (None, ""):
            return None
        if isinstance(value, datetime):
            return value.replace(tzinfo=None)
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        return parsed.replace(tzinfo=None)

    def _record_in_period(self, record: dict) -> bool:
        triggered_at = self._parse_period_ts(record["triggered_at"])
        if self._report_start and triggered_at < self._report_start:
            return False
        if self._report_end and triggered_at > self._report_end:
            return False
        return True

    @staticmethod
    def _triggered_at_for_sort(record: dict):
        return Reporter._parse_period_ts(record["triggered_at"]) or datetime.min

    @staticmethod
    def _entity_keys(record: dict) -> list[tuple[str, int]]:
        keys = []
        if record.get("trade_id") is not None:
            keys.append(("trade", int(record["trade_id"])))
        if record.get("confirmation_id") is not None:
            keys.append(("confirmation", int(record["confirmation_id"])))
        return keys

    @staticmethod
    def _count_status_changes(history: list[dict]) -> int:
        changes = 0
        previous = None
        for record in history:
            status = record["status"]
            if previous is not None and status != previous:
                changes += 1
            previous = status
        return changes

    @staticmethod
    def _history_until_processed(history: list[dict]) -> list[dict]:
        terminal = []
        for record in history:
            terminal.append(record)
            if record["status"] == "PROCESSED":
                break
        return terminal

    @staticmethod
    def _build_final_outcome_counts(final_entities: list[dict]) -> dict[str, int]:
        counts: dict[str, int] = defaultdict(int)
        processed_pairs: set[tuple[int, int]] = set()

        for entity in final_entities:
            status = entity["final_status"]
            if status == "PROCESSED":
                processed_pairs.add((entity["trade_id"], entity["confirmation_id"]))
            else:
                counts[status] += 1

        if processed_pairs:
            counts["PROCESSED"] = len(processed_pairs)
        return counts

    @staticmethod
    def _to_json_record(r: dict) -> dict:
        def _evt(e):
            if e is None:
                return None
            return {k: str(v) if hasattr(v, "strftime") else v
                    for k, v in e.items() if k != "raw"}

        return {
            "status": r["status"],
            "trade_id": r["trade_id"],
            "confirmation_id": r["confirmation_id"],
            "triggered_at": _fmt_ts(r["triggered_at"]),
            "trade": _evt(r.get("trade_event")),
            "confirmation": _evt(r.get("conf_event")),
            "reason": r["reason"],
        }

    def _fmt_ts(self, ts) -> str:
        return _fmt_ts(ts)
