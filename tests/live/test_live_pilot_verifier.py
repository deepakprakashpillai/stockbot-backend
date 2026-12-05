from io import BytesIO

import pytest

from app.application.live.evidence_export import write_evidence
from app.domain.live.values import canonical_hash
from scripts.verify_live_pilot import verify


def test_fixture_pilot_verifies_exact_ledger_and_rejects_tampering():
    body = {"scope": "TEST_FIXTURE"}
    policy = {
        "id": "paper-policy",
        "version": "1",
        "hash": canonical_hash(body),
        "fixture_only": True,
    }
    definition = {"policies": {"PAPER": policy | {"body": body}}}
    definition_hash = canonical_hash(definition)
    rows = [
        (
            "trial",
            {
                "id": "trial",
                "mode": "PAPER",
                "state": "STOPPED",
                "cursor": 30,
                "definition_hash": definition_hash,
                "algorithm_version_id": "model2",
            },
        ),
        ("policy", policy | {"kind": "PAPER"}),
        ("account", {"starting_capital": "500000", "cash": "500110", "currency": "INR"}),
        (
            "position",
            {
                "id": "position",
                "entry_intent_id": "opened",
                "exit_intent_id": "closed",
                "status": "CLOSED",
                "realized_gross": "130",
                "realized_net": "110",
            },
        ),
    ]
    for name, action, date, buy, sell in (
        ("opened", "ENTRY", "2026-11-23", "5", "10"),
        ("closed", "EXIT", "2026-11-24", "8", "4"),
    ):
        rows.append(
            (
                "intent",
                {
                    "id": name,
                    "decision_id": name,
                    "position_id": "position",
                    "action": action,
                    "state": "FILLED",
                    "activation_sequence": 2,
                    "legs_hash": "b" * 64,
                },
            )
        )
        for i, entry_side in enumerate(("SELL", "BUY", "SELL", "BUY")):
            side = entry_side if action == "ENTRY" else ("SELL" if entry_side == "BUY" else "BUY")
            rows.append(
                (
                    "fill",
                    {
                        "intent_id": name,
                        "leg_ordinal": i,
                        "stream_id": "stream",
                        "book_sequence": 4 + i,
                        "instrument_key": f"FIXTURE|{i}",
                        "side": side,
                        "units": 65,
                        "price": buy if side == "BUY" else sell,
                        "filled_at": f"{date}T09:00:00Z",
                        "simulator_version": "fixture",
                    },
                )
            )
    for offset, intent, amounts in (
        (0, "opened", ("650", "-325", "650", "-325", "0")),
        (5, "closed", ("-520", "260", "-520", "260", "-20")),
    ):
        rows.extend(
            (
                "ledger",
                {
                    "sequence": offset + ordinal + 1,
                    "intent_id": intent,
                    "ordinal": ordinal,
                    "kind": "FEE" if ordinal == 4 else "CASH_FLOW",
                    "amount": amount,
                },
            )
            for ordinal, amount in enumerate(amounts)
        )
    output = BytesIO()
    write_evidence(output, rows, start=1, end=30)
    evidence = output.getvalue()
    report = {
        "id": "trial",
        "sequence": 30,
        "definition_hash": definition_hash,
        "definition": definition,
        "mode": "PAPER",
        "fixture_only": True,
        "actual_execution": False,
        "paper": {
            "simulated": True,
            "reconciled": True,
            "currency": "INR",
            "cash": "500110",
            "starting_capital": "500000",
            "costs": "20",
            "realized_gross": "130",
            "realized_net": "110",
            "closed_positions": 1,
            "open_positions": 0,
            "unresolved_positions": 0,
        },
    }
    assert verify(report, evidence)["status"] == "FIXTURE_LEDGER_VERIFIED"
    with pytest.raises(ValueError, match="fixture status"):
        verify(report | {"fixture_only": False}, evidence)
    output = BytesIO()
    write_evidence(output, [item for item in rows if item[0] != "policy"], start=1, end=30)
    with pytest.raises(ValueError, match="pinned policies"):
        verify(report, output.getvalue())
    with pytest.raises(ValueError, match="checksum"):
        verify(report, evidence.replace(b'"amount":"650"', b'"amount":"660"'))
    with pytest.raises(ValueError, match="cash"):
        verify(report | {"paper": report["paper"] | {"cash": "500111"}}, evidence)
    changed = [
        (section, row | {"price": "12"})
        if section == "fill" and row["intent_id"] == "opened"
        else (section, row)
        for section, row in rows
    ]
    output = BytesIO()
    write_evidence(output, changed, start=1, end=30)
    with pytest.raises(ValueError, match="fills"):
        verify(report, output.getvalue())

    # Two offsetting ledger changes preserve overall cash and P&L.
    changed = [
        (section, row | {"amount": str(int(row["amount"]) + {0: 10, 1: -10}[row["ordinal"]])})
        if section == "ledger" and row["intent_id"] == "opened" and row["ordinal"] in {0, 1}
        else (section, row)
        for section, row in rows
    ]
    output = BytesIO()
    write_evidence(output, changed, start=1, end=30)
    with pytest.raises(ValueError, match="fills"):
        verify(report, output.getvalue())
