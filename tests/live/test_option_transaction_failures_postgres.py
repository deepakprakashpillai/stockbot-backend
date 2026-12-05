"""Controlled SQL rollback and late operator recovery; require disposable PostgreSQL."""

import json
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.db.models.live import LiveInputEvent, LiveStream, LiveTrialSession
from app.db.repositories.live import RuntimeLeaseError
from app.domain.live.option_strategy import OptionModel
from app.domain.live.values import canonical_hash
from app.infrastructure.live.option_execution_store import OptionExecutionStore
from app.infrastructure.live.option_runtime import OptionRuntime
from tests.live.test_model6_paper import NOW
from tests.live.test_model6_runtime_postgres import put_position
from tests.live.test_option_execution_postgres import input_at
from tests.live.test_option_operator_postgres import due, queue
from tests.live.test_option_strategy import ScriptedAdapter, basket_for, binding_for
from tests.live.test_option_strategy_postgres import prepare_instance, prepare_lease, start_instance


@pytest.mark.parametrize("failure", ["storage", "expired_lease"])
def test_failure_after_ledger_write_rolls_back_entire_evaluation(
    postgres_factory, monkeypatch, failure
):
    factory = postgres_factory
    trial_id, _, lease, market, _ = put_position(
        factory, False, await_expiry=False, fill_entry=False
    )
    runtime = OptionRuntime(factory, lease, market=market)
    at = NOW + timedelta(seconds=1.2)
    (timer,) = runtime.due(now=at)
    cut = input_at(
        factory,
        lease,
        at,
        payload=json.loads(timer.payload_json),
        system_key=timer.system_event_key,
        generation=timer.connection_generation,
    )
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        before = trial.cursor, trial.checkpoint_hash
        cash = session.scalar(
            text("SELECT cash FROM paper_accounts WHERE session_id=:sid"), {"sid": trial_id}
        )
    original = OptionExecutionStore.persist
    wrote_fill = []

    def fail_after_persist(store, decision):
        original(store, decision)
        if store.fill is None:
            return
        wrote_fill.append(True)
        assert (
            store.session.scalar(
                text("SELECT count(*) FROM paper_fills WHERE session_id=:sid"), {"sid": trial_id}
            )
            == 2
        )
        if failure == "storage":
            raise OperationalError("controlled storage failure", {}, RuntimeError("fixture"))
        store.session.execute(
            text("""
            UPDATE live_runtime_control
            SET lease_expires_at=clock_timestamp()-interval '1 second', revision=revision+1
            WHERE id='primary'
            """)
        )

    monkeypatch.setattr(OptionExecutionStore, "persist", fail_after_persist)
    error = OperationalError if failure == "storage" else RuntimeLeaseError
    with pytest.raises(error):
        runtime.evaluate(cut)
    assert wrote_fill == [True]
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        assert (trial.cursor, trial.checkpoint_hash) == before
        assert session.get(LiveInputEvent, cut.sequence) is not None
        assert cut.sequence > trial.cursor
        assert (
            session.scalar(
                text("SELECT cash FROM paper_accounts WHERE session_id=:sid"), {"sid": trial_id}
            )
            == cash
        )
        for table in ("paper_fills", "paper_positions", "paper_ledger_entries"):
            assert (
                session.scalar(
                    text(f"SELECT count(*) FROM {table} WHERE session_id=:sid"), {"sid": trial_id}
                )
                == 0
            )


def test_operator_request_after_rejected_restart_uses_new_barrier(postgres_factory):
    factory = postgres_factory
    trial_id, _, lease, market, _ = put_position(factory, False, await_expiry=False)
    lease = replace(lease, stream=uuid4(), epoch=uuid4())
    with factory.begin() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        trial.state, trial.reason = "PAUSED", "RECOVERY_REQUIRED"
        trial.revision += 1
        session.add(
            LiveStream(
                id=lease.stream,
                runtime_epoch=lease.epoch,
                provider="upstox",
                started_at=NOW + timedelta(seconds=2),
                decoder_digest="a" * 64,
                config_hash="b" * 64,
                metadata_hash="c" * 64,
                gap_summary={},
            )
        )
    runtime = OptionRuntime(factory, lease, market=market, adapters={})
    first = due(factory, lease, runtime, NOW + timedelta(seconds=2))
    with factory() as session:
        assert (
            session.get_one(LiveTrialSession, trial_id).reason == "EXPANDED_RECONCILIATION_FAILED"
        )
    identifier = queue(factory, trial_id, at=NOW + timedelta(seconds=3))
    (restart,) = runtime.due(now=NOW + timedelta(seconds=3))
    assert (
        restart.system_event_key == f"option-restart:{trial_id}:{lease.epoch}:operator:{identifier}"
    )
    second = due(factory, lease, runtime, NOW + timedelta(seconds=3))
    assert second.sequence > first.sequence
    due(factory, lease, runtime, NOW + timedelta(seconds=3.1))
    due(factory, lease, runtime, NOW + timedelta(seconds=3.2))
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        assert trial.state == "PAUSED" and trial.current_stream_id == lease.stream
        manual = trial.checkpoint["execution"]["state"]["operator_flatten"]
        assert manual["command_id"] == identifier and manual["status"] == "ACTIVE"


def test_rejected_held_projections_do_not_starve_restart_batch(postgres_factory):
    factory = postgres_factory
    lease = prepare_lease(factory)
    identifiers = set()
    for index in range(20):
        binding = binding_for(shadow=True)
        binding = binding.model_copy(
            update={"scope": binding.scope.model_copy(update={"configuration": f"lane-{index}"})}
        )
        adapter = ScriptedAdapter(binding)
        trial_id, binding, _ = prepare_instance(
            factory, OptionModel.MODEL6, strategy=(binding, adapter, basket_for())
        )
        start_instance(
            factory,
            lease,
            OptionRuntime(factory, lease, adapters={binding.adapter_identity: adapter}),
            trial_id,
        )
        with factory.begin() as session:
            trial = session.get_one(LiveTrialSession, trial_id)
            # A damaged held projection must reject reconciliation, but cannot
            # monopolize the first scheduling page on every subsequent poll.
            trial.checkpoint = {**trial.checkpoint, "position": {"id": str(uuid4())}}
            trial.checkpoint_hash = canonical_hash(trial.checkpoint)
            trial.state, trial.reason = "PAUSED", "RECOVERY_REQUIRED"
            trial.revision += 1
        identifiers.add(str(trial_id))
    lease = replace(lease, stream=uuid4(), epoch=uuid4())
    with factory.begin() as session:
        session.add(
            LiveStream(
                id=lease.stream,
                runtime_epoch=lease.epoch,
                provider="upstox",
                started_at=NOW,
                decoder_digest="a" * 64,
                config_hash="b" * 64,
                metadata_hash="c" * 64,
                gap_summary={},
            )
        )
    runtime = OptionRuntime(factory, lease, adapters={})
    visited = set()
    for count in (16, 4):
        timers = runtime.due(now=NOW)
        assert len(timers) == count
        for timer in timers:
            payload = json.loads(timer.payload_json)
            assert payload["trial_id"] not in visited
            visited.add(payload["trial_id"])
            runtime.evaluate(
                input_at(factory, lease, NOW, payload=payload, system_key=timer.system_event_key)
            )
    assert visited == identifiers
    assert runtime.due(now=NOW) == ()
