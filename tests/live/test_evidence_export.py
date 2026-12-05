import json
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from uuid import UUID

import pytest

from app.application.live.evidence_export import write_evidence
from app.domain.live.errors import LiveDomainError


def test_export_reconciles_cash_and_excludes_unselected_data():
    target = BytesIO()
    intent = UUID(int=1)
    rows = [
        ("account", {"starting_capital": Decimal(1000), "cash": Decimal(1020), "currency": "INR"}),
        (
            "policy",
            {
                "kind": "PAPER",
                "id": intent,
                "version": "1",
                "hash": "a" * 64,
                "fixture_only": True,
                "body": {"access_token": "excluded-marker"},
            },
        ),
        (
            "ledger",
            {
                "sequence": 1,
                "intent_id": intent,
                "ordinal": 0,
                "kind": "CASH_FLOW",
                "amount": Decimal(25),
                "notes": "excluded-marker",
            },
        ),
        (
            "ledger",
            {
                "sequence": 2,
                "intent_id": intent,
                "ordinal": 1,
                "kind": "FEE",
                "amount": Decimal(-5),
            },
        ),
    ]
    manifest = write_evidence(target, rows, start=1, end=9)
    payload = target.getvalue()
    content = payload.splitlines(keepends=True)
    assert b"excluded-marker" not in payload
    assert manifest["sha256"] == sha256(b"".join(content[:-1])).hexdigest()
    assert json.loads(content[-1])["row"] == manifest
    account = json.loads(content[0])["row"]
    exported_ledger = [Decimal(json.loads(line)["row"]["amount"]) for line in content[2:-1]]
    assert Decimal(account["starting_capital"]) + sum(exported_ledger) == Decimal(account["cash"])


def test_export_enforces_row_and_byte_bounds():
    row = ("account", {"starting_capital": Decimal(1), "cash": Decimal(1), "currency": "INR"})
    with pytest.raises(LiveDomainError, match="row limit"):
        write_evidence(BytesIO(), [row, row], start=1, end=2, max_rows=1)
    with pytest.raises(LiveDomainError, match="byte limit"):
        write_evidence(BytesIO(), [], start=1, end=2, max_bytes=1)
