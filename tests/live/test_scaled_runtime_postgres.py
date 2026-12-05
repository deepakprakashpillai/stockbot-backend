"""Controlled scaled reducers on the committed journal and shared paper ledger."""

from datetime import timedelta

import pytest
from sqlalchemy import select, text

from app.db.models.live import LiveDecision, LiveInputEvent, LiveTrialSession
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.option_settlement import settlement_times
from app.domain.live.option_strategy import OptionIndex, OptionModel
from app.domain.live.scaled_strategy import ScaledState
from app.infrastructure.live.input_store import as_envelope
from app.infrastructure.live.option_runtime import OptionRuntime
from tests.live.test_option_execution_postgres import admit_due, input_at, install_ledger
from tests.live.test_option_strategy_postgres import prepare_instance, prepare_lease, start_instance
from tests.live.test_scaled_options import frame_for, setup


@pytest.mark.parametrize("index", [OptionIndex.SENSEX, OptionIndex.BANKNIFTY])
@pytest.mark.parametrize(
    "model,configuration,shadow",
    [
        (OptionModel.MODEL6, "6A", False),
        (OptionModel.MONTHLY_HEDGE, "6A-H-component", False),
        (OptionModel.MODEL5, "5A-original", True),
    ],
)
def test_scaled_registered_fixture_entry_restart_and_awaiting_settlement(
    postgres_factory, index, model, configuration, shadow
):
    factory = postgres_factory
    install_ledger(factory)
    # The helper creates independent shadow accounts for controlled ledger checks.
    binding, adapter = setup(
        index,
        model,
        configuration,
        shadow=True,
        returns=20 if index == OptionIndex.BANKNIFTY else None,
    )
    source_frame = frame_for(binding)
    now = source_frame.event.available_at
    chosen = adapter.reduce(adapter.initialize(binding), source_frame, None)
    request = chosen.request
    trial_id, binding, _ = prepare_instance(
        factory,
        model,
        execution=True,
        strategy=(binding, adapter, request.basket),
        fixture_window=(now - timedelta(hours=1), now + timedelta(hours=1)),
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
            return tuple(as_envelope(row) for row in rows), source_frame.market

        def strategy_inputs(self, *args):
            return source_frame.contracts, source_frame.calendar

    market = ControlledMarket()
    adapters = {adapter.adapter_identity: adapter}
    runtime = OptionRuntime(factory, lease, market=market, adapters=adapters)
    start_instance(factory, lease, runtime, trial_id)
    for row in source_frame.observations:
        runtime.evaluate(
            input_at(
                factory,
                lease,
                now,
                kind=InputKind.BAR_FINAL,
                key=row.instrument_key,
                source_at=now,
                origin=InputOrigin.REST_HISTORY,
                payload=dict(row.payload),
            )
        )
    admit_due(factory, lease, runtime, now + timedelta(milliseconds=1))
    runtime.evaluate(
        input_at(
            factory,
            lease,
            now + timedelta(milliseconds=2),
            kind=InputKind.MARKET_STATUS,
            payload={"segment_status": {"FIXTURE": "NORMAL_OPEN"}},
        )
    )
    for i, leg in enumerate(request.basket.legs):
        rich = leg.side == ("BUY" if model == OptionModel.MONTHLY_HEDGE else "SELL")
        bid, ask = ("30", "31") if rich else ("9", "10")
        last = input_at(
            factory,
            lease,
            now + timedelta(milliseconds=100 + i),
            kind=InputKind.QUOTE_PATCH,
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
        runtime.evaluate(last)
    runtime = OptionRuntime(factory, lease, market=market, adapters=adapters)
    admit_due(factory, lease, runtime, last.available_at + timedelta(seconds=1))
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        saved = ScaledState.model_validate_json(trial.checkpoint["state_json"])
        assert saved.phase == "HOLDING" and trial.checkpoint["position"] is not None
        assert session.execute(
            text("SELECT count(*) FROM paper_fills WHERE session_id=:sid"), {"sid": trial_id}
        ).scalar_one() == len(request.basket.legs)
        cash = session.execute(
            text("SELECT cash-starting_capital FROM paper_accounts WHERE session_id=:sid"),
            {"sid": trial_id},
        ).scalar_one()
        assert cash == (
            -22 * request.basket.legs[0].lot_size
            if model == OptionModel.MONTHLY_HEDGE
            else 20 * len(request.basket.legs) // 2 * request.basket.legs[0].lot_size
        )
        decision = session.scalar(
            select(LiveDecision)
            .where(
                LiveDecision.session_id == trial_id,
                LiveDecision.decision_type == "OPTION_STRATEGY_EVALUATION",
            )
            .order_by(LiveDecision.source_sequence.desc())
            .limit(1)
        )
        assert decision.outputs["relative_volatility"]["index"] == index
    close, _ = settlement_times(source_frame.calendar, binding.scope.expiry)
    runtime.evaluate(input_at(factory, lease, close))
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        assert trial.checkpoint["position"]["status"] == "AWAITING_SETTLEMENT"
        assert (
            ScaledState.model_validate_json(trial.checkpoint["state_json"]).phase
            == "AWAITING_SETTLEMENT"
        )
