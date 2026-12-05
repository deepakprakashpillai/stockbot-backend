from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.api.v1 import option_trials
from app.application.live.option_measurement import measure_inputs
from tests.live.test_option_api import client_for
from tests.live.test_option_assessment import sample
from tests.live.test_option_execution import NOW

PATH = "/api/v1/option-trials/reports/assessment"


def context(monkeypatch):
    members, baseline = sample()
    member = members[0]
    session = MagicMock()
    trial = SimpleNamespace(
        id=member.trial_id,
        state="RUNNING",
        reason=None,
        revision=3,
        cursor=13,
        definition_hash="a" * 64,
    )
    monkeypatch.setattr(option_trials, "owned_trial", lambda *a: (trial, object()))
    reader = MagicMock(
        return_value=(
            member.binding,
            SimpleNamespace(available_at=NOW, state_schema="fixture", state_json=b"{}"),
            SimpleNamespace(state=member.execution),
            None,
            {},
        )
    )
    monkeypatch.setattr(option_trials, "report_context", reader)
    client = client_for(session)
    client.headers["Origin"] = "http://localhost:5173"
    return client, session, trial, baseline, reader


def test_assessment_reports_unmatched_then_matches_declared_source_without_accepting_trial(
    monkeypatch,
):
    client, session, trial, baseline, _ = context(monkeypatch)
    body = {"trial_ids": [str(trial.id)]}
    response = client.post(PATH, json=body)
    assert response.status_code == 200, response.text
    assert len(response.json()["assessment"]["unmatched"]) == 1
    response = client.post(
        PATH, json={**body, "baselines": [row.model_dump(mode="json") for row in baseline]}
    )
    assert response.status_code == 200, response.text
    result = response.json()["assessment"]
    assert len(result["matched"]) == 1 and result["matched"][0]["paper_net_pnl_inr"] == "125.0"
    assert not result["counted_trial"] and not result["criteria_met"]
    session.commit.assert_not_called()


@pytest.mark.parametrize(
    "cause,expected",
    [("auth", 401), ("origin", 403), ("duplicate", 422), ("foreign", 404), ("corrupt", 409)],
)
def test_assessment_enforces_scope_origin_validation_and_reconciliation(
    monkeypatch, cause, expected
):
    client, session, trial, _, reader = context(monkeypatch)
    body = {"trial_ids": [str(trial.id)]}
    if cause == "auth":
        client.cookies.clear()
    elif cause == "origin":
        del client.headers["Origin"]
    elif cause == "duplicate":
        body["trial_ids"] *= 2
    elif cause == "foreign":

        def reject(*args):
            raise HTTPException(404, "Paper session was not found")

        monkeypatch.setattr(option_trials, "owned_trial", reject)
    else:
        reader.side_effect = ValueError("private-report-evidence")
    response = client.post(PATH, json=body)
    assert response.status_code == expected and "private-report-evidence" not in response.text
    session.commit.assert_not_called()


def test_measurement_uses_owned_reconciled_scope_and_reports_sanitized_bound_failure(monkeypatch):
    client, session, trial, _, _ = context(monkeypatch)
    measure = MagicMock(return_value=measure_inputs(iter(()), set()))
    monkeypatch.setattr(option_trials, "read_measurement", measure)
    path = (
        f"/api/v1/option-trials/{trial.id}/report/measurement?from_day=2026-11-30&to_day=2026-12-01"
    )
    response = client.get(path)
    assert response.status_code == 200
    assert response.json()["measurement"]["coverage"] == "OBSERVED_COMMITTED_INPUTS_ONLY"
    assert response.json()["measurement"]["observed_day_count"] == 0
    measure.side_effect = ValueError("private-measurement-overflow")
    response = client.get(path)
    assert response.status_code == 409 and "private-measurement-overflow" not in response.text
    session.commit.assert_not_called()
