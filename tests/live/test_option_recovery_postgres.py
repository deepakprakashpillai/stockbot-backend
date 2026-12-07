"""Expanded restart must preserve money, pending identity and fresh-book recovery."""

import json
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.db.models.live import LiveStream, LiveTrialSession
from app.db.models.option_strategy import OptionStrategyInstance
from app.db.repositories.option_strategy import restore_option_strategy
from app.domain.live.events import InputKind
from app.infrastructure.live.option_execution_store import OptionExecutionStore
from app.infrastructure.live.option_runtime import OptionRuntime
from tests.live.test_model6_paper import NOW
from tests.live.test_model6_runtime_postgres import put_position
from tests.live.test_option_execution_postgres import admit_due, input_at


@pytest.mark.parametrize("filled_before_restart", [False, True])
def test_restart_reconciles_entry_then_recovers_after_thirty_healthy_seconds(
    postgres_factory, filled_before_restart
):
    factory = postgres_factory
    trial_id, binding, old_lease, market, basket = put_position(
        factory, False, await_expiry=False, fill_entry=filled_before_restart
    )
    lease = replace(old_lease, stream=uuid4(), epoch=uuid4())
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
    runtime = OptionRuntime(factory, lease, market=market)
    (restart,) = runtime.due(now=NOW + timedelta(seconds=2))
    runtime.evaluate(
        input_at(
            factory,
            lease,
            NOW + timedelta(seconds=2),
            payload=json.loads(restart.payload_json),
            system_key=restart.system_event_key,
        )
    )
    if not filled_before_restart:
        admit_due(factory, lease, runtime, NOW + timedelta(seconds=2.001))
    runtime.evaluate(
        input_at(
            factory,
            lease,
            NOW + timedelta(seconds=2.002),
            generation=2,
            kind=InputKind.MARKET_STATUS,
            payload={"segment_status": {"FIXTURE": "NORMAL_OPEN"}},
        )
    )
    for second in range(3, 36):
        for i, leg in enumerate(basket.legs):
            bid, ask = ("15", "16") if leg.side == "SELL" else ("4", "5")
            runtime.evaluate(
                input_at(
                    factory,
                    lease,
                    NOW + timedelta(seconds=second, milliseconds=i),
                    generation=2,
                    kind=InputKind.QUOTE_PATCH,
                    key=leg.key,
                    payload={
                        "fields": {
                            "bid_price": bid,
                            "ask_price": ask,
                            "bid_units": 75,
                            "ask_units": 75,
                        }
                    },
                )
            )
        if second == 20:
            runtime = OptionRuntime(factory, lease, market=market)
            with factory() as session:
                trial = session.get_one(LiveTrialSession, trial_id)
                _, checkpoint = restore_option_strategy(
                    trial, session.get_one(OptionStrategyInstance, trial_id)
                )
                execution = OptionExecutionStore(session, trial, binding, checkpoint)
                assert execution.state.recovery.blocked
                assert (execution.state.account.entry is not None) == filled_before_restart
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        _, checkpoint = restore_option_strategy(
            trial, session.get_one(OptionStrategyInstance, trial_id)
        )
        execution = OptionExecutionStore(session, trial, binding, checkpoint)
        execution.reconcile()
        assert not execution.state.recovery.blocked and len(execution.state.recovery.gaps) == 1
        assert execution.state.recovery.gaps[0].ended_at is not None
        assert execution.state.account.entry is not None and not execution.state.account.trades
        assert (
            session.execute(
                text("SELECT count(*) FROM paper_fills WHERE session_id=:sid"), {"sid": trial_id}
            ).scalar_one()
            == 2
        )
        assert (
            session.execute(
                text("SELECT cash-starting_capital FROM paper_accounts WHERE session_id=:sid"),
                {"sid": trial_id},
            ).scalar_one()
            == 750
        )


def install_session_guard(factory) -> None:
    """Install the production session-transition trigger (migration 17) in this schema."""
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[2] / "migrations/versions/20261121_17_live_foundation.py"
    ).read_text()
    start = source.index("CREATE FUNCTION live_guard_session()")
    end = source.index("$$ LANGUAGE plpgsql", start) + len("$$ LANGUAGE plpgsql")
    with factory.begin() as session:
        session.execute(text(source[start:end]))
        session.execute(
            text(
                "CREATE TRIGGER protect_live_trial_session BEFORE UPDATE ON live_trial_sessions"
                " FOR EACH ROW EXECUTE FUNCTION live_guard_session()"
            )
        )


def test_restart_refused_by_the_database_guard_stays_paused_without_failing(
    postgres_factory,
):
    # Production forbids a system restart from moving a paused trial to a new stream
    # (only an operator RESUME may). The runtime must keep running and leave it paused.
    factory = postgres_factory
    trial_id, binding, old_lease, market, basket = put_position(
        factory, False, await_expiry=False, fill_entry=True
    )
    lease = replace(old_lease, stream=uuid4(), epoch=uuid4())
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
    with factory() as session:
        before = session.get_one(LiveTrialSession, trial_id)
        previous_stream, previous_revision = before.current_stream_id, before.revision
    install_session_guard(factory)
    runtime = OptionRuntime(factory, lease, market=market)
    (restart,) = runtime.due(now=NOW + timedelta(seconds=2))
    runtime.evaluate(
        input_at(
            factory,
            lease,
            NOW + timedelta(seconds=2),
            payload=json.loads(restart.payload_json),
            system_key=restart.system_event_key,
        )
    )
    with factory() as session:
        after = session.get_one(LiveTrialSession, trial_id)
        assert (after.state, after.reason) == ("PAUSED", "RECOVERY_REQUIRED")
        assert after.current_stream_id == previous_stream
        assert after.revision == previous_revision
        assert after.checkpoint["position"] is not None
    # Once handled for this runtime epoch it is not rescheduled in a loop.
    assert runtime.due(now=NOW + timedelta(seconds=3)) == ()
