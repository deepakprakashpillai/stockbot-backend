"""Verify the report and ledger portion of the Model 2 paper-pilot evidence."""

import argparse
import json
from collections import Counter
from datetime import datetime
from decimal import Decimal, DecimalException
from hashlib import sha256
from pathlib import Path
from typing import Any

from app.application.live.evidence_export import EXPORT_FIELDS, MAX_EXPORT_BYTES, MAX_EXPORT_ROWS
from app.domain.live.values import canonical_hash


def money(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise ValueError("Money must use exact decimal encoding")
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError("Invalid monetary value")
    return result


def verify(report: dict[str, Any], export: bytes) -> dict[str, object]:
    if len(export) > MAX_EXPORT_BYTES:
        raise ValueError("Evidence export exceeds its size limit")
    lines = export.splitlines(keepends=True)
    if not 1 <= len(lines) <= MAX_EXPORT_ROWS + 1:
        raise ValueError("Invalid evidence row count")
    terminal = json.loads(lines[-1])
    manifest = terminal["row"]
    if (
        terminal["section"] != "manifest"
        or manifest["schema"] != "stockbot.live-evidence.v1"
        or manifest["sha256"] != sha256(b"".join(lines[:-1])).hexdigest()
    ):
        raise ValueError("Evidence export checksum or version mismatch")
    sections: dict[str, list[dict[str, Any]]] = {}
    for line in lines[:-1]:
        item = json.loads(line)
        name, row = item["section"], item["row"]
        if name not in EXPORT_FIELDS or set(row) != set(EXPORT_FIELDS[name]):
            raise ValueError("Invalid evidence section or projection")
        sections.setdefault(name, []).append(row)
    if manifest["counts"] != {name: len(rows) for name, rows in sections.items()}:
        raise ValueError("Evidence export counts do not match its manifest")
    (trial,) = sections.get("trial", [])
    (account,) = sections.get("account", [])
    identities = {"id": "id", "sequence": "cursor", "definition_hash": "definition_hash"}
    if (
        trial["mode"] != "PAPER"
        or report["mode"] != "PAPER"
        or report.get("actual_execution") is not False
        or any(report[key] != trial[field] for key, field in identities.items())
    ):
        raise ValueError("Report and export must describe the same paper trial snapshot")
    definition = report["definition"]
    policies = definition["policies"]
    exported_policies = sections.get("policy", [])
    if (
        canonical_hash(definition) != trial["definition_hash"]
        or "PAPER" not in policies
        or len(exported_policies) != len(policies)
        or {row["kind"] for row in exported_policies} != set(policies)
        or any(
            type(row["fixture_only"]) is not bool
            or any(row[key] != policies[row["kind"]][key] for key in row if key != "kind")
            or canonical_hash(policies[row["kind"]]["body"]) != row["hash"]
            for row in exported_policies
        )
    ):
        raise ValueError("Report and export must match the trial's pinned policies")
    fixture = report.get("fixture_only")
    if type(fixture) is not bool or (
        not fixture and any(row["fixture_only"] for row in exported_policies)
    ):
        raise ValueError("Report and pinned policies disagree on fixture status")
    paper = report["paper"]
    ledger = sections.get("ledger", [])
    balance = money(account["starting_capital"]) + sum(
        (money(row["amount"]) for row in ledger), Decimal(0)
    )
    if (
        len({row["sequence"] for row in ledger}) != len(ledger)
        or paper.get("simulated") is not True
        or paper.get("reconciled") is not True
        or paper["currency"] != "INR"
        or account["currency"] != "INR"
        or money(paper["starting_capital"]) != money(account["starting_capital"])
        or balance != money(account["cash"])
        or balance != money(paper["cash"])
        or money(paper["costs"])
        != -sum((money(row["amount"]) for row in ledger if row["kind"] == "FEE"), Decimal(0))
    ):
        raise ValueError("Paper cash or fees do not reconcile")
    positions = sections.get("position", [])
    counts = Counter(row["status"] for row in positions)
    for status, field in (
        ("OPEN", "open_positions"),
        ("UNRESOLVED", "unresolved_positions"),
        ("CLOSED", "closed_positions"),
    ):
        if counts[status] != paper[field]:
            raise ValueError("Position counts do not reconcile")
    closed = [row for row in positions if row["status"] == "CLOSED"]
    if not closed:
        raise ValueError("A complete paper entry and exit are required")
    for field in ("realized_gross", "realized_net"):
        if money(paper[field]) != sum((money(row[field]) for row in closed), Decimal(0)):
            raise ValueError("Realized P&L does not reconcile")

    intent_rows = sections.get("intent", [])
    intents = {row["id"]: row for row in intent_rows}
    if len(intents) != len(intent_rows):
        raise ValueError("Duplicate paper intent")
    fills_by_intent: dict[str, list[dict[str, Any]]] = {}
    for row in sections.get("fill", []):
        fills_by_intent.setdefault(row["intent_id"], []).append(row)
    ledger_by_intent: dict[str, list[dict[str, Any]]] = {}
    for row in ledger:
        ledger_by_intent.setdefault(row["intent_id"], []).append(row)
    for position in closed:
        entry_id, exit_id = position["entry_intent_id"], position["exit_intent_id"]
        entry, exit_ = fills_by_intent.get(entry_id, []), fills_by_intent.get(exit_id, [])
        if any(
            len(fills) != 4
            or {row["leg_ordinal"] for row in fills} != {0, 1, 2, 3}
            or len({row["instrument_key"] for row in fills}) != 4
            or any(
                money(row["price"]) <= 0 or type(row["units"]) is not int or row["units"] <= 0
                for row in fills
            )
            for fills in (entry, exit_)
        ):
            raise ValueError("A closed Model 2 position requires four priced legs on each side")
        for intent_id, action in ((entry_id, "ENTRY"), (exit_id, "EXIT")):
            intent = intents[intent_id]
            if (intent["action"], intent["state"], intent["position_id"]) != (
                action,
                "FILLED",
                position["id"],
            ):
                raise ValueError("A fill is missing its corresponding paper intent")
        close_side = {"BUY": "SELL", "SELL": "BUY"}
        if {(row["instrument_key"], close_side[row["side"]], row["units"]) for row in entry} != {
            (row["instrument_key"], row["side"], row["units"]) for row in exit_
        } or max(datetime.fromisoformat(row["filled_at"]) for row in entry) >= min(
            datetime.fromisoformat(row["filled_at"]) for row in exit_
        ):
            raise ValueError("Entry and exit fill evidence does not match")
        gross = fees = Decimal(0)
        for intent_id, fills in ((entry_id, entry), (exit_id, exit_)):
            priced = {
                row["leg_ordinal"]: money(row["price"])
                * row["units"]
                * (-1 if row["side"] == "BUY" else 1)
                for row in fills
            }
            rows = ledger_by_intent.get(intent_id, [])
            cash_rows = [row for row in rows if row["kind"] == "CASH_FLOW"]
            fee_rows = [row for row in rows if row["kind"] == "FEE"]
            if (
                len(rows) != 5
                or len(cash_rows) != 4
                or priced != {row["ordinal"]: money(row["amount"]) for row in cash_rows}
                or len(fee_rows) != 1
                or fee_rows[0]["ordinal"] != 4
                or money(fee_rows[0]["amount"]) > 0
            ):
                raise ValueError("A paper intent's cash movements do not match its fills")
            gross += sum(priced.values(), Decimal(0))
            fees -= money(fee_rows[0]["amount"])
        if gross != money(position["realized_gross"]) or gross - fees != money(
            position["realized_net"]
        ):
            raise ValueError("Position P&L does not match its fills and fees")
    return {
        "status": "FIXTURE_LEDGER_VERIFIED" if fixture else "PAPER_LEDGER_VERIFIED",
        "trial_id": trial["id"],
        "closed_positions": len(closed),
        "cash": str(balance),
        "evidence_sha256": manifest["sha256"],
    }


def _read_bounded(path: Path) -> bytes:
    with path.open("rb") as source:
        data = source.read(MAX_EXPORT_BYTES + 1)
    if len(data) > MAX_EXPORT_BYTES:
        raise ValueError("Input exceeds the verifier's size limit")
    return data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="JSON from the authenticated trial report")
    parser.add_argument("evidence", type=Path, help="Checksummed JSON Lines evidence")
    args = parser.parse_args()
    try:
        result = verify(json.loads(_read_bounded(args.report)), _read_bounded(args.evidence))
    except (KeyError, OSError, TypeError, ValueError, DecimalException, RecursionError) as error:
        parser.exit(1, f"Pilot ledger verification failed ({type(error).__name__}).\n")
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
