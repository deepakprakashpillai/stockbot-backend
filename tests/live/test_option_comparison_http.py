from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.v1 import option_trials
from tests.live.test_option_api import client_for
from tests.live.test_option_execution import NOW
from tests.live.test_option_period_reporting import overnight
from tests.live.test_option_strategy import binding_for

PATH = "/api/v1/option-trials/reports/compare"


def context(monkeypatch):
    session = MagicMock()
    session.scalar.return_value = NOW
    ids = [uuid4(), uuid4()]
    trials = {
        identity: SimpleNamespace(
            id=identity,
            state="RUNNING",
            reason=None,
            revision=4,
            cursor=13,
            definition_hash="a" * 64,
        )
        for identity in ids
    }
    monkeypatch.setattr(
        option_trials, "owned_trial", lambda session, identity, owner: (trials[identity], object())
    )
    bindings = {identity: binding_for(shadow=n == 1) for n, identity in enumerate(ids)}
    reader = MagicMock(
        side_effect=lambda session, trial, instance: (
            bindings[trial.id],
            SimpleNamespace(available_at=NOW, position=None),
            SimpleNamespace(state=SimpleNamespace(account=overnight())),
            SimpleNamespace(initialized=True),
            {},
        )
    )
    monkeypatch.setattr(option_trials, "report_context", reader)
    body = {
        "trial_ids": [str(identity) for identity in ids],
        "from_day": "2026-11-30",
        "to_day": "2026-12-01",
    }
    client = client_for(session)
    client.headers["Origin"] = "http://localhost:5173"
    return client, session, body, reader, bindings


def test_comparison_serializes_separate_shadow_and_primary_results(monkeypatch):
    client, session, body, reader, _ = context(monkeypatch)
    response = client.post(PATH, json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert float(result["primary_totals"]["realized_net"]) == 125
    assert len(result["items"]) == 2 and result["items"][1]["trial"]["scope"]["shadow"]
    assert result["historical_comparison_status"] == "NOT_EVALUATED_NO_MATCHED_BASELINE"
    assert result["equity"] is None and not result["counted_trial"]
    assert reader.call_count == 2
    session.commit.assert_not_called()


def test_comparison_requires_authentication_before_database_access():
    db = MagicMock()
    response = client_for(db, authenticated=False).post(
        PATH,
        json={
            "trial_ids": [str(uuid4()), str(uuid4())],
            "from_day": "2026-11-30",
            "to_day": "2026-12-01",
        },
    )
    assert response.status_code == 401
    db.execute.assert_not_called()


@pytest.mark.parametrize("cause", ["duplicate", "range", "too_many", "owner_override"])
def test_comparison_rejects_invalid_selection_before_financial_reads(monkeypatch, cause):
    client, session, body, reader, _ = context(monkeypatch)
    if cause == "duplicate":
        body["trial_ids"] *= 2
    elif cause == "range":
        body["to_day"] = "2026-01-01"
    elif cause == "too_many":
        body["trial_ids"] = [str(uuid4()) for _ in range(9)]
    else:
        body["owner"] = "foreign"
    assert client.post(PATH, json=body).status_code == 422
    reader.assert_not_called()
    session.commit.assert_not_called()


def test_foreign_selection_hides_every_financial_result(monkeypatch):
    client, session, body, reader, _ = context(monkeypatch)

    def reject(*args):
        raise HTTPException(404, "Paper session was not found")

    monkeypatch.setattr(option_trials, "owned_trial", reject)
    assert client.post(PATH, json=body).status_code == 404
    reader.assert_not_called()
    session.commit.assert_not_called()


def test_cookie_post_requires_trusted_origin_even_for_read_only_comparison(monkeypatch):
    client, session, body, reader, _ = context(monkeypatch)
    del client.headers["Origin"]
    assert client.post(PATH, json=body).status_code == 403
    reader.assert_not_called()
    session.execute.assert_not_called()


@pytest.mark.parametrize("cause", ["corruption", "mixed_fixture"])
def test_unreconciled_or_mixed_provenance_results_cannot_be_combined(monkeypatch, cause):
    client, session, body, reader, bindings = context(monkeypatch)
    if cause == "corruption":
        reader.side_effect = ValueError("private-ledger")
    else:
        identity = next(iter(bindings))
        bindings[identity] = bindings[identity].model_copy(update={"fixture_only": False})
    response = client.post(PATH, json=body)
    assert response.status_code == 409 and "private-ledger" not in response.text
    session.commit.assert_not_called()
