from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint
from app.domain.live.algorithm import IntentAction
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.option_execution import OptionAccount, OptionAttempt, maximum_loss
from app.domain.live.option_strategy import BasketRequest, OptionBasket, OptionLeg
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteView

NOW = datetime(2026, 11, 30, 9, 50, tzinfo=UTC)


def event(sequence, seconds, kind=InputKind.TIMER, generation=1):
    stamp = NOW + timedelta(seconds=seconds)
    return InputEnvelope(
        UUID(int=1),
        UUID(int=2),
        sequence,
        kind,
        "INDEX" if kind == InputKind.QUOTE_PATCH else None,
        None,
        stamp,
        stamp,
        sequence,
        generation,
        InputOrigin.WS_UPDATE if kind == InputKind.QUOTE_PATCH else InputOrigin.SYSTEM,
        "a" * 64,
        {},
        (),
    )


def attempt(legs=2, *, hedge=False):
    roles = [("PE", "SELL", 25000), ("PE", "BUY", 24500)]
    if hedge:
        roles = [
            (kind, "BUY" if side == "SELL" else "SELL", strike) for kind, side, strike in roles
        ]
    if legs == 4:
        roles += [("CE", "SELL", 25500), ("CE", "BUY", 25700)]
    basket = OptionBasket(
        legs=tuple(
            OptionLeg(
                snapshot_id=uuid4(),
                key=f"TEST|{kind}{strike}",
                expiry=date(2026, 12, 1),
                strike=Decimal(strike),
                option_type=kind,
                side=side,
                lot_size=65,
                tick_size=Decimal("0.05"),
            )
            for kind, side, strike in roles
        )
    )
    request = BasketRequest(
        id=uuid4(), position_id=uuid4(), action=IntentAction.ENTRY, basket=basket
    )
    return OptionAttempt(
        request, event(1, 0, InputKind.INTENT_ACTIVATION), NOW, timedelta(seconds=30), NOW
    )


def books(pending, sequence=2, seconds=0, *, closing=False):
    result = {}
    for leg in pending.request.basket.legs:
        # Credit spread: sold option 15 bid; protective option 5 ask.
        bid, ask = ("15", "16") if leg.strike in (25000, 25500) else ("4", "5")
        if closing:
            bid, ask = ("7", "8") if leg.strike in (25000, 25500) else ("3", "4")
        result[leg.key] = QuoteView(leg.key).apply(
            QuotePatch(
                leg.key,
                NOW + timedelta(seconds=seconds),
                InputOrigin.WS_UPDATE,
                {
                    QuoteField.BID_PRICE: Decimal(bid),
                    QuoteField.ASK_PRICE: Decimal(ask),
                    QuoteField.BID_UNITS: 65,
                    QuoteField.ASK_UNITS: 65,
                },
            ),
            sequence,
        )
    return result


def filled(pending, *, start=0, sequence=3, closing=False):
    views = books(pending, sequence - 1, start, closing=closing)
    feed = event(sequence - 1, start, InputKind.QUOTE_PATCH)
    step = pending.advance(event(sequence, start), views, feed, session_ready=True)
    assert step.fill is None and step.attempt is not None
    step = step.attempt.advance(event(sequence + 1, start + 1), views, feed, session_ready=True)
    assert step.fill is not None and step.attempt is None
    return step.fill


