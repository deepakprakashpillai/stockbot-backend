from datetime import timedelta

import pytest
from sqlalchemy import select, text

from app.db.models.live import LiveInputEvent, LiveTrialSession
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.expiry_condors import Model4State, Model5State
from app.domain.live.model2_expanded import ExpandedModel2State
from app.domain.live.option_strategy import OptionModel
from app.infrastructure.live.input_store import as_envelope
from app.infrastructure.live.option_runtime import OptionRuntime
from tests.live import test_model2_expanded as expanded_model2
from tests.live.test_expiry_condors import NOW, frame, master, opening, setup
from tests.live.test_option_execution_postgres import admit_due, input_at, install_ledger
from tests.live.test_option_strategy_postgres import prepare_instance, prepare_lease, start_instance


@pytest.mark.parametrize("model", [OptionModel.MODEL4, OptionModel.MODEL5, OptionModel.MODEL2])
def test_expiry_condor_journal_entry_stop_or_hold_and_ledger(postgres_factory, model):
    factory = postgres_factory
    install_ledger(factory)
    is_model2 = model == OptionModel.MODEL2
    now = expanded_model2.NOW if is_model2 else NOW
    binding, adapter = (
        expanded_model2.setup(shadow=True) if is_model2 else setup(model, shadow=True)
    )
    contracts = expanded_model2.master() if is_model2 else master()
    initial_frame = expanded_model2.frame() if is_model2 else frame(reference=opening())
    sample = adapter.reduce(adapter.initialize(binding), initial_frame, None)
    trial_id, binding, _ = prepare_instance(
        factory,
        model,
        execution=True,
        strategy=(binding, adapter, sample.request.basket),
        fixture_window=(now - timedelta(hours=1), now + timedelta(days=2)),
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
            return tuple(as_envelope(row) for row in rows), initial_frame.market

        def strategy_inputs(self, session, trial, instance, event):
            return contracts, initial_frame.calendar

    market, adapters = ControlledMarket(), {adapter.adapter_identity: adapter}
    runtime = OptionRuntime(factory, lease, market=market, adapters=adapters)
    start_instance(factory, lease, runtime, trial_id)
    for key, close in (("FIXTURE|SPOT", "25400"), ("FIXTURE|VIX", "14")):
        runtime.evaluate(
            input_at(
                factory,
                lease,
                now,
                kind=InputKind.BAR_FINAL,
                key=key,
                source_at=now,
                origin=InputOrigin.REST_HISTORY,
                payload={
                    "start": (now - timedelta(minutes=5)).isoformat(),
                    "end": now.isoformat(),
                    "close": close,
                    "fidelity": "PROVIDER_COMPLETE",
                },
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

    def quote_basket(seconds, closing=False):
        for i, leg in enumerate(sample.request.basket.legs):
            bid, ask = (
                (("22", "23") if leg.side == "SELL" else ("2", "3"))
                if closing
                else (("15", "16") if leg.side == "SELL" else ("4", "5"))
            )
            if is_model2:
                bid, ask = (
                    (("45", "46") if leg.side == "SELL" else ("5", "6"))
                    if closing
                    else (("30", "31") if leg.side == "SELL" else ("9", "10"))
                )
            last = input_at(
                factory,
                lease,
                now + timedelta(seconds=seconds, milliseconds=i),
                kind=InputKind.QUOTE_PATCH,
                key=leg.key,
                payload={
                    "fields": {"bid_price": bid, "ask_price": ask, "bid_units": 75, "ask_units": 75}
                },
            )
            runtime.evaluate(last)
        return last

    last = quote_basket(0.1)
    runtime = OptionRuntime(factory, lease, market=market, adapters=adapters)
    admit_due(factory, lease, runtime, last.available_at + timedelta(seconds=1))
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        assert trial.state == "RUNNING" and trial.checkpoint["position"] is not None
        assert (
            session.execute(
                text("SELECT count(*) FROM paper_fills WHERE session_id=:id"), {"id": trial_id}
            ).scalar_one()
            == 4
        )
    quote_basket(2, closing=True)
    if model in {OptionModel.MODEL4, OptionModel.MODEL2}:
        admit_due(factory, lease, runtime, now + timedelta(seconds=2.01))
        runtime.evaluate(input_at(factory, lease, now + timedelta(seconds=2.02)))
        runtime = OptionRuntime(factory, lease, market=market, adapters=adapters)
        admit_due(factory, lease, runtime, now + timedelta(seconds=3.02))
        with factory() as session:
            trial = session.get_one(LiveTrialSession, trial_id)
            saved = (
                ExpandedModel2State.model_validate_json(trial.checkpoint["state_json"])
                if is_model2
                else Model4State.model_validate_json(trial.checkpoint["state_json"])
            )
            assert (
                saved.phase == "CLOSED"
                and (saved.exit_requested if is_model2 else saved.stop_requested)
                and trial.checkpoint["position"] is None
            )
            result = (
                session.execute(
                    text("""SELECT p.realized_net,a.cash-a.starting_capital delta,
                (SELECT sum(amount) FROM paper_ledger_entries l WHERE l.session_id=p.session_id) ledger
                FROM paper_positions p JOIN paper_accounts a USING(session_id) WHERE p.session_id=:id"""),
                    {"id": trial_id},
                )
                .mappings()
                .one()
            )
            expected = -3550 if is_model2 else -2050
            assert result["realized_net"] == result["delta"] == result["ledger"] == expected
            if is_model2:
                assert saved.risk_result is not None and saved.risk.losing_streak == 1
    else:
        runtime.evaluate(input_at(factory, lease, NOW + timedelta(hours=6, minutes=10)))
        with factory() as session:
            trial = session.get_one(LiveTrialSession, trial_id)
            saved = Model5State.model_validate_json(trial.checkpoint["state_json"])
            assert saved.phase == "AWAITING_SETTLEMENT" and trial.checkpoint["position"] is not None
            assert (
                session.execute(
                    text(
                        "SELECT count(*) FROM paper_intents WHERE session_id=:id AND action='EXIT'"
                    ),
                    {"id": trial_id},
                ).scalar_one()
                == 0
            )
