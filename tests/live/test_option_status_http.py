from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

from app.api.option_inspection import trial_detail
from app.api.schemas.option_trials import OptionFeedStatus
from app.api.v1 import option_trials
from app.domain.live.option_strategy import initial_checkpoint
from tests.live.test_option_api import client_for
from tests.live.test_option_execution import NOW
from tests.live.test_option_strategy import ScriptedAdapter, binding_for


def context(monkeypatch):
    session = MagicMock()
    session.scalar.return_value = NOW
    trial = SimpleNamespace(
        id=uuid4(),
        state="CREATED",
        reason=None,
        revision=1,
        cursor=0,
        definition_hash="a" * 64,
        definition={},
    )
    binding = binding_for()
    checkpoint = initial_checkpoint(binding, ScriptedAdapter(binding))
    view = trial_detail(trial, binding, checkpoint, None)
    monkeypatch.setattr(option_trials, "owned_trial", lambda *a, **k: (trial, object()))
    monkeypatch.setattr(
        option_trials, "detail_context", lambda *a: (binding, checkpoint, None, view)
    )
    decision_reader = MagicMock(return_value=None)
    monkeypatch.setattr(option_trials, "latest_decision", decision_reader)
    monkeypatch.setattr(
        option_trials,
        "read_feed",
        lambda *a, **k: OptionFeedStatus(
            trial=view.trial,
            as_of=NOW,
            stream_id=None,
            status="WAITING",
            runtime_lease_valid=False,
            checkpoint_at=None,
            last_scoped_update_at=None,
            last_scoped_update_sequence=None,
            connection_generation=None,
            recovery_blocked=False,
            scoped_keys=[],
        ),
    )
    return client_for(session), session, trial, decision_reader


def test_status_combines_scoped_projections_without_claiming_qualification(monkeypatch):
    client, session, trial, reader = context(monkeypatch)
    response = client.get(f"/api/v1/option-trials/{trial.id}/status")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["detail"]["execution_status"] == body["feed"]["status"] == "WAITING"
    assert body["latest_decision"] is None
    assert body["schedule"]["availability"] == "UNAVAILABLE"
    assert not body["schedule"]["execution_qualification_evaluated"]
    reader.assert_called_once_with(session, trial)
    session.commit.assert_not_called()


def test_invalid_status_returns_sanitized_conflict(monkeypatch):
    client, session, trial, reader = context(monkeypatch)
    reader.side_effect = ValueError("private-status-evidence")
    response = client.get(f"/api/v1/option-trials/{trial.id}/status")
    assert response.status_code == 409 and "private-status-evidence" not in response.text
    session.commit.assert_not_called()
