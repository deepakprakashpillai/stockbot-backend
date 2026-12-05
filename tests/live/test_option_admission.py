"""Controlled admission boundaries; no provider or SQL transaction acceptance."""

from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.api.v1 import option_trials
from app.application.live.option_creation import validate_draft_definition
from app.db.models.algorithms import AlgorithmVersion
from app.db.models.live import LivePolicy, LiveStream
from app.db.models.option_market import OptionMarketPreparation
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.option_strategy import OptionPosition, PositionStatus, initial_checkpoint
from app.domain.live.policies import PolicyKind
from app.domain.live.values import canonical_hash
from app.infrastructure.live.model2_runtime import DECODER_DIGEST
from app.infrastructure.live.option_admission import (
    AdmissionBlocked,
    admit_capture,
    capture_identity,
)
from app.infrastructure.live.option_preparation import calendar_body
from tests.live.test_option_api import client_for
from tests.live.test_option_creation import materials
from tests.live.test_option_execution import event
from tests.live.test_option_market_inputs import calendar_for
from tests.live.test_option_setups import NOW
from tests.live.test_option_strategy import basket_for


def context(model="MODEL6"):
    version, preparation, policies, session = materials(model=model)
    version.created_at = NOW - timedelta(seconds=2)
    for policy in policies.values():
        policy.created_at = NOW - timedelta(seconds=2)
    binding, adapter = validate_draft_definition(
        session,
        owner="test-owner",
        version=version,
        preparation=preparation,
        expiry=date.fromisoformat(preparation.body["calendar"]["expiries"][1]),
        policies=policies,
        capital=Decimal(500000),
        now=NOW,
    )
    cut = replace(
        event(100, 0, InputKind.COMMAND_BARRIER),
        received_at=NOW,
        available_at=NOW,
        origin=InputOrigin.OPERATOR,
        quality=(),
    )
    trial = SimpleNamespace(
        id=uuid4(),
        state="CREATED",
        created_at=NOW - timedelta(seconds=2),
        paper_policy_id=policies[PolicyKind.PAPER].id,
        starting_capital=Decimal(500000),
        definition={
            "algorithm": {
                "market_preparation_id": str(preparation.id),
                "option_execution": {
                    "policy_id": str(policies[PolicyKind.PAPER].id),
                    "policy_hash": policies[PolicyKind.PAPER].body_hash,
                    "capital": "500000",
                },
            },
            "policies": {
                kind.value: {
                    "id": str(row.id),
                    "hash": row.body_hash,
                    "body": deepcopy(row.body),
                    "fixture_only": False,
                    "version": row.version,
                }
                for kind, row in policies.items()
            },
        },
    )
    stream = SimpleNamespace(
        runtime_epoch=cut.runtime_epoch,
        ended_at=None,
        provider="upstox",
        decoder_digest=DECODER_DIGEST,
        config_hash=canonical_hash({"fixture_only": False}),
        metadata_hash=canonical_hash({"fixture_only": False, "per_trial_manifest": True}),
        started_at=NOW - timedelta(minutes=1),
    )

    def get(model, identifier, **kwargs):
        if model is LiveStream:
            return stream
        if model is AlgorithmVersion:
            return version
        if model is OptionMarketPreparation:
            return preparation
        if model is LivePolicy:
            return next(row for row in policies.values() if row.id == identifier)
        raise AssertionError(model)

    session.get.side_effect = get
    session.scalar.side_effect = [NOW + timedelta(seconds=1), preparation]
    return (
        session,
        trial,
        binding,
        initial_checkpoint(binding, adapter),
        cut,
        stream,
        version,
        preparation,
        policies,
    )


def test_valid_capture_admission_defers_quotes_and_does_not_write():
    session, trial, binding, checkpoint, cut, *_ = context()
    result = admit_capture(session, trial, binding, checkpoint, cut)
    assert result["source_sequence"] == cut.sequence
    assert result["quote_qualification"] == "DEFERRED_TO_EXECUTOR" and not result["counted_trial"]
    session.commit.assert_not_called()
    session.add.assert_not_called()


@pytest.mark.parametrize(
    "cause", ["decoder", "epoch", "config", "ended", "fixture", "future", "before_stream"]
)
def test_unqualified_capture_cannot_admit_a_paper_strategy(cause):
    session, _, _, _, cut, stream, *_ = context()
    if cause == "decoder":
        stream.decoder_digest = "0" * 64
    elif cause == "epoch":
        stream.runtime_epoch = uuid4()
    elif cause == "config":
        stream.config_hash = canonical_hash({"fixture_only": True})
    elif cause == "ended":
        stream.ended_at = NOW
    elif cause == "fixture":
        cut = replace(cut, quality=("FIXTURE_ONLY",))
    elif cause == "future":
        cut = replace(cut, available_at=NOW + timedelta(seconds=2))
    else:
        stream.started_at = NOW + timedelta(seconds=1)
    with pytest.raises(AdmissionBlocked, match="CAPTURE_IDENTITY"):
        capture_identity(session, cut)


