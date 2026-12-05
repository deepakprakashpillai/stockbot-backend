"""Disposable PostgreSQL acceptance for official settlement and ledger idempotency."""

import importlib.util
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from app.application.live.ownership import RuntimeLease
from app.db.models.live import LiveRuntimeControl, LiveStream, LiveTrialSession
from app.db.models.option_strategy import OptionStrategyInstance
from app.db.repositories.option_strategy import restore_option_strategy, unresolved_option_blocker
from app.domain.live.model6 import Model6State
from app.domain.live.monthly_hedge import MonthlyHedgeState
from app.domain.live.option_execution import terminal_cash_flow
from app.domain.live.option_settlement import settlement_times
from app.infrastructure.live.option_execution_store import OptionExecutionStore
from app.infrastructure.live.option_runtime import OptionRuntime
from app.infrastructure.live.option_settlement_store import save_publication
from tests.live import test_model6_runtime_postgres as put_fixture
from tests.live.test_model6_paper import frame
from tests.live.test_option_execution_postgres import input_at
from tests.live.test_option_settlement import evidence


def install_settlement(factory):
    path = (
        Path(__file__).resolve().parents[2] / "migrations/versions/20261124_23_option_settlement.py"
    )
    spec = importlib.util.spec_from_file_location("test_settlement_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with factory.begin() as session:
        module.op = SimpleNamespace(
            execute=lambda sql: session.execute(
                text(
                    sql.replace(
                        "CREATE TABLE option_settlement_publications",
                        "CREATE TABLE IF NOT EXISTS option_settlement_publications",
                    )
                )
            )
        )
        module.upgrade()


@pytest.mark.parametrize("hedge", [False, True])
@pytest.mark.parametrize("unresolved_first", [False, True])
def test_official_resolution_after_restart_reconciles_without_quote_fills(
    postgres_factory, hedge, unresolved_first
):
    factory = postgres_factory
    put_fixture.test_registered_put_reducer_drives_journal_entry_and_holds_after_restart(
        factory, hedge
    )
    install_settlement(factory)
    with factory() as session:
        trial = session.scalar(select(LiveTrialSession))
        trial_id = trial.id
        instance = session.get_one(OptionStrategyInstance, trial_id)
        binding, checkpoint = restore_option_strategy(trial, instance)
        control = session.get_one(LiveRuntimeControl, "primary")
        stream = session.get_one(LiveStream, trial.current_stream_id)
        lease = RuntimeLease(control.owner_uuid, control.fence, stream.id, stream.runtime_epoch)
        entry = OptionExecutionStore(session, trial, binding, checkpoint).state.account.entry
        close, deadline = settlement_times(frame().calendar, binding.scope.expiry)

    class Market:
        def frame(self, *args):
            return (), frame().market

        def strategy_inputs(self, *args):
            return None, frame().calendar

    runtime = OptionRuntime(factory, lease, market=Market())
    at = deadline if unresolved_first else close + timedelta(hours=1)
    if unresolved_first:
        assert at is not None
        runtime.evaluate(input_at(factory, lease, at))
        with factory() as session:
            trial = session.get_one(LiveTrialSession, trial_id)
            assert trial.checkpoint["position"]["status"] == "UNRESOLVED"
            assert unresolved_option_blocker(session, binding) == trial_id
            sibling = binding.model_copy(
                update={"scope": binding.scope.model_copy(update={"owner": "another-owner"})}
            )
            assert unresolved_option_blocker(session, sibling) is None
    proof = evidence(
        "24000",
        expiry=binding.scope.expiry,
        published_at=close + timedelta(minutes=20),
        verified_at=at,
        available_at=at,
    )
    with factory.begin() as session:
        save_publication(session, proof)
    runtime = OptionRuntime(factory, lease, market=Market())
    cut = input_at(factory, lease, at + timedelta(seconds=1))
    runtime.evaluate(cut)
    runtime.evaluate(cut)
    runtime.evaluate(input_at(factory, lease, at + timedelta(seconds=2)))
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        restored_binding, saved = restore_option_strategy(
            trial, session.get_one(OptionStrategyInstance, trial_id)
        )
        execution = OptionExecutionStore(session, trial, restored_binding, saved)
        execution.reconcile()
        assert trial.checkpoint["position"] is None
        assert (MonthlyHedgeState if hedge else Model6State).model_validate_json(
            saved.state_json
        ).phase == "CLOSED"
        assert len(execution.state.account.settlements) == 1 and not execution.state.account.trades
        expected = entry.cash_flow + terminal_cash_flow(entry.request.basket, proof.price) - 200
        assert execution.state.account.settlements[0].result.net_pnl == expected
        assert (
            session.execute(
                text("SELECT count(*) FROM option_paper_settlements WHERE session_id=:sid"),
                {"sid": trial_id},
            ).scalar_one()
            == 1
        )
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
            == expected
        )
        assert unresolved_option_blocker(session, binding) is None
