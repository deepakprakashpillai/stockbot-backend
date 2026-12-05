"""HTTP policy and read projections; SQL lifecycle is tested separately."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.api.dependencies import get_db_session
from app.api.option_inspection import trial_detail
from app.api.v1 import option_trials
from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint, OptionRetry
from app.domain.live.algorithm import IntentAction
from app.domain.live.option_execution import OptionAccount
from app.domain.live.option_strategy import OptionPosition, PositionStatus, initial_checkpoint
from tests.live.test_option_execution import NOW, attempt, filled
from tests.live.test_option_strategy import ScriptedAdapter, basket_for, binding_for
from tests.test_security_observability import secured_client


def client_for(session=None, *, authenticated=True, enabled=True, allowed=True):
    client, auth, _ = secured_client(allowed=allowed)
    client.app.state.settings.live_trials_enabled = enabled
    if authenticated:
        auth.sessions["option-test"] = "test-owner"
        client.cookies.set("stockbot_session", "option-test")
    if session is not None:
        client.app.dependency_overrides[get_db_session] = lambda: session
    return client


@pytest.mark.parametrize(
    "suffix",
    [
        "",
        "/events",
        "/decisions",
        "/feed",
        "/status",
        "/report/measurement?from_day=2026-11-30&to_day=2026-12-01",
        "/report",
        "/report/period?from_day=2026-11-30&to_day=2026-12-01",
        "/report/expiry",
        "/audit.csv?day=2026-11-30",
        "/commands/" + str(uuid4()),
    ],
)
def test_inspection_requires_authentication_before_querying(suffix):
    db = MagicMock()
    client = client_for(db, authenticated=False)
    path = "/api/v1/option-trials" + (f"/{uuid4()}{suffix}" if suffix else "")
    assert client.get(path).status_code == 401
    db.execute.assert_not_called()


def test_foreign_or_legacy_session_is_not_disclosed():
    db = MagicMock()
    db.execute.return_value.one_or_none.return_value = None
    client = client_for(db)
    assert client.get(f"/api/v1/option-trials/{uuid4()}").status_code == 404
    assert db.commit.call_count == 0


@pytest.mark.parametrize(
    "change,expected", [({}, 403), ({"enabled": False}, 409), ({"allowed": False}, 429)]
)
def test_commands_keep_origin_feature_gate_and_rate_limit(change, expected):
    db = MagicMock()
    client = client_for(db, **change)
    headers = {"Idempotency-Key": "test-key"}
    if change:
        headers["Origin"] = "http://localhost:5173"
    response = client.post(
        f"/api/v1/option-trials/{uuid4()}/commands",
        json={"action": "PAUSE", "expected_revision": 1, "reason": "Pause"},
        headers=headers,
    )
    assert response.status_code == expected
    db.execute.assert_not_called()


@pytest.mark.parametrize(
    "updates",
    [
        {"action": "START_REAL_ORDERS"},
        {"action": "REAL_ORDER"},
        {"owner": "another-owner"},
        {"expected_revision": True},
        {"expected_revision": -1},
        {"reason": "   "},
    ],
)
def test_command_schema_rejects_activation_owner_override_and_invalid_revision(updates):
    db = MagicMock()
    client = client_for(db)
    response = client.post(
        f"/api/v1/option-trials/{uuid4()}/commands",
        json={"action": "PAUSE", "expected_revision": 1, "reason": "Pause", **updates},
        headers={"Origin": "http://localhost:5173", "Idempotency-Key": "test-key"},
    )
    assert response.status_code == 422
    db.commit.assert_not_called()


def test_conflicting_command_rolls_back_without_exposing_internal_error(monkeypatch):
    db, trial, instance = MagicMock(), SimpleNamespace(id=uuid4()), object()
    db.scalar.return_value = None
    monkeypatch.setattr(option_trials, "owned_trial", lambda *args, **kwargs: (trial, instance))
    monkeypatch.setattr(option_trials, "restore_option_strategy", lambda *args: None)

    def reject(*args, **kwargs):
        raise ValueError("private internal detail")

    monkeypatch.setattr(option_trials, "accept_command", reject)
    client = client_for(db)
    response = client.post(
        f"/api/v1/option-trials/{trial.id}/commands",
        json={"action": "PAUSE", "expected_revision": 1, "reason": "Pause"},
        headers={"Origin": "http://localhost:5173", "Idempotency-Key": "test-key"},
    )
    assert response.status_code == 409 and "private internal detail" not in response.text
    db.rollback.assert_called_once()
    db.commit.assert_not_called()


@pytest.mark.parametrize("action", ["PAUSE", "FLATTEN"])
def test_key_cannot_change_between_flatten_and_lifecycle_commands(monkeypatch, action):
    db, trial, instance = MagicMock(), SimpleNamespace(id=uuid4()), object()
    db.scalar.return_value = uuid4()
    monkeypatch.setattr(option_trials, "owned_trial", lambda *args, **kwargs: (trial, instance))
    monkeypatch.setattr(option_trials, "restore_option_strategy", lambda *args: None)
    flatten, lifecycle = MagicMock(), MagicMock()
    monkeypatch.setattr(option_trials, "queue_paper_flatten", flatten)
    monkeypatch.setattr(option_trials, "accept_command", lifecycle)
    response = client_for(db).post(
        f"/api/v1/option-trials/{trial.id}/commands",
        json={"action": action, "expected_revision": 1, "reason": "Control"},
        headers={"Origin": "http://localhost:5173", "Idempotency-Key": "same-key"},
    )
    assert response.status_code == 409
    flatten.assert_not_called()
    lifecycle.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize("key", [None, "   "])
def test_command_requires_nonblank_retry_key(key):
    db = MagicMock()
    headers = {"Origin": "http://localhost:5173"}
    if key is not None:
        headers["Idempotency-Key"] = key
    response = client_for(db).post(
        f"/api/v1/option-trials/{uuid4()}/commands",
        json={"action": "PAUSE", "expected_revision": 1, "reason": "Control"},
        headers=headers,
    )
    assert response.status_code == 422
    db.commit.assert_not_called()


@pytest.mark.parametrize("position_status", list(PositionStatus))
def test_status_preserves_settlement_and_unresolved_positions(position_status):
    binding = binding_for()
    checkpoint = initial_checkpoint(binding, ScriptedAdapter(binding))
    checkpoint = checkpoint.model_copy(
        update={"position": OptionPosition(id=uuid4(), basket=basket_for(), status=position_status)}
    )
    trial = SimpleNamespace(
        id=uuid4(),
        state="PAUSED",
        reason="OPERATOR_PAUSE",
        revision=3,
        cursor=0,
        definition_hash="a" * 64,
    )
    view = trial_detail(trial, binding, checkpoint, None)
    assert view.execution_status == position_status.value
    assert view.trial.state == "PAUSED" and view.trial.counted_trial is False
    assert view.position.id == checkpoint.position.id


def test_pending_exit_skip_and_retry_are_distinct_from_a_closed_trade():
    binding = binding_for()
    checkpoint = initial_checkpoint(binding, ScriptedAdapter(binding))
    trial = SimpleNamespace(
        id=uuid4(), state="RUNNING", reason=None, revision=3, cursor=0, definition_hash="a" * 64
    )
    execution = OptionExecutionCheckpoint(OptionAccount(), None, outcome="SKIP_CREDIT")
    assert trial_detail(trial, binding, checkpoint, execution).execution_status == "SKIPPED"
    retry = replace(execution, retry=OptionRetry(uuid4(), NOW + timedelta(minutes=5)))
    view = trial_detail(trial, binding, checkpoint, retry)
    assert (
        view.execution_status == "ENTRY_PENDING"
        and view.pending_activation_or_retry_at == retry.retry.at
    )
    entry = filled(attempt())
    request = entry.request.model_copy(update={"id": uuid4(), "action": IntentAction.EXIT})
    checkpoint = checkpoint.model_copy(
        update={
            "position": OptionPosition(
                id=request.position_id, basket=request.basket, status=PositionStatus.OPEN
            ),
            "pending_request": request,
        }
    )
    assert trial_detail(trial, binding, checkpoint, None).execution_status == "EXIT_PENDING"