@pytest.mark.parametrize("legs", [2, 4])
def test_credit_baskets_fill_and_close_atomically_with_round_trip_fees(legs):
    pending = attempt(legs)
    entry = filled(pending)
    assert entry.cash_flow == Decimal(650 * (legs // 2))
    assert maximum_loss(entry) == Decimal(32500 - entry.cash_flow + 100 * legs)
    account = OptionAccount().apply(entry)
    exit_request = pending.request.model_copy(update={"id": uuid4(), "action": IntentAction.EXIT})
    closing = OptionAttempt(
        exit_request,
        event(10, 10, InputKind.INTENT_ACTIVATION),
        NOW + timedelta(seconds=9),
        timedelta(seconds=30),
        NOW,
    )
    exit_fill = filled(closing, start=10, sequence=12, closing=True)
    assert exit_fill.cash_flow == Decimal(-325 * (legs // 2))
    closed = account.apply(exit_fill)
    assert closed.entry is None and len(closed.trades) == 1
    assert closed.trades[0].fees == Decimal(100 * legs)
    assert closed.trades[0].net_pnl == Decimal(325 * (legs // 2) - 100 * legs)
    assert closed.trades[0].exit.trigger_at < exit_fill.at
    with pytest.raises(ValueError, match="already applied"):
        closed.apply(exit_fill)
    with pytest.raises(ValueError, match="Held position"):
        account.apply(replace(entry, request=entry.request.model_copy(update={"id": uuid4()})))


def test_monthly_hedge_debit_and_maximum_loss_have_correct_signs():
    entry = filled(attempt(hedge=True))
    assert entry.cash_flow == Decimal(-780)
    assert maximum_loss(entry) == Decimal(980)


@pytest.mark.parametrize("cause", ["quantity", "crossed", "stale", "gap", "connection", "session"])
def test_bad_intermediate_cut_restarts_the_entire_one_second_wait(cause):
    pending = attempt()
    views = books(pending)
    feed = event(2, 0, InputKind.QUOTE_PATCH)
    first = pending.advance(event(3, 0), views, feed, session_ready=True).attempt
    assert first is not None and first.initial is not None
    cut = event(4, 0.5)
    bad = dict(views)
    key = pending.request.basket.legs[0].key
    field, value = (QuoteField.BID_UNITS, 64)
    if cause == "crossed":
        field, value = QuoteField.BID_PRICE, Decimal(99)
    if cause in ("quantity", "crossed"):
        bad[key] = bad[key].apply(
            QuotePatch(key, cut.received_at, InputOrigin.WS_UPDATE, {field: value}), 4
        )
    if cause == "stale":
        cut = event(4, 31)
    if cause == "gap":
        cut = replace(cut, kind=InputKind.GAP)
    if cause == "connection":
        cut = replace(cut, connection_generation=2)
    step = first.advance(cut, bad, feed, session_ready=cause != "session")
    assert step.attempt is not None and step.attempt.initial is None and step.fill is None
    seconds = 32 if cause == "stale" else 1
    generation = cut.connection_generation
    feed = event(5, seconds, InputKind.QUOTE_PATCH, generation)
    views = books(pending, 5, seconds)
    step = step.attempt.advance(
        event(6, seconds, generation=generation), views, feed, session_ready=True
    )
    assert step.fill is None and step.attempt is not None
    step = step.attempt.advance(
        event(7, seconds + 0.99, generation=generation), views, feed, session_ready=True
    )
    assert step.fill is None and step.attempt is not None
    step = step.attempt.advance(
        event(8, seconds + 1, generation=generation), views, feed, session_ready=True
    )
    assert step.fill is not None


def test_adverse_price_and_tick_rounding_without_percentage_slippage():
    pending = attempt()
    first_views = books(pending)
    feed = event(2, 0, InputKind.QUOTE_PATCH)
    first = pending.advance(event(3, 0), first_views, feed, session_ready=True).attempt
    assert first is not None
    key = pending.request.basket.legs[0].key
    later = dict(first_views)
    later[key] = later[key].apply(
        QuotePatch(
            key,
            NOW + timedelta(seconds=1),
            InputOrigin.WS_UPDATE,
            {
                QuoteField.BID_PRICE: Decimal("14.03"),
                QuoteField.ASK_PRICE: Decimal("15"),
                QuoteField.BID_UNITS: 65,
                QuoteField.ASK_UNITS: 65,
            },
        ),
        4,
    )
    step = first.advance(event(6, 1), later, event(5, 1, InputKind.QUOTE_PATCH), session_ready=True)
    assert step.fill is not None and step.fill.prices == (Decimal("14.00"), Decimal("5"))


def test_entry_window_retry_and_exit_alert_do_not_share_a_deadline():
    pending = attempt()
    step = pending.advance(event(2, 60), {}, None, session_ready=False)
    assert step.outcome == "ENTRY_RETRY_PENDING" and step.retry_at == NOW + timedelta(minutes=5)
    retry = replace(
        pending,
        activation=event(3, 300, InputKind.INTENT_ACTIVATION),
        scheduled_at=NOW + timedelta(minutes=5),
        attempt_number=2,
    )
    assert retry.request.position_id == pending.request.position_id
    assert retry.advance(event(4, 360), {}, None, session_ready=False).outcome == "SKIP_LEGS"
    exit_request = pending.request.model_copy(update={"action": IntentAction.EXIT})
    closing = replace(pending, request=exit_request)
    step = closing.advance(event(2, 300), {}, None, session_ready=False)
    assert step.alert and step.attempt is not None
    step = step.attempt.advance(event(3, 301), {}, None, session_ready=False)
    assert not step.alert and step.attempt is not None
    exit_fill = filled(step.attempt, start=900, sequence=5, closing=True)
    assert exit_fill.trigger_at == NOW and exit_fill.at == NOW + timedelta(seconds=901)


def test_replayed_or_backwards_execution_cut_cannot_advance():
    pending = attempt()
    with pytest.raises(ValueError, match="journal"):
        pending.advance(pending.activation, {}, None, session_ready=False)
    step = pending.advance(event(3, 1), {}, None, session_ready=False)
    assert step.attempt is not None
    with pytest.raises(ValueError, match="journal"):
        step.attempt.advance(event(4, 0.5), {}, None, session_ready=False)


def test_retry_window_expiry_during_one_second_wait_has_distinct_skip_reason():
    pending = attempt()
    pending = replace(
        pending,
        attempt_number=2,
        activation=event(1, 300, InputKind.INTENT_ACTIVATION),
        scheduled_at=NOW + timedelta(minutes=5),
    )
    views = books(pending, 2, 359.5)
    feed = event(2, 359.5, InputKind.QUOTE_PATCH)
    first = pending.advance(event(3, 359.5), views, feed, session_ready=True)
    assert first.attempt is not None and first.attempt.initial is not None
    final = first.attempt.advance(event(4, 360), views, feed, session_ready=True)
    assert final.outcome == "SKIP_WINDOW" and final.fill is None and final.retry_at is None


def test_restart_during_one_second_wait_uses_exact_saved_journal_evidence():
    pending = attempt()
    views = books(pending)
    feed = event(2, 0, InputKind.QUOTE_PATCH)
    first_cut = event(3, 0)
    step = pending.advance(first_cut, views, feed, session_ready=True)
    assert step.attempt is not None
    journal = {1: pending.activation, 3: first_cut}
    saved = OptionExecutionCheckpoint(OptionAccount(), step.attempt).snapshot()
    restored = OptionExecutionCheckpoint.restore(saved, journal.__getitem__, cursor=3)
    assert restored.attempt == step.attempt
    assert restored.attempt is not None
    step = restored.attempt.advance(event(4, 1), views, feed, session_ready=True)
    assert step.fill is not None
    account = restored.account.apply(step.fill)
    journal[4] = step.fill.final.cut
    completed = OptionExecutionCheckpoint(account, None).snapshot()
    assert (
        OptionExecutionCheckpoint.restore(completed, journal.__getitem__, cursor=4).account
        == account
    )
    with pytest.raises(ValueError, match="already applied"):
        OptionExecutionCheckpoint.restore(completed, journal.__getitem__, cursor=4).account.apply(
            step.fill
        )
    with pytest.raises(LiveDomainError, match="future"):
        OptionExecutionCheckpoint.restore(saved, journal.__getitem__, cursor=2)
    journal[3] = replace(first_cut, content_hash="b" * 64)
    with pytest.raises(LiveDomainError, match="does not match"):
        OptionExecutionCheckpoint.restore(saved, journal.__getitem__, cursor=3)


def test_four_leg_exit_retains_adverse_short_ask_from_initial_mixed_quote_cut():
    pending = attempt(4)
    entry = filled(pending)
    request = pending.request.model_copy(update={"id": uuid4(), "action": IntentAction.EXIT})
    closing = OptionAttempt(
        request,
        event(10, 2, InputKind.INTENT_ACTIVATION),
        NOW + timedelta(seconds=2),
        timedelta(seconds=30),
        NOW + timedelta(seconds=2),
    )
    initial_books = books(pending, sequence=11, seconds=2.1)
    updated = books(pending, sequence=12, seconds=2.1, closing=True)
    first_key = pending.request.basket.legs[0].key
    initial_books[first_key] = updated[first_key]
    first_cut = event(12, 2.1, InputKind.QUOTE_PATCH)
    step = closing.advance(first_cut, initial_books, first_cut, session_ready=True)
    assert step.attempt is not None and step.fill is None
    final_cut = event(13, 3.1, InputKind.QUOTE_PATCH)
    result = step.attempt.advance(
        final_cut,
        books(pending, sequence=13, seconds=3.1, closing=True),
        final_cut,
        session_ready=True,
    )
    assert result.fill is not None
    assert result.fill.prices == (Decimal(8), Decimal(3), Decimal(16), Decimal(3))
    account = OptionAccount().apply(entry).apply(result.fill)
    assert account.trades[-1].fees == 400 and account.trades[-1].net_pnl == -270
