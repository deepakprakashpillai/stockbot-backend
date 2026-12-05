"""Real PostgreSQL integration; skipped explicitly when no disposable DB exists."""

import importlib.util
import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.db.models.live import LiveInputEvent, LiveTrialSession
from app.domain.live.algorithm import IntentAction
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.option_strategy import EntryAcceptance, OptionModel
from app.domain.live.values import canonical_hash
from app.infrastructure.live import option_execution_store
from app.infrastructure.live.input_store import as_envelope
from app.infrastructure.live.option_runtime import OptionRuntime
from tests.live.test_option_strategy_postgres import (
    journal_event,
    prepare_instance,
    prepare_lease,
    start_instance,
)


def install_ledger(factory):
    path = Path(__file__).resolve().parents[2] / "migrations/versions/20261121_19_paper_ledger.py"
    spec = importlib.util.spec_from_file_location("option_test_ledger", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with factory.begin() as session:
        session.execute(
            text("""CREATE FUNCTION live_reject_evidence_change() RETURNS trigger
            LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'Immutable evidence'; END; $$""")
        )
        module.op = SimpleNamespace(execute=lambda sql: session.execute(text(sql)))
        module.upgrade()


def input_at(
    factory,
    lease,
    at,
    *,
    kind=InputKind.TIMER,
    key=None,
    payload=None,
    generation=1,
    system_key=None,
    origin=None,
    source_at=None,
):
    payload = payload or {}
    with factory.begin() as session:
        row = LiveInputEvent(
            stream_id=lease.stream,
            runtime_epoch=lease.epoch,
            schema_version="stockbot.live-input.v1",
            kind=kind,
            origin=origin
            or (
                InputOrigin.WS_UPDATE
                if kind in {InputKind.QUOTE_PATCH, InputKind.MARKET_STATUS}
                else InputOrigin.SYSTEM
            ),
            instrument_key=key,
            received_at=at,
            available_at=at,
            ingress_monotonic_ns=1,
            connection_generation=generation,
            payload=payload,
            quality=["FIXTURE_ONLY"],
            content_hash=canonical_hash(payload),
            system_event_key=system_key,
            source_at=source_at,
        )
        session.add(row)
        session.flush()
        return as_envelope(row)


def admit_due(factory, lease, runtime, at):
    values = runtime.due(now=at)
    assert len(values) == 1
    value = values[0]
    event = input_at(
        factory,
        lease,
        at,
        kind=value.kind,
        payload=json.loads(value.payload_json),
        generation=value.connection_generation,
        system_key=value.system_event_key,
    )
    runtime.evaluate(event)
    assert runtime.due(now=at) == ()
    return event


@pytest.mark.parametrize(
    "model,leg_count,fail_ledger,rejection",
    [
        (OptionModel.MODEL6, 2, False, None),
        (OptionModel.MODEL4, 4, False, None),
        (OptionModel.MODEL6, 2, True, None),
        (OptionModel.MODEL4, 4, True, None),
        (OptionModel.MODEL6, 2, False, "SKIP_CREDIT"),
        (OptionModel.MODEL4, 4, False, "SKIP_MAXLOSS"),
    ],
)
def test_runtime_restart_fills_and_shared_ledger_reconcile(
    postgres_factory, model, leg_count, fail_ledger, rejection, monkeypatch
):
    factory = postgres_factory
    install_ledger(factory)
    trial_id, binding, adapter = prepare_instance(factory, model, execution=True)
    lease = prepare_lease(factory)
    adapters = {binding.adapter_identity: adapter}
    runtime = OptionRuntime(factory, lease, adapters=adapters)
    start_instance(factory, lease, runtime, trial_id)
    if rejection is not None:
        limits = (
            EntryAcceptance(kind="CREDIT", minimum_credit_points="11")
            if rejection == "SKIP_CREDIT"
            else EntryAcceptance(kind="CREDIT", minimum_credit_points="14", maximum_loss_inr="1000")
        )
        adapter.request = adapter.request.model_copy(update={"entry_acceptance": limits})
    source = journal_event(factory, lease)
    runtime.evaluate(source)
    entry = adapter.request
    adapter.request = None
    activated = admit_due(factory, lease, runtime, source.available_at + timedelta(milliseconds=1))
    now = source.available_at
    runtime.evaluate(
        input_at(
            factory,
            lease,
            now + timedelta(milliseconds=2),
            kind=InputKind.MARKET_STATUS,
            payload={"segment_status": {"FIXTURE": "NORMAL_OPEN"}},
        )
    )

    def quote_basket(request, seconds, closing=False):
        for i, leg in enumerate(request.basket.legs):
            bid, ask = ("15", "16") if leg.side == "SELL" else ("4", "5")
            if closing:
                bid, ask = ("7", "8") if leg.side == "SELL" else ("3", "4")
            cut = input_at(
                factory,
                lease,
                now + timedelta(seconds=seconds, milliseconds=i),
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
            runtime.evaluate(cut)
        return cut

    first = quote_basket(entry, 0.1)
    runtime = OptionRuntime(factory, lease, adapters=adapters)  # restore mid-wait
    if fail_ledger:

        def refuse_fill(*args, **kwargs):
            raise ValueError("Controlled ledger failure")

        monkeypatch.setattr(option_execution_store, "persist_paper_fill", refuse_fill)
        due = runtime.due(now=first.available_at + timedelta(seconds=1))
        assert len(due) == 1
        timer = input_at(
            factory,
            lease,
            first.available_at + timedelta(seconds=1),
            payload=json.loads(due[0].payload_json),
            generation=due[0].connection_generation,
            system_key=due[0].system_event_key,
        )
        runtime.evaluate(timer)
        with factory() as session:
            trial = session.get_one(LiveTrialSession, trial_id)
            assert trial.state == "PAUSED" and trial.cursor == first.sequence
            assert trial.checkpoint["position"] is None
            assert trial.checkpoint["pending_request"]["id"] == str(entry.id)
            assert (
                session.execute(
                    text("SELECT count(*) FROM paper_fills WHERE session_id=:id"), {"id": trial_id}
                ).scalar_one()
                == 0
            )
            assert session.execute(
                text("SELECT cash=starting_capital FROM paper_accounts WHERE session_id=:id"),
                {"id": trial_id},
            ).scalar_one()
        return
    filled = admit_due(factory, lease, runtime, first.available_at + timedelta(seconds=1))
    runtime.evaluate(filled)  # redelivery cannot duplicate cash or fills
    if rejection is not None:
        runtime = OptionRuntime(factory, lease, adapters=adapters)
        assert runtime.due(now=now + timedelta(minutes=5)) == ()
        with factory() as session:
            trial = session.get_one(LiveTrialSession, trial_id)
            assert trial.state == "RUNNING" and trial.checkpoint["position"] is None
            state = trial.checkpoint["execution"]["state"]
            assert (
                state["signal_complete"]
                and state["retry"] is None
                and state["outcome"] == rejection
            )
            assert (
                session.execute(
                    text("SELECT state FROM paper_intents WHERE session_id=:id"), {"id": trial_id}
                ).scalar_one()
                == "REJECTED"
            )
            assert (
                session.execute(
                    text("SELECT count(*) FROM paper_fills WHERE session_id=:id"), {"id": trial_id}
                ).scalar_one()
                == 0
            )
            assert (
                session.execute(
                    text("SELECT count(*) FROM paper_ledger_entries WHERE session_id=:id"),
                    {"id": trial_id},
                ).scalar_one()
                == 0
            )
            assert session.execute(
                text("SELECT cash=starting_capital FROM paper_accounts WHERE session_id=:id"),
                {"id": trial_id},
            ).scalar_one()
        return
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        assert trial.checkpoint["position"]["id"] == str(entry.position_id)
        assert (
            session.execute(
                text("SELECT count(*) FROM paper_fills WHERE session_id=:id"), {"id": trial_id}
            ).scalar_one()
            == leg_count
        )
        assert (
            session.execute(
                text(
                    "SELECT sum(amount) FROM paper_ledger_entries WHERE session_id=:id AND kind='FEE'"
                ),
                {"id": trial_id},
            ).scalar_one()
            == 0
        )
    adapter.request = entry.model_copy(update={"id": uuid4(), "action": IntentAction.EXIT})
    runtime.evaluate(input_at(factory, lease, now + timedelta(seconds=2)))
    closing = adapter.request
    adapter.request = None
    admit_due(factory, lease, runtime, now + timedelta(seconds=2.01))
    first = quote_basket(closing, 2.1, closing=True)
    runtime = OptionRuntime(factory, lease, adapters=adapters)
    admit_due(factory, lease, runtime, first.available_at + timedelta(seconds=1))
    with factory() as session:
        trial = session.get_one(LiveTrialSession, trial_id)
        assert trial.state == "RUNNING" and trial.checkpoint["position"] is None
        row = (
            session.execute(
                text("""SELECT p.status,p.realized_net,a.cash,a.starting_capital,
            (SELECT sum(amount) FROM paper_ledger_entries l WHERE l.session_id=p.session_id) delta,
            (SELECT count(*) FROM paper_fills f WHERE f.session_id=p.session_id) fills
            FROM paper_positions p JOIN paper_accounts a USING(session_id)
            WHERE p.session_id=:id"""),
                {"id": trial_id},
            )
            .mappings()
            .one()
        )
        assert row["status"] == "CLOSED" and row["fills"] == leg_count * 2
        assert row["cash"] - row["starting_capital"] == row["delta"] == row["realized_net"]
        # Closing quotes arrive leg by leg after activation. The first short
        # updates to ask=8 before the initial qualified cut; the second short
        # in a condor still has ask=16. Adverse rechecking must retain that 16,
        # even though all later short asks are 8. Protective sale bids are 3.
        expected_exit_prices = [Decimal(8), Decimal(3)]
        if leg_count == 4:
            expected_exit_prices += [Decimal(16), Decimal(3)]
        saved_exit = trial.checkpoint["execution"]["state"]["account"]["trades"][-1]["exit"]
        assert [Decimal(price) for price in saved_exit["prices"]] == expected_exit_prices
        exit_cost = sum(
            (price if leg.side == "SELL" else -price) * leg.lot_size
            for leg, price in zip(entry.basket.legs, expected_exit_prices, strict=True)
        )
        assert row["realized_net"] == 650 * (leg_count // 2) - exit_cost - 100 * leg_count
        assert activated.sequence < filled.sequence
