import csv
import io
import json
from decimal import Decimal
from uuid import uuid4

import pytest

from app.application.live.option_daily_export import MIN_RETENTION_YEARS, write_daily_audit
from app.domain.live.values import canonical_hash

SCOPE = {
    "trial_id": "test-trial",
    "model": "MODEL6",
    "index": "NIFTY",
    "configuration": "6A",
    "shadow": False,
    "fixture_only": True,
}


def test_daily_export_separates_manual_fills_and_official_settlement_with_hashes():
    rows = [
        (
            "operator_or_alert",
            {
                "event_time": "2026-11-30T10:00:00Z",
                "payload": {"reason": "Manual, paper exit\nsecond line"},
            },
        ),
        ("fill", {"position_id": uuid4(), "price": Decimal("12.50"), "simulated": True}),
        ("settlement", {"realized_net": Decimal("-350.25"), "filled": False}),
    ]
    output = io.StringIO()
    assert write_daily_audit(output, rows, scope=SCOPE) == 3
    saved = list(csv.DictReader(io.StringIO(output.getvalue())))
    assert [row["record_type"] for row in saved] == ["operator_or_alert", "fill", "settlement"]
    for row in saved:
        payload = json.loads(row["payload_json"])
        assert row["content_hash"] == canonical_hash(payload)
    assert json.loads(saved[1]["payload_json"])["price"] == "12.50"
    assert json.loads(saved[2]["payload_json"])["filled"] is False
    assert MIN_RETENTION_YEARS == 3


@pytest.mark.parametrize(
    "configuration", ["=SUM(1,2)", "+formula", "-formula", "@formula", "  =formula"]
)
def test_daily_export_escapes_spreadsheet_formulas(configuration):
    output = io.StringIO()
    write_daily_audit(
        output, [("decision", {"value": "safe"})], scope=SCOPE | {"configuration": configuration}
    )
    row = next(csv.DictReader(io.StringIO(output.getvalue())))
    assert row["configuration"] == "'" + configuration


def test_daily_export_fails_explicitly_instead_of_silently_truncating():
    with pytest.raises(ValueError, match="row bound"):
        write_daily_audit(
            io.StringIO(), [("decision", {"i": n}) for n in range(3)], scope=SCOPE, max_rows=2
        )


@pytest.mark.parametrize("limit", [0, -1, 50001, True])
def test_invalid_export_bounds_are_rejected(limit):
    with pytest.raises(ValueError):
        write_daily_audit(io.StringIO(), [], scope=SCOPE, max_rows=limit)


def test_daily_export_has_a_byte_bound_as_well_as_a_row_bound(monkeypatch):
    monkeypatch.setattr("app.application.live.option_daily_export.MAX_BYTES", 1000)
    with pytest.raises(ValueError, match="byte bound"):
        write_daily_audit(io.StringIO(), [("decision", {"payload": "x" * 2000})], scope=SCOPE)
