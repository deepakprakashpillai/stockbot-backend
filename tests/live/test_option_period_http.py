"""HTTP period serialization and reconciliation failures without PostgreSQL."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.api.v1 import option_trials
from tests.live.test_option_api import client_for
from tests.live.test_option_execution import NOW
from tests.live.test_option_period_reporting import overnight
from tests.live.test_option_strategy import binding_for


def context(monkeypatch):
    session = MagicMock()
    trial = SimpleNamespace(
        id=uuid4(),
        state="RUNNING",
        reason=None,
        revision=4,
        cursor=13,
        definition_hash="a" * 64,
    )
    monkeypatch.setattr(option_trials, "owned_trial", lambda *a, **k: (trial, object()))
    report = MagicMock(
        return_value=(
            binding_for(),
            SimpleNamespace(available_at=NOW, position=None),
            SimpleNamespace(state=SimpleNamespace(account=overnight())),
            SimpleNamespace(initialized=True),
            {},
        )
    )
    monkeypatch.setattr(option_trials, "report_context", report)
    return client_for(session), session, trial, report


def test_period_and_expiry_responses_preserve_decimal_values_and_evidence(monkeypatch):
    client, session, trial, report = context(monkeypatch)
    path = f"/api/v1/option-trials/{trial.id}/report"
    response = client.get(path + "/period?from_day=2026-12-01&to_day=2026-12-01")
    assert response.status_code == 200, response.text
    body = response.json()
    assert Decimal(body["totals"]["realized_net"]) == 125
    assert Decimal(body["totals"]["cash_flow"]) == -525
    assert body["closed_trades"][0]["method"] == "QUOTE_EXIT"
    assert body["trial"]["fixture_only"] and not body["trial"]["counted_trial"]
    expiry = client.get(path + "/expiry?group_by=ISO_WEEK")
    assert expiry.status_code == 200, expiry.text
    assert expiry.json()["report_kind"] == "EXPIRY_CYCLE"
    assert Decimal(expiry.json()["totals"]["realized_net"]) == 125
    assert report.call_count == 2
    session.commit.assert_not_called()


@pytest.mark.parametrize(
    "query",
    [
        "from_day=2026-12-01&to_day=2026-11-30",
        "from_day=2026-01-01&to_day=2027-01-02",
        "from_day=2026-11-30&to_day=2026-12-01&group_by=MONTH",
    ],
)
def test_invalid_period_is_rejected_before_reading_financial_evidence(monkeypatch, query):
    client, session, trial, report = context(monkeypatch)
    assert client.get(f"/api/v1/option-trials/{trial.id}/report/period?{query}").status_code == 422
    report.assert_not_called()
    session.commit.assert_not_called()


def test_corrupt_account_cannot_publish_partial_period_report(monkeypatch):
    client, session, trial, report = context(monkeypatch)
    report.side_effect = ValueError("private-ledger-evidence")
    for suffix in ("/expiry", "/period?from_day=2026-11-30&to_day=2026-12-01"):
        response = client.get(f"/api/v1/option-trials/{trial.id}/report{suffix}")
        assert response.status_code == 409
        assert "private-ledger-evidence" not in response.text
    session.commit.assert_not_called()