@pytest.mark.parametrize(
    "cause,code",
    [
        ("archived", "DRAFT_IDENTITY"),
        ("policy", "DRAFT_IDENTITY"),
        ("future_policy", "DRAFT_IDENTITY"),
        ("no_current", "CURRENT_PREPARATION"),
        ("capacity", "PREPARATION_BLOCKED"),
        ("late", "ENTRY_WINDOWS"),
        ("wrong_owner", "PREPARATION_SCOPE"),
    ],
)
def test_admission_rechecks_saved_draft_and_current_preparation(cause, code):
    session, trial, binding, checkpoint, cut, _, version, preparation, policies = context()
    if cause == "archived":
        version.archived = True
    elif cause == "policy":
        policies[PolicyKind.FEATURE].body_hash = "0" * 64
    elif cause == "future_policy":
        policies[PolicyKind.FEATURE].created_at = NOW + timedelta(seconds=1)
    elif cause == "no_current":
        session.scalar.side_effect = [NOW + timedelta(seconds=1), None]
    elif cause == "late":
        cut = replace(cut, available_at=NOW.replace(hour=16), received_at=NOW.replace(hour=16))
        session.scalar.side_effect = [cut.available_at + timedelta(seconds=1), preparation]
    else:
        current = deepcopy(preparation)
        if cause == "capacity":
            current.body["blockers"] = ["SUBSCRIPTION_CAPACITY_EXCEEDED"]
            current.body_hash = canonical_hash(current.body)
        else:
            current.owner = "another-owner"
        session.scalar.side_effect = [NOW + timedelta(seconds=1), current]
    with pytest.raises(AdmissionBlocked, match=code):
        admit_capture(session, trial, binding, checkpoint, cut)


def test_model5_primary_requires_official_history_before_admission():
    session, trial, binding, checkpoint, cut, *_ = context("MODEL5")
    with pytest.raises(AdmissionBlocked, match="MODEL5_OFFICIAL_HISTORY_REQUIRED"):
        admit_capture(session, trial, binding, checkpoint, cut)


def test_changed_expiry_session_cannot_silently_replace_the_approved_calendar():
    session, trial, binding, checkpoint, cut, _, _, preparation, _ = context()
    current = deepcopy(preparation)
    current.body["calendar"] = calendar_body(calendar_for(special=binding.scope.expiry))
    current.body_hash = canonical_hash(current.body)
    session.scalar.side_effect = [NOW + timedelta(seconds=1), current]
    with pytest.raises(AdmissionBlocked, match="CALENDAR_CYCLE_CHANGED"):
        admit_capture(session, trial, binding, checkpoint, cut)


def test_held_resume_keeps_its_exit_and_settlement_path_after_entry_expiry():
    session, trial, binding, checkpoint, cut, *_ = context()
    position = OptionPosition(id=uuid4(), basket=basket_for(), status=PositionStatus.UNRESOLVED)
    checkpoint = checkpoint.model_copy(update={"position": position})
    cut = replace(cut, available_at=NOW + timedelta(days=2), received_at=NOW + timedelta(days=2))
    session.scalar.side_effect = [cut.available_at + timedelta(seconds=1)]
    result = admit_capture(session, trial, binding, checkpoint, cut)
    assert (
        result["held_position_resume"] and result["quote_qualification"] == "DEFERRED_TO_EXECUTOR"
    )


def test_fresh_start_is_queued_only_after_draft_validation(monkeypatch):
    session, trial, binding, checkpoint, *_ = context()
    session.scalar.side_effect = [None, None, NOW]
    command = SimpleNamespace(id=uuid4(), status="PENDING", result=None)
    monkeypatch.setattr(option_trials, "owned_trial", lambda *args, **kwargs: (trial, object()))
    monkeypatch.setattr(
        option_trials, "restore_option_strategy", lambda *args: (binding, checkpoint)
    )
    monkeypatch.setattr(option_trials, "accept_command", lambda *args, **kwargs: command)
    response = client_for(session).post(
        f"/api/v1/option-trials/{trial.id}/commands",
        json={"action": "START", "expected_revision": 1, "reason": "Paper capture"},
        headers={"Origin": "http://localhost:5173", "Idempotency-Key": "new-start"},
    )
    assert response.status_code == 202 and response.json()["status"] == "PENDING"
    assert not response.json()["filled"]
    session.commit.assert_called_once()


def test_start_queue_retries_do_not_revalidate_an_already_applied_command(monkeypatch):
    session, trial, binding, checkpoint, *_ = context()
    trial.state = "RUNNING"
    command = SimpleNamespace(id=uuid4(), status="APPLIED", result={"state": "RUNNING"})
    session.scalar.side_effect = [None, command.id]
    monkeypatch.setattr(option_trials, "owned_trial", lambda *args, **kwargs: (trial, object()))
    monkeypatch.setattr(
        option_trials, "restore_option_strategy", lambda *args: (binding, checkpoint)
    )
    monkeypatch.setattr(option_trials, "accept_command", lambda *args, **kwargs: command)
    check = MagicMock()
    monkeypatch.setattr(option_trials, "bound_draft", check)
    response = client_for(session).post(
        f"/api/v1/option-trials/{trial.id}/commands",
        json={"action": "START", "expected_revision": 1, "reason": "Paper capture"},
        headers={"Origin": "http://localhost:5173", "Idempotency-Key": "retry"},
    )
    assert response.status_code == 202 and response.json()["status"] == "APPLIED"
    assert response.json()["result"] == command.result
    check.assert_not_called()
