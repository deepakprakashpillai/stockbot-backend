from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.trial import TrialState, validate_transition


def event() -> InputEnvelope:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return InputEnvelope(
        stream_id=uuid4(),
        runtime_epoch=uuid4(),
        sequence=1,
        kind=InputKind.QUOTE_PATCH,
        instrument_key="FIXTURE|A",
        source_at=None,
        received_at=now,
        available_at=now,
        ingress_monotonic_ns=0,
        connection_generation=1,
        origin=InputOrigin.WS_UPDATE,
        payload={"book": [{"bid": "99"}]},
        quality=("SYNTHETIC_FIXTURE",),
        content_hash="a" * 64,
    )


def test_event_immutability_and_presence() -> None:
    source = {"book": [{"bid": "99"}]}
    envelope = replace(event(), payload=source)
    source["book"][0]["bid"] = "42"
    assert envelope.payload["book"][0]["bid"] == "99"
    with pytest.raises(TypeError):
        envelope.payload["book"][0]["bid"] = "42"
    with pytest.raises(FrozenInstanceError):
        envelope.sequence = 2  # type: ignore[misc]


def test_input_causality_and_idempotency() -> None:
    item = event()
    with pytest.raises(LiveDomainError, match="before receipt"):
        replace(item, available_at=item.received_at - timedelta(microseconds=1))
    with pytest.raises(LiveDomainError, match="timezone-aware"):
        replace(item, source_at=datetime(2026, 1, 1))
    with pytest.raises(LiveDomainError, match="idempotency"):
        replace(item, system_event_key="provider-cannot-use-this")
    assert (
        replace(item, origin=InputOrigin.SYSTEM, system_event_key="timer-1").system_event_key
        == "timer-1"
    )


def test_lifecycle_requires_explicit_resume_and_terminal_states_stay_terminal() -> None:
    for current, target in [
        (TrialState.CREATED, TrialState.STARTING),
        (TrialState.STARTING, TrialState.WARMING),
        (TrialState.WARMING, TrialState.RUNNING),
        (TrialState.RUNNING, TrialState.PAUSED),
        (TrialState.STOPPING, TrialState.STOPPED),
    ]:
        validate_transition(current, target)
    with pytest.raises(LiveDomainError, match="explicit resume"):
        validate_transition(TrialState.PAUSED, TrialState.WARMING)
    validate_transition(TrialState.PAUSED, TrialState.WARMING, explicit_resume=True)
    validate_transition(TrialState.PAUSED, TrialState.STOPPING)
    for state in (TrialState.STOPPED, TrialState.FAILED):
        for target in TrialState:
            with pytest.raises(LiveDomainError):
                validate_transition(state, target, explicit_resume=True)
    with pytest.raises(LiveDomainError):
        validate_transition(TrialState.CREATED, TrialState.RUNNING)


def test_policy_snapshot_is_detached_and_kind_checked() -> None:
    from app.domain.live.policies import PolicyKind, PolicySnapshot

    source = {"rules": ["synthetic"]}
    policy = PolicySnapshot.create(
        kind=PolicyKind.PAPER, version="fixture-1", body=source, fixture_only=True
    )
    source["rules"].append("changed")
    assert policy.body_json == b'{"rules":["synthetic"]}'
    with pytest.raises(LiveDomainError, match="body or hash"):
        replace(policy, body_hash="0" * 64)
    policy.require_kind(PolicyKind.PAPER)
    with pytest.raises(LiveDomainError, match="Expected"):
        policy.require_kind(PolicyKind.CALENDAR)
