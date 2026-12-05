"""Paper-flatten queue, owner isolation and reducer-independent execution."""

import json
from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from app.db.models.live import LiveStream, LiveTrialEvent, LiveTrialSession
from app.db.models.option_strategy import OptionStrategyInstance
from app.db.repositories.option_strategy import restore_option_strategy
from app.domain.live.events import InputKind
from app.domain.live.option_operator import FlattenCommand
from app.infrastructure.live.option_execution_store import OptionExecutionStore
from app.infrastructure.live.option_operator_store import queue_paper_flatten
from app.infrastructure.live.option_runtime import OptionRuntime
from tests.live.test_model6_paper import NOW
from tests.live.test_model6_runtime_postgres import put_position
from tests.live.test_option_execution_postgres import input_at


def queue(
    factory,
    trial_id,
    *,
    principal="test-owner",
    key="flatten-once",
    reason="Manual paper exit",
    at=NOW + timedelta(seconds=2),
):
    with factory.begin() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        row = queue_paper_flatten(
            session,
            trial_id,
            FlattenCommand(
                principal=principal,
                expected_revision=trial.revision,
                idempotency_key=key,
                reason=reason,
            ),
            now=at,
        )
        return row.payload["command_id"]


def due(factory, lease, runtime, at):
    values = runtime.due(now=at)
    assert len(values) == 1
    value = values[0]
    cut = input_at(
        factory,
        lease,
        at,
        kind=value.kind,
        payload=json.loads(value.payload_json),
        system_key=value.system_event_key,
        generation=value.connection_generation,
    )
    runtime.evaluate(cut)
    return cut


def test_owner_scope_and_idempotent_operator_queue(postgres_factory):
    factory = postgres_factory
    trial_id, _, _, _, _ = put_position(factory, False, await_expiry=False)
    with pytest.raises(ValueError, match="own"):
        queue(factory, trial_id, principal="another-owner")
    first = queue(factory, trial_id)
    assert queue(factory, trial_id) == first
    with pytest.raises(ValueError, match="Idempotency"):
        queue(factory, trial_id, reason="Different request")
    with factory() as session:
        requests = session.scalars(
            select(LiveTrialEvent).where(
                LiveTrialEvent.session_id == trial_id,
                LiveTrialEvent.event_type == "OPTION_FLATTEN_REQUESTED",
            )
        ).all()
        assert len(requests) == 1


@pytest.mark.parametrize("restart_capture", [False, True])
def test_flatten_while_paused_without_reducer_survives_restart_and_books_one_exit(
    postgres_factory, restart_capture
):
    factory = postgres_factory
    trial_id, binding, lease, market, basket = put_position(factory, False, await_expiry=False)
    with factory.begin() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        trial.state, trial.reason = "PAUSED", "OPERATOR_PAUSE"
        trial.revision += 1
    identifier = queue(factory, trial_id)
    runtime = OptionRuntime(factory, lease, market=market, adapters={})
    barrier = due(factory, lease, runtime, NOW + timedelta(seconds=2.1))
    runtime.evaluate(barrier)
    due(factory, lease, runtime, NOW + timedelta(seconds=2.2))
    if restart_capture:
        lease = replace(lease, stream=uuid4(), epoch=uuid4())
        with factory.begin() as session:
            session.add(
                LiveStream(
                    id=lease.stream,
                    runtime_epoch=lease.epoch,
                    provider="upstox",
                    started_at=NOW + timedelta(seconds=3),
                    decoder_digest="a" * 64,
                    config_hash="b" * 64,
                    metadata_hash="c" * 64,
                    gap_summary={},
                )
            )
        runtime = OptionRuntime(factory, lease, market=market, adapters={})
        due(factory, lease, runtime, NOW + timedelta(seconds=3))
        due(factory, lease, runtime, NOW + timedelta(seconds=3.1))
    runtime.evaluate(
        input_at(
            factory,
            lease,
            NOW + timedelta(seconds=3.2),
            kind=InputKind.MARKET_STATUS,
            generation=2 if restart_capture else 1,
            payload={"segment_status": {"FIXTURE": "NORMAL_OPEN"}},
        )
    )
    for second in range(4, 38 if restart_capture else 7):
        for i, leg in enumerate(basket.legs):
            bid, ask = ("7", "8") if leg.side == "SELL" else ("3", "4")
            runtime.evaluate(
                input_at(
                    factory,
                    lease,
                    NOW + timedelta(seconds=second, milliseconds=i),
                    kind=InputKind.QUOTE_PATCH,
                    generation=2 if restart_capture else 1,
                    key=leg.key,
                    payload={
                        "fields": {
                            "bid_price": bid,
                            "ask_price": ask,
                            "bid_units": leg.lot_size,
                            "ask_units": leg.lot_size,
                        }
                    },
                )
            )
        runtime = OptionRuntime(factory, lease, market=market, adapters={})
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        _, checkpoint = restore_option_strategy(
            trial, session.get_one(OptionStrategyInstance, trial_id)
        )
        execution = OptionExecutionStore(session, trial, binding, checkpoint)
        execution.reconcile()
        assert trial.state == "PAUSED" and checkpoint.position is None
        assert execution.state.operator_flatten.command_id == UUID(identifier)
        assert execution.state.operator_flatten.status == "CLOSED"
        assert execution.state.account.trades[0].net_pnl == 175
        assert (
            session.execute(
                text("SELECT count(*) FROM paper_fills WHERE session_id=:sid"), {"sid": trial_id}
            ).scalar_one()
            == 4
        )
        assert (
            session.execute(
                text("SELECT cash-starting_capital FROM paper_accounts WHERE session_id=:sid"),
                {"sid": trial_id},
            ).scalar_one()
            == 175
        )
        assert (
            len(
                session.scalars(
                    select(LiveTrialEvent).where(
                        LiveTrialEvent.session_id == trial_id,
                        LiveTrialEvent.event_type == "OPTION_FLATTEN_APPLIED",
                    )
                ).all()
            )
            == 1
        )
        assert (
            session.scalar(
                select(LiveTrialEvent.sequence)
                .where(
                    LiveTrialEvent.session_id == trial_id,
                    LiveTrialEvent.event_type == "OPTION_ALERT",
                    LiveTrialEvent.payload["code"].astext == "OPERATOR_PAPER_FLATTEN_CLOSED",
                )
                .limit(1)
            )
            is not None
        )


def test_pending_entry_is_cancelled_without_fills(postgres_factory):
    factory = postgres_factory
    trial_id, _, lease, market, _ = put_position(
        factory, False, await_expiry=False, fill_entry=False
    )
    queue(factory, trial_id)
    runtime = OptionRuntime(factory, lease, market=market, adapters={})
    due(factory, lease, runtime, NOW + timedelta(seconds=2.1))
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        assert trial.state == "PAUSED" and trial.checkpoint["position"] is None
        assert trial.checkpoint["execution"]["state"]["operator_flatten"]["status"] == "NO_POSITION"
        assert (
            session.execute(
                text("SELECT count(*) FROM paper_fills WHERE session_id=:sid"), {"sid": trial_id}
            ).scalar_one()
            == 0
        )
