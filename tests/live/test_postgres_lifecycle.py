"""Exercise L1 repository behavior on PostgreSQL, including the migrated schema."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.db.models.algorithms import Algorithm, AlgorithmVersion
from app.db.models.live import (
    LiveInputEvent,
    LiveInstrumentSnapshot,
    LivePolicy,
    LivePolicyInstrument,
    LiveRuntimeControl,
    LiveStream,
)
from app.db.repositories.live import (
    accept_command,
    acquire_runtime,
    append_inputs,
    apply_command,
    create_trial,
    list_trial_events,
)
from app.domain.live.errors import LiveDomainError
from app.domain.live.trial import TrialMode
from app.domain.live.values import canonical_hash


def create_fixture_trial(session):
    session.add(
        Algorithm(
            key="fixture-l1",
            display_name="L1 fixture",
            description="L1 repository fixture",
            code_version="fixture-v1",
            schema_version=1,
            schema_hash=canonical_hash({}),
        )
    )
    session.flush()
    version = AlgorithmVersion(
        algorithm_key="fixture-l1",
        version_number=1,
        name="Fixture",
        code_version="fixture-v1",
        schema_version=1,
        parameters={},
        creator_context={"type": "fixture"},
    )
    session.add(version)
    session.flush()
    instrument = LiveInstrumentSnapshot(
        id=uuid4(),
        provider_key="FIXTURE|INDEX",
        snapshot_date=date(2026, 1, 1),
        raw_metadata={},
        content_hash=canonical_hash({}),
        segment="FIXTURE",
        instrument_type="INDEX",
        tick_size=Decimal("0.05"),
        lot_size=1,
    )
    policies = {}
    for kind, body in {
        "FEATURE": {"fixture": "feature"},
        "INSTRUMENT_MANIFEST": {"instrument_snapshot_ids": [str(instrument.id)]},
        "CALENDAR": {"fixture": "calendar"},
    }.items():
        policies[kind] = LivePolicy(
            id=uuid4(),
            kind=kind,
            version="fixture-v1",
            fixture_only=True,
            body=body,
            body_hash=canonical_hash(body),
        )
    session.add_all([instrument, *policies.values()])
    session.flush()
    session.add(
        LivePolicyInstrument(
            policy_id=policies["INSTRUMENT_MANIFEST"].id,
            instrument_snapshot_id=instrument.id,
        )
    )
    session.flush()
    args = {
        "mode": TrialMode.SHADOW,
        "algorithm_version_id": version.id,
        "feature_policy_id": policies["FEATURE"].id,
        "instrument_manifest_id": policies["INSTRUMENT_MANIFEST"].id,
        "calendar_policy_id": policies["CALENDAR"].id,
        "paper_policy_id": None,
        "starting_capital": None,
        "algorithm_snapshot": {"fixture_only": True},
    }
    with pytest.raises(LiveDomainError, match="Expected FEATURE"):
        create_trial(session, **(args | {"feature_policy_id": policies["CALENDAR"].id}))
    trial = create_trial(session, **args)
    assert trial.definition["instruments"][0]["id"] == str(instrument.id)
    assert trial.definition_hash == canonical_hash(trial.definition)
    return trial


def exercise_command_barriers(session):
    trial = create_fixture_trial(session)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    owner, stream_id, epoch = uuid4(), uuid4(), uuid4()
    if session.get(LiveRuntimeControl, "primary") is None:
        session.add(LiveRuntimeControl(id="primary", status="DISABLED"))
    session.add(
        LiveStream(
            id=stream_id,
            provider="upstox",
            runtime_epoch=epoch,
            started_at=now,
            decoder_digest="a" * 64,
            config_hash="b" * 64,
            metadata_hash="c" * 64,
            gap_summary={},
        )
    )
    session.flush()
    fence = acquire_runtime(session, owner, timedelta(minutes=1))

    def make_barrier(command_id):
        payload = {"command_id": str(command_id)}
        return LiveInputEvent(
            stream_id=stream_id,
            runtime_epoch=epoch,
            schema_version="stockbot.live-input.v1",
            kind="COMMAND_BARRIER",
            received_at=now,
            available_at=now,
            ingress_monotonic_ns=1,
            connection_generation=1,
            origin="OPERATOR",
            payload=payload,
            quality=[],
            content_hash=canonical_hash(payload),
            system_event_key=f"command:{command_id}",
        )

    for revision, name in enumerate(("START", "PAUSE", "RESUME", "STOP")):
        command = accept_command(
            session,
            session_id=trial.id,
            principal="fixture-user",
            idempotency_key=f"{trial.id}:{name}",
            command=name,
            expected_revision=revision,
            request_body={},
        )
        inputs = append_inputs(session, owner=owner, fence=fence, events=[make_barrier(command.id)])
        barrier_sequence = inputs[0].sequence
        replay = append_inputs(session, owner=owner, fence=fence, events=[make_barrier(command.id)])
        assert replay[0].sequence == barrier_sequence
        kwargs = dict(
            owner=owner, fence=fence, command_id=command.id, barrier_sequence=barrier_sequence
        )
        assert apply_command(session, **kwargs).status == "APPLIED"
        assert apply_command(session, **kwargs).status == "APPLIED"
    assert trial.state == "STOPPING" and trial.revision == 4
    events = list_trial_events(session, session_id=trial.id, after=0, limit=10)
    assert [event.payload["command"] for event in events] == ["START", "PAUSE", "RESUME", "STOP"]
    assert all(event.payload["stream_id"] == str(stream_id) for event in events)
    return trial


def test_apply_commands_at_most_once_and_record_stream_cut(postgres_factory):
    with postgres_factory.begin() as session:
        exercise_command_barriers(session)
