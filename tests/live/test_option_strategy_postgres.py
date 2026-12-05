"""Independent option sessions sharing the real PostgreSQL input journal."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select

from app.application.algorithms import sync_registry
from app.application.live.ownership import RuntimeLease
from app.db.models.algorithms import AlgorithmVersion
from app.db.models.live import (
    LiveDecision,
    LiveInputEvent,
    LiveInstrumentSnapshot,
    LivePolicy,
    LivePolicyInstrument,
    LiveRuntimeControl,
    LiveStream,
    LiveTrialCommand,
    LiveTrialSession,
)
from app.db.models.option_strategy import OptionStrategyInstance
from app.db.repositories.live import accept_command, acquire_runtime, create_trial
from app.db.repositories.option_strategy import bind_option_strategy, restore_option_strategy
from app.domain.live.algorithm import IntentAction, State
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.option_strategy import BasketRequest, OptionModel
from app.domain.live.trial import TrialMode
from app.domain.live.values import canonical_hash
from app.infrastructure.live.input_store import as_envelope
from app.infrastructure.live.option_runtime import OptionRuntime
from tests.live.test_option_strategy import EXPIRY, ScriptedAdapter, basket_for, binding_for

# Controlled journals use hard-coded late-November 2026 market times. A START
# barrier stamped with the real clock after those dates would sit later than the
# fixture events, which the runtime correctly rejects as time going backwards.
# Clamp helper-generated times to an epoch that precedes every fixture event;
# before that epoch this is exactly the real clock.
FIXTURE_EPOCH = datetime(2026, 11, 20, tzinfo=UTC)


def fixture_clock() -> datetime:
    return min(datetime.now(UTC), FIXTURE_EPOCH)


def prepare_instance(
    factory,
    model,
    *,
    fail=False,
    preparation_id=None,
    execution=False,
    strategy=None,
    fixture_window=None,
):
    with factory.begin() as session:
        sync_registry(session, commit=False)
        version = session.scalar(
            select(AlgorithmVersion).where(AlgorithmVersion.algorithm_key == "platform_demo")
        )
        binding = (strategy[0] if strategy else binding_for(model, shadow=True)).model_copy(
            update={"parameter_version_id": version.id}
        )
        request = BasketRequest(
            id=uuid4(),
            position_id=uuid4(),
            action=IntentAction.ENTRY,
            basket=strategy[2] if strategy else basket_for(model),
        )
        instrument = LiveInstrumentSnapshot(
            id=uuid4(),
            provider_key=f"FIXTURE|{uuid4().hex}",
            snapshot_date=EXPIRY,
            raw_metadata={},
            content_hash=canonical_hash({}),
            segment="FIXTURE",
            instrument_type="INDEX",
            tick_size=None,
            lot_size=None,
        )
        session.add(instrument)
        policies = {}
        for kind, body in {
            "FEATURE": {"fixture": str(uuid4())},
            "CALENDAR": {"fixture": str(uuid4())},
            "INSTRUMENT_MANIFEST": {"instrument_snapshot_ids": [str(instrument.id)]},
            **(
                {"PAPER": {"version": "stockbot.option-paper.v1", "max_quote_age_ms": 30000}}
                if execution
                else {}
            ),
        }.items():
            existing = session.scalar(
                select(LivePolicy).where(LivePolicy.body_hash == canonical_hash(body))
            )
            if existing is not None:
                assert existing.kind == kind and existing.fixture_only
            policies[kind] = existing or LivePolicy(
                id=uuid4(),
                kind=kind,
                version="fixture-v1",
                fixture_only=True,
                body=body,
                body_hash=canonical_hash(body),
            )
        session.add_all(policies.values())
        if execution:
            resolved_legs = []
            for leg in request.basket.legs:
                existing_snapshot = session.scalar(
                    select(LiveInstrumentSnapshot).where(
                        LiveInstrumentSnapshot.provider_key == leg.key,
                        LiveInstrumentSnapshot.snapshot_date == EXPIRY,
                        LiveInstrumentSnapshot.content_hash == canonical_hash({}),
                    )
                )
                if existing_snapshot is not None:
                    assert (
                        existing_snapshot.expiry,
                        existing_snapshot.tick_size,
                        existing_snapshot.lot_size,
                        existing_snapshot.instrument_type,
                    ) == (leg.expiry, leg.tick_size, leg.lot_size, leg.option_type)
                    resolved_legs.append(
                        leg.model_copy(update={"snapshot_id": existing_snapshot.id})
                    )
                    continue
                resolved_legs.append(leg)
                session.add(
                    LiveInstrumentSnapshot(
                        id=leg.snapshot_id,
                        provider_key=leg.key,
                        snapshot_date=EXPIRY,
                        expiry=leg.expiry,
                        tick_size=leg.tick_size,
                        lot_size=leg.lot_size,
                        instrument_type=leg.option_type,
                        segment="FIXTURE",
                        raw_metadata={},
                        content_hash=canonical_hash({}),
                    )
                )
            request = request.model_copy(
                update={"basket": request.basket.model_copy(update={"legs": tuple(resolved_legs)})}
            )
        adapter = strategy[1] if strategy else ScriptedAdapter(binding, request=request, fail=fail)
        session.flush()
        session.add(
            LivePolicyInstrument(
                policy_id=policies["INSTRUMENT_MANIFEST"].id, instrument_snapshot_id=instrument.id
            )
        )
        session.flush()
        trial = create_trial(
            session,
            mode=TrialMode.SHADOW,
            algorithm_version_id=version.id,
            feature_policy_id=policies["FEATURE"].id,
            calendar_policy_id=policies["CALENDAR"].id,
            instrument_manifest_id=policies["INSTRUMENT_MANIFEST"].id,
            paper_policy_id=None,
            starting_capital=None,
            algorithm_snapshot={
                "fixture_only": True,
                "owner": binding.scope.owner,
                "expanded_strategy": binding.model_dump(mode="json"),
                **({"market_preparation_id": str(preparation_id)} if preparation_id else {}),
                **(
                    {
                        "option_execution": {
                            "policy_id": str(policies["PAPER"].id),
                            "policy_hash": policies["PAPER"].body_hash,
                            "capital": "500000",
                            "fixture_window": [
                                (
                                    fixture_window[0]
                                    if fixture_window
                                    else fixture_clock() - timedelta(days=1)
                                ).isoformat(),
                                (
                                    fixture_window[1]
                                    if fixture_window
                                    else fixture_clock() + timedelta(days=1)
                                ).isoformat(),
                            ],
                        }
                    }
                    if execution
                    else {}
                ),
            },
        )
        bind_option_strategy(session, trial, binding, adapter)
        return trial.id, binding, adapter


def prepare_lease(factory):
    with factory.begin() as session:
        owner, stream, epoch = uuid4(), uuid4(), uuid4()
        session.add(LiveRuntimeControl(id="primary", status="DISABLED"))
        session.add(
            LiveStream(
                id=stream,
                provider="upstox",
                runtime_epoch=epoch,
                started_at=fixture_clock(),
                decoder_digest="a" * 64,
                config_hash="b" * 64,
                metadata_hash="c" * 64,
                gap_summary={},
            )
        )
        session.flush()
        fence = acquire_runtime(session, owner, timedelta(minutes=1))
    return RuntimeLease(owner, fence, stream, epoch)


def journal_event(factory, lease, *, command_id=None):
    with factory.begin() as session:
        now = fixture_clock()
        row = LiveInputEvent(
            stream_id=lease.stream,
            runtime_epoch=lease.epoch,
            schema_version="stockbot.live-input.v1",
            kind=InputKind.COMMAND_BARRIER if command_id else InputKind.TIMER,
            origin=InputOrigin.OPERATOR if command_id else InputOrigin.SYSTEM,
            received_at=now,
            available_at=now,
            ingress_monotonic_ns=1,
            connection_generation=1,
            payload={"command_id": str(command_id)} if command_id else {},
            quality=["FIXTURE_ONLY"],
            content_hash="d" * 64,
        )
        session.add(row)
        session.flush()
        return as_envelope(row)


def start_instance(factory, lease, runtime, trial_id):
    with factory.begin() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        command = accept_command(
            session,
            session_id=trial_id,
            principal="test-owner",
            idempotency_key=str(uuid4()),
            command="START",
            expected_revision=trial.revision,
            request_body={},
        )
        command_id = command.id
    assert runtime.evaluate(journal_event(factory, lease, command_id=command_id)) is True
    return command_id


def test_two_strategies_share_stream_and_recover_distinct_requests(postgres_factory):
    factory = postgres_factory
    first, b1, a1 = prepare_instance(factory, OptionModel.MODEL4)
    second, b2, a2 = prepare_instance(factory, OptionModel.MODEL6)
    lease = prepare_lease(factory)
    adapters = {b1.adapter_identity: a1, b2.adapter_identity: a2}
    runtime = OptionRuntime(factory, lease, adapters=adapters)
    start_instance(factory, lease, runtime, first)
    start_instance(factory, lease, runtime, second)
    cut = journal_event(factory, lease)
    runtime.evaluate(cut)
    runtime.evaluate(cut)  # Redelivery cannot write another decision/request.
    with factory() as session:
        for trial_id, legs in [(first, 4), (second, 2)]:
            trial = session.get_one(LiveTrialSession, trial_id)
            assert trial.state == "RUNNING"
            _, checkpoint = restore_option_strategy(
                trial, session.get_one(OptionStrategyInstance, trial_id)
            )
            assert len(checkpoint.pending_request.basket.legs) == legs
            assert checkpoint.position is None
            assert State(checkpoint.state_schema, checkpoint.state_json).read() == {"events": 1}
            assert (
                len(
                    session.scalars(
                        select(LiveDecision).where(LiveDecision.session_id == trial_id)
                    ).all()
                )
                == 1
            )
    a1.request = a2.request = None
    restarted = OptionRuntime(factory, lease, adapters=adapters)
    restarted.evaluate(journal_event(factory, lease))
    with factory() as session:
        for trial_id in (first, second):
            trial = session.get_one(LiveTrialSession, trial_id)
            _, checkpoint = restore_option_strategy(
                trial, session.get_one(OptionStrategyInstance, trial_id)
            )
            assert State(checkpoint.state_schema, checkpoint.state_json).read() == {"events": 2}
            assert checkpoint.pending_request is not None


def test_failed_reducer_does_not_rollback_sibling(postgres_factory):
    factory = postgres_factory
    failed, b1, a1 = prepare_instance(factory, OptionModel.MODEL4, fail=True)
    healthy, b2, a2 = prepare_instance(factory, OptionModel.MODEL6)
    lease = prepare_lease(factory)
    runtime = OptionRuntime(
        factory, lease, adapters={b1.adapter_identity: a1, b2.adapter_identity: a2}
    )
    start_instance(factory, lease, runtime, failed)
    start_instance(factory, lease, runtime, healthy)
    runtime.evaluate(journal_event(factory, lease))
    with factory() as session:
        bad = session.get_one(LiveTrialSession, failed)
        good = session.get_one(LiveTrialSession, healthy)
        assert bad.state == "PAUSED" and bad.reason == "EXPANDED_STRATEGY_ERROR"
        assert good.state == "RUNNING"
        assert "private" not in bad.reason
        assert good.checkpoint["pending_request"] is not None


def test_unregistered_strategy_cannot_start(postgres_factory):
    trial_id, _, _ = prepare_instance(postgres_factory, OptionModel.MODEL6)
    lease = prepare_lease(postgres_factory)
    command_id = start_instance(
        postgres_factory, lease, OptionRuntime(postgres_factory, lease), trial_id
    )
    with postgres_factory() as session:
        command = session.get_one(LiveTrialCommand, command_id)
        assert command.status == "REJECTED"
        assert command.result["reason"] == "EXPANDED_ADAPTER_NOT_REGISTERED"
        assert session.get_one(LiveTrialSession, trial_id).state == "CREATED"
