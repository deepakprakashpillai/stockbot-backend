from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, text

from app.db.models.live import LiveInputEvent, LiveTrialSession
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.model6 import Model6State, select_model6_nifty
from app.domain.live.monthly_hedge import MonthlyHedgeState, select_monthly_hedge_nifty
from app.infrastructure.live.input_store import as_envelope
from app.infrastructure.live.option_runtime import OptionRuntime
from tests.live.test_model6_paper import NOW, frame, master_for, setup
from tests.live.test_monthly_hedge import MONTHLY
from tests.live.test_monthly_hedge import setup as hedge_setup
from tests.live.test_option_execution_postgres import admit_due, input_at, install_ledger
from tests.live.test_option_strategy_postgres import prepare_instance, prepare_lease, start_instance


@pytest.mark.parametrize("hedge", [False, True])
def test_registered_put_reducer_drives_journal_entry_and_holds_after_restart(
    postgres_factory, hedge
):
    put_position(postgres_factory, hedge)


def put_position(factory, hedge, *, await_expiry=True, fill_entry=True, preparation_id=None):
    install_ledger(factory)
    binding, adapter = hedge_setup(shadow=True) if hedge else setup(shadow=True)
    master = master_for(expiry=MONTHLY) if hedge else master_for()
    selected = (
        select_monthly_hedge_nifty(master, expiry=MONTHLY, spot=Decimal(25400), vix=Decimal(14))
        if hedge
        else select_model6_nifty(
            master,
            expiry=binding.scope.expiry,
            spot=Decimal(25400),
            vix=Decimal(14),
            configuration="6A",
        )
    )
    trial_id, binding, _ = prepare_instance(
        factory,
        binding.scope.model,
        execution=True,
        strategy=(binding, adapter, selected.basket),
        preparation_id=preparation_id,
        fixture_window=(NOW - timedelta(hours=1), NOW + timedelta(days=30)),
    )
    lease = prepare_lease(factory)

    class ControlledMarket:
        def frame(self, session, trial, instance, event):
            rows = session.scalars(
                select(LiveInputEvent)
                .where(
                    LiveInputEvent.stream_id == event.stream_id,
                    LiveInputEvent.runtime_epoch == event.runtime_epoch,
                    LiveInputEvent.sequence <= event.sequence,
                    LiveInputEvent.available_at <= event.available_at,
                    LiveInputEvent.kind == InputKind.BAR_FINAL,
                )
                .order_by(LiveInputEvent.sequence)
            )
            return tuple(as_envelope(row) for row in rows), frame().market

        def strategy_inputs(self, session, trial, instance, event):
            return master, frame().calendar

    market = ControlledMarket()
    runtime = OptionRuntime(factory, lease, market=market)
    start_instance(factory, lease, runtime, trial_id)
    for key, close in (("FIXTURE|SPOT", "25400"), ("FIXTURE|VIX", "14")):
        runtime.evaluate(
            input_at(
                factory,
                lease,
                NOW,
                kind=InputKind.BAR_FINAL,
                key=key,
                source_at=NOW,
                origin=InputOrigin.REST_HISTORY,
                payload={
                    "start": (NOW - timedelta(minutes=5)).isoformat(),
                    "end": NOW.isoformat(),
                    "close": close,
                    "fidelity": "PROVIDER_COMPLETE",
                },
            )
        )
    admit_due(factory, lease, runtime, NOW + timedelta(milliseconds=1))
    runtime.evaluate(
        input_at(
            factory,
            lease,
            NOW + timedelta(milliseconds=2),
            kind=InputKind.MARKET_STATUS,
            payload={"segment_status": {"FIXTURE": "NORMAL_OPEN"}},
        )
    )
    for i, leg in enumerate(selected.basket.legs):
        rich = leg.side == ("BUY" if hedge else "SELL")
        bid, ask = ("15", "16") if rich else ("4", "5")
        last = input_at(
            factory,
            lease,
            NOW + timedelta(milliseconds=100 + i),
            kind=InputKind.QUOTE_PATCH,
            key=leg.key,
            payload={
                "fields": {"bid_price": bid, "ask_price": ask, "bid_units": 75, "ask_units": 75}
            },
        )
        runtime.evaluate(last)
    runtime = OptionRuntime(factory, lease, market=market)
    if not fill_entry:
        return trial_id, binding, lease, market, selected.basket
    admit_due(factory, lease, runtime, last.available_at + timedelta(seconds=1))
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        saved = (MonthlyHedgeState if hedge else Model6State).model_validate_json(
            trial.checkpoint["state_json"]
        )
        assert trial.state == "RUNNING" and saved.phase == "HOLDING"
        assert trial.checkpoint["position"]["id"] == str(saved.signal_id)
        assert saved.spot == 25400 and saved.vix == 14
        assert (
            session.execute(
                text("SELECT count(*) FROM paper_fills WHERE session_id=:id"), {"id": trial_id}
            ).scalar_one()
            == 2
        )
        assert session.execute(
            text("SELECT cash-starting_capital FROM paper_accounts WHERE session_id=:id"),
            {"id": trial_id},
        ).scalar_one() == (-900 if hedge else 750)
    if not await_expiry:
        return trial_id, binding, lease, market, selected.basket
    runtime.evaluate(
        input_at(
            factory,
            lease,
            NOW + timedelta(days=(binding.scope.expiry - NOW.date()).days, minutes=10),
        )
    )
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        saved = (MonthlyHedgeState if hedge else Model6State).model_validate_json(
            trial.checkpoint["state_json"]
        )
        assert saved.phase == "AWAITING_SETTLEMENT" and trial.checkpoint["position"] is not None
        assert (
            session.execute(
                text("SELECT count(*) FROM paper_intents WHERE session_id=:id AND action='EXIT'"),
                {"id": trial_id},
            ).scalar_one()
            == 0
        )
    return trial_id, binding, lease, market, selected.basket
