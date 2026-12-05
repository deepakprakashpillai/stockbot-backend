"""Controlled lifecycle checks; real ledger assertions live in PostgreSQL tests."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from app.domain.live.algorithm import State
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.option_strategy import PositionStatus
from app.infrastructure.live import option_execution_store
from tests.live.test_option_execution import event, filled
from tests.live.test_option_execution_store import store_for
from tests.live.test_option_market_inputs import calendar_for
from tests.live.test_option_settlement import CLOSE, evidence


def held_store():
    store, _, checkpoint, pending = store_for()
    entry = filled(pending)
    store.state = replace(
        store.state, account=store.state.account.apply(entry), signal_complete=True
    )
    return store, store.project(checkpoint), entry


def cut_at(at, sequence=100):
    return replace(event(sequence, 0), received_at=at, available_at=at)


def test_missing_official_price_waits_then_becomes_unresolved_without_booking(monkeypatch):
    store, checkpoint, entry = held_store()
    monkeypatch.setattr(option_execution_store, "visible_publication", lambda *args: None)
    store.advance(cut_at(CLOSE), None, calendar=calendar_for())
    assert store.project(checkpoint).position.status == PositionStatus.AWAITING_SETTLEMENT
    assert store.state.account.entry == entry and not store.state.account.settlements
    store.advance(
        cut_at(CLOSE + timedelta(days=1) - timedelta(hours=5, minutes=30), 101),
        None,
        calendar=calendar_for(),
    )
    assert store.project(checkpoint).position.status == PositionStatus.UNRESOLVED
    assert store.notices.count("UNRESOLVED_SETTLEMENT_ALERT") == 1
    store.advance(cut_at(CLOSE + timedelta(days=1), 102), None, calendar=calendar_for())
    assert store.notices.count("UNRESOLVED_SETTLEMENT_ALERT") == 1
    assert store.fill is None and store.settlement is None and store.state.account.entry == entry


def test_verified_settlement_can_resolve_while_paused_without_any_quotes(monkeypatch):
    store, checkpoint, entry = held_store()
    proof = evidence("24750")
    monkeypatch.setattr(
        option_execution_store,
        "visible_publication",
        lambda *args: (entry.request.position_id, proof),
    )
    store.advance(cut_at(proof.available_at), None, calendar=calendar_for(), trading_enabled=False)
    assert store.project(checkpoint).position is None
    assert store.state.outcome == "OFFICIAL_SETTLED" and store.fill is None
    assert store.state.account.settlements[0].result.net_pnl == entry.cash_flow - 250 * 65 - 200
    assert store.context().read()["settlement_status"] == "SETTLED"
    store.advance(
        cut_at(proof.available_at + timedelta(seconds=1), 101),
        None,
        calendar=calendar_for(),
        trading_enabled=False,
    )
    assert len(store.state.account.settlements) == 1


def test_provisional_candle_estimate_never_authorizes_settlement(monkeypatch):
    store, checkpoint, entry = held_store()
    monkeypatch.setattr(option_execution_store, "visible_publication", lambda *args: None)
    bar = replace(
        cut_at(CLOSE, 99),
        kind=InputKind.BAR_FINAL,
        origin=InputOrigin.REST_HISTORY,
        instrument_key="FIXTURE|SPOT",
        source_at=CLOSE,
        payload={"close": "24750", "fidelity": "PROVIDER_COMPLETE"},
    )
    market = State.freeze(
        "stockbot.option-market-context.v1", {"profile": {"spot_key": "FIXTURE|SPOT"}}
    )
    store.advance(cut_at(CLOSE, 100), market, calendar=calendar_for(), observations=(bar,))
    context = store.context().read()
    assert context["provisional"] and context["provisional_spot"] == "24750"
    assert Decimal(context["provisional_net_estimate"]) == entry.cash_flow - 250 * 65 - 200
    assert store.state.account.entry == entry and store.settlement is None
    assert store.project(checkpoint).position.status == PositionStatus.AWAITING_SETTLEMENT
