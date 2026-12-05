from dataclasses import replace
from datetime import datetime, time, timedelta
from decimal import Decimal, localcontext
from uuid import NAMESPACE_URL, uuid5

import pytest

from app.domain.live.algorithm import State
from app.domain.live.option_contracts import DailyOptionMaster, ListedOption
from app.domain.live.option_daily_history import (
    DailyCloseHistory,
    VerifiedDailyClose,
    qualify_daily_ratio,
)
from app.domain.live.option_strategy import OptionIndex, OptionModel
from app.domain.live.scaled_options import select_scaled_options
from app.domain.live.scaled_strategy import STATE_SCHEMA, ScaledState, scaled_input_deadline
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.scaled_strategy_adapter import scaled_fixture_adapter
from tests.live.test_model6_paper import NOW, bar
from tests.live.test_model6_paper import frame as base_frame
from tests.live.test_option_market_inputs import calendar_for
from tests.live.test_option_strategy import EXPIRY, binding_for


def master(index, day, expiry, *, lot=25, missing=()):
    start, stop = (74000, 89000) if index == OptionIndex.SENSEX else (47000, 62000)
    return DailyOptionMaster(
        index,
        day,
        tuple(
            ListedOption(
                snapshot_id=uuid5(NAMESPACE_URL, f"scaled:{index}:{expiry}:{kind}:{strike}:{lot}"),
                key=f"FIXTURE|{index}:{expiry}:{kind}:{strike}",
                index=index,
                snapshot_date=day,
                expiry=expiry,
                strike=Decimal(strike),
                option_type=kind,
                lot_size=lot,
                tick_size=Decimal("0.05"),
                source_hash="a" * 64,
            )
            for kind in ("CE", "PE")
            for strike in range(start, stop + 1, 100)
            if (kind, strike) not in missing
        ),
    )


@pytest.mark.parametrize(
    "index,spot", [(OptionIndex.SENSEX, "82000"), (OptionIndex.BANKNIFTY, "55000")]
)
@pytest.mark.parametrize(
    "model,config,fraction,credit",
    [
        (OptionModel.MODEL2, "primary_200", "0.008", None),
        (OptionModel.MODEL2, "alternative_150", "0.006", None),
        (OptionModel.MODEL4, "primary_150", "0.006", "0.00055"),
        (OptionModel.MODEL4, "wing_200", "0.008", "0.00055"),
        (OptionModel.MODEL5, "5A-v0.2", "0.02", "0.0004"),
        (OptionModel.MODEL5, "5A-alt", "0.02", "0.0004"),
        (OptionModel.MODEL6, "6A", "0.02", "0.00002"),
        (OptionModel.MODEL6, "6B", "0.02", "0.00002"),
        (OptionModel.MONTHLY_HEDGE, "6A-H-component", "0.02", None),
    ],
)
def test_all_scaled_shapes_and_thresholds_use_dynamic_lots(
    index, spot, model, config, fraction, credit
):
    day = EXPIRY if model in {OptionModel.MODEL4, OptionModel.MODEL5} else NOW.date()
    selected = select_scaled_options(
        master(index, day, EXPIRY, lot=37),
        expiry=EXPIRY,
        spot=Decimal(spot),
        vix=Decimal(14),
        model=model,
        configuration=config,
        bank_ratio=Decimal("1.2"),
    )
    assert selected.basket is not None and selected.reason is None
    assert selected.raw_width == Decimal(spot) * Decimal(fraction)
    assert selected.minimum_credit == (Decimal(spot) * Decimal(credit) if credit else None)
    assert all(leg.lot_size == 37 for leg in selected.basket.legs)
    assert selected.applied_ratio == (Decimal("1.2") if index == OptionIndex.BANKNIFTY else 1)
    assert selected.effective_vix == (Decimal("16.8") if index == OptionIndex.BANKNIFTY else 14)
    assert selected.flag_maximum_loss_above == (12500 if model == OptionModel.MODEL2 else None)
    if len(selected.basket.legs) == 2:
        first, second = selected.basket.legs
        assert first.strike - second.strike == selected.width
        assert first.side == ("BUY" if model == OptionModel.MONTHLY_HEDGE else "SELL")
    else:
        call, call_wing, put, put_wing = selected.basket.legs
        assert call_wing.strike - call.strike == put.strike - put_wing.strike == selected.width


def test_frozen_sensex_model_two_example_is_reproduced_without_a_cap_or_guessed_filters():
    selected = select_scaled_options(
        master(OptionIndex.SENSEX, NOW.date(), EXPIRY),
        expiry=EXPIRY,
        spot=Decimal(82000),
        vix=Decimal(14),
        model=OptionModel.MODEL2,
        configuration="primary_200",
    )
    assert [leg.strike for leg in selected.basket.legs] == [82700, 83400, 81300, 80600]
    assert selected.width == 700 and selected.minimum_credit is None
    with pytest.raises(ValueError, match="D04"):
        scaled_fixture_adapter(model=OptionModel.MODEL2, index=OptionIndex.SENSEX)


def test_width_tie_and_missing_protective_contract_are_blocked():
    selected = select_scaled_options(
        master(OptionIndex.SENSEX, NOW.date(), EXPIRY),
        expiry=EXPIRY,
        spot=Decimal(82500),
        vix=Decimal(14),
        model=OptionModel.MODEL6,
        configuration="6A",
    )
    assert selected.basket is None and selected.reason == "D03_WING_ROUNDING_TIE"
    contracts = master(OptionIndex.SENSEX, NOW.date(), EXPIRY)
    chosen = select_scaled_options(
        contracts,
        expiry=EXPIRY,
        spot=Decimal(82000),
        vix=Decimal(14),
        model=OptionModel.MODEL6,
        configuration="6A",
    )
    long = chosen.basket.legs[1]
    contracts = master(OptionIndex.SENSEX, NOW.date(), EXPIRY, missing=(("PE", int(long.strike)),))
    blocked = select_scaled_options(
        contracts,
        expiry=EXPIRY,
        spot=Decimal(82000),
        vix=Decimal(14),
        model=OptionModel.MODEL6,
        configuration="6A",
    )
    assert blocked.reason == "D03_MISSING_WING_SUBSTITUTION"


def history_for(index, day, factor="1.2"):
    dates = tuple(
        row.session_date for row in calendar_for(index).calendar.sessions if row.session_date < day
    )[-21:]
    rows = []
    with localcontext() as ctx:
        ctx.prec = 34
        price = Decimal(100)
        for i, when in enumerate(dates):
            price *= Decimal(1) + Decimal((i % 5) - 2) / 1000
            target = Decimal(1000) * (price / 100) ** Decimal(factor)
            for name, value in ((OptionIndex.NIFTY, price), (index, target)):
                rows.append(
                    VerifiedDailyClose(
                        index=name,
                        session_date=when,
                        close=value,
                        available_at=datetime.combine(when, time(18), EXCHANGE_ZONE),
                        source_reference="FIXTURE_OFFICIAL_CLOSE",
                        source_hash=canonical_hash({"index": name, "day": when.isoformat()}),
                        verified_official_close=True,
                        fixture_only=True,
                    )
                )
    return DailyCloseHistory(index=index, session_date=day, observations=tuple(rows))


@pytest.mark.parametrize("count", [19, 20])
@pytest.mark.parametrize("factor,bounded", [("0.5", "0.8"), ("1.2", "1.2"), ("2", "1.6")])
def test_daily_ratio_hypotheses_are_aligned_and_clipped(count, factor, bounded):
    day = datetime(2026, 12, 28).date()
    ratio = qualify_daily_ratio(
        history_for(OptionIndex.BANKNIFTY, day, factor),
        index=OptionIndex.BANKNIFTY,
        calendar=calendar_for(OptionIndex.BANKNIFTY),
        at=datetime.combine(day, time(15, 20), EXCHANGE_ZONE),
        return_count=count,
        fixture_only=True,
    )
    assert abs(ratio.value - Decimal(bounded)) < Decimal("1e-25")
    assert len(ratio.sessions) == count + 1 and not ratio.flags


def test_missing_closes_fallback_is_distinct_from_unanswered_lookback_and_zero_denominator():
    day = datetime(2026, 12, 28).date()
    options = dict(
        index=OptionIndex.BANKNIFTY,
        calendar=calendar_for(OptionIndex.BANKNIFTY),
        at=datetime.combine(day, time(15, 20), EXCHANGE_ZONE),
        fixture_only=True,
    )
    missing = qualify_daily_ratio(None, return_count=20, **options)
    assert missing.value == Decimal("1.2") and missing.flags == ("R_DEFAULT",)
    unknown = qualify_daily_ratio(None, return_count=None, **options)
    assert unknown.value is None and unknown.flags == ("D02_LOOKBACK_UNRESOLVED",)
    data = history_for(OptionIndex.BANKNIFTY, day)
    data = data.model_copy(
        update={
            "observations": tuple(
                row.model_copy(update={"close": Decimal(100)})
                if row.index == OptionIndex.NIFTY
                else row
                for row in data.observations
            )
        }
    )
    invalid = qualify_daily_ratio(data, return_count=20, **options)
    assert invalid.value is None and invalid.flags == ("D02_UNRESOLVED_ZERO_NIFTY_VOLATILITY",)


@pytest.mark.parametrize("fault", ["future", "today", "fixture", "duplicate", "wrong_index"])
def test_daily_history_cannot_leak_future_or_foreign_closes(fault):
    day = datetime(2026, 12, 28).date()
    data = history_for(OptionIndex.BANKNIFTY, day)
    row = data.observations[-1]
    if fault == "future":
        row = row.model_copy(
            update={"available_at": datetime.combine(day, time(9, 16), EXCHANGE_ZONE)}
        )
    elif fault == "today":
        row = row.model_copy(update={"session_date": day})
    elif fault == "fixture":
        row = row.model_copy(update={"fixture_only": False})
    elif fault == "wrong_index":
        row = row.model_copy(update={"index": OptionIndex.SENSEX})
    rows = (*data.observations, row) if fault == "duplicate" else (*data.observations[:-1], row)
    with pytest.raises(ValueError):
        qualify_daily_ratio(
            data.model_copy(update={"observations": rows}),
            index=OptionIndex.BANKNIFTY,
            calendar=calendar_for(OptionIndex.BANKNIFTY),
            at=datetime.combine(day, time(15, 20), EXCHANGE_ZONE),
            return_count=20,
            fixture_only=True,
        )


def setup(
    index=OptionIndex.SENSEX, model=OptionModel.MODEL6, config="6A", *, shadow=False, returns=None
):
    expiry = (
        datetime(2026, 12, 29).date()
        if index == OptionIndex.BANKNIFTY or model == OptionModel.MONTHLY_HEDGE
        else EXPIRY
    )
    adapter = scaled_fixture_adapter(model=model, index=index, return_count=returns)
    binding = binding_for(model, shadow=shadow)
    binding = binding.model_copy(
        update={
            "scope": binding.scope.model_copy(
                update={"index": index, "expiry": expiry, "configuration": config}
            ),
            "code_version": adapter.adapter_identity[1],
            "adapter_version": adapter.adapter_identity[2],
            "state_schema": adapter.state_schema,
            "policy_version": adapter.policy_version,
            "policy_hash": adapter.policy_hash,
            "artifact_hash": adapter.artifact_hash,
        }
    )
    return binding, adapter


def frame_for(
    binding,
    *,
    at=None,
    sequence=100,
    execution=None,
    history=None,
    reference=None,
    observations=True,
):
    scope = binding.scope
    calendar = calendar_for(scope.index)
    if at is None:
        day = (
            calendar.hedge_entry_day(scope.expiry)
            if scope.model == OptionModel.MONTHLY_HEDGE
            else scope.expiry
            if scope.model == OptionModel.MODEL5
            else calendar.calendar.previous_session(scope.expiry).session_date
        )
        at = datetime.combine(
            day, time(9, 20) if scope.model == OptionModel.MODEL5 else time(15, 20), EXCHANGE_ZONE
        )
    spot = "82000" if scope.index == OptionIndex.SENSEX else "55000"
    rows = (
        (
            bar(sequence - 2, "FIXTURE|SPOT", spot, end=at),
            bar(sequence - 1, "FIXTURE|VIX", "14", end=at),
        )
        if observations
        else ()
    )
    frame = base_frame(
        sequence,
        (at - NOW).total_seconds(),
        observations=rows,
        calendar=calendar,
        master=master(scope.index, at.date(), scope.expiry),
        execution=execution,
    )
    context = frame.market.read()
    context.update(
        {
            "daily_close_history": history.model_dump(mode="json") if history else None,
            "opening_reference": reference.model_dump(mode="json") if reference else None,
        }
    )
    return replace(frame, market=State.freeze(frame.market.schema, context))


@pytest.mark.parametrize("index", [OptionIndex.SENSEX, OptionIndex.BANKNIFTY])
@pytest.mark.parametrize(
    "model,config,shadow",
    [
        (OptionModel.MODEL6, "6A", False),
        (OptionModel.MODEL6, "6B", True),
        (OptionModel.MONTHLY_HEDGE, "6A-H-component", False),
        (OptionModel.MODEL5, "5A-original", True),
    ],
)
def test_scaled_reducers_select_independent_requests_with_no_rupee_cap(
    index, model, config, shadow
):
    binding, adapter = setup(
        index, model, config, shadow=shadow, returns=20 if index == OptionIndex.BANKNIFTY else None
    )
    output = adapter.reduce(adapter.initialize(binding), frame_for(binding), None)
    assert output.request is not None
    limits = output.request.entry_acceptance
    assert limits.maximum_loss_inr is None
    assert limits.minimum_credit_points == (
        None
        if model == OptionModel.MONTHLY_HEDGE
        else Decimal("32.8")
        if model == OptionModel.MODEL5 and index == OptionIndex.SENSEX
        else Decimal(22)
        if model == OptionModel.MODEL5
        else Decimal("1.64")
        if index == OptionIndex.SENSEX
        else Decimal("1.1")
    )
    saved = ScaledState.model_validate_json(output.state_json)
    assert saved.daily_ratio.value == (Decimal("1.2") if index == OptionIndex.BANKNIFTY else None)
    if index == OptionIndex.BANKNIFTY:
        assert saved.daily_ratio.flags == ("R_DEFAULT",)
    assert (
        adapter.reduce(
            State(STATE_SCHEMA, output.state_json), frame_for(binding, sequence=110), None
        ).request
        is None
    )


def test_bank_unresolved_lookback_and_all_real_scaled_bindings_remain_blocked():
    with pytest.raises(ValueError, match="D02"):
        setup(OptionIndex.BANKNIFTY)
    binding, adapter = setup()
    with pytest.raises(ValueError, match="REAL_FEED"):
        adapter.initialize(binding.model_copy(update={"fixture_only": False}))
    with pytest.raises(ValueError):
        other, shadow_adapter = setup(config="6B")
        shadow_adapter.initialize(other)


def test_scaled_retry_reprices_spot_and_keeps_daily_ratio_and_signal():
    binding, adapter = setup(OptionIndex.BANKNIFTY, returns=20)
    initial = frame_for(binding)
    first = adapter.reduce(adapter.initialize(binding), initial, None)
    when = initial.event.available_at + timedelta(minutes=5)
    feedback = State.freeze(
        "stockbot.option-execution-context.v1",
        {
            "retry_at": when,
            "retry_position_id": str(first.request.position_id),
            "outcome": "ENTRY_RETRY_PENDING",
        },
    )
    frame = frame_for(binding, at=when, sequence=200, execution=feedback)
    new_spot = replace(
        frame.observations[0], payload=dict(frame.observations[0].payload) | {"close": "56000"}
    )
    retry = adapter.reduce(
        State(STATE_SCHEMA, first.state_json),
        replace(frame, observations=(new_spot, frame.observations[1])),
        None,
    )
    assert (
        retry.request.attempt_number == 2 and retry.request.position_id == first.request.position_id
    )
    assert retry.request.id != first.request.id and retry.request.basket != first.request.basket
    assert retry.request.entry_acceptance.minimum_credit_points == Decimal("1.12")
    assert (
        ScaledState.model_validate_json(retry.state_json).daily_ratio
        == ScaledState.model_validate_json(first.state_json).daily_ratio
    )


def test_scaled_missing_inputs_have_the_shared_durable_deadline():
    binding, adapter = setup()
    frame = frame_for(binding, observations=False)
    waiting = adapter.reduce(adapter.initialize(binding), frame, None)
    state = State(STATE_SCHEMA, waiting.state_json)
    assert scaled_input_deadline(state) == frame.event.available_at + timedelta(seconds=60)
    missed = adapter.reduce(
        state,
        replace(
            frame,
            event=replace(
                frame.event,
                sequence=101,
                available_at=frame.event.available_at + timedelta(seconds=60),
                received_at=frame.event.available_at + timedelta(seconds=60),
            ),
        ),
        None,
    )
    assert missed.request is None and missed.reasons == ("SKIP_DATA",)


@pytest.mark.parametrize("index", [OptionIndex.SENSEX, OptionIndex.BANKNIFTY])
@pytest.mark.parametrize("gap,skipped", [("0.19", True), ("0.21", False)])
def test_primary_model_five_uses_the_opening_ratio_and_verified_previous_close(index, gap, skipped):
    from app.domain.live.expiry_condors import OpeningGapReference

    binding, adapter = setup(
        index, OptionModel.MODEL5, "5A-v0.2", returns=20 if index == OptionIndex.BANKNIFTY else None
    )
    decision = frame_for(binding)
    spot = Decimal(82000 if index == OptionIndex.SENSEX else 55000)
    factor = Decimal("1.2") if index == OptionIndex.BANKNIFTY else Decimal(1)
    with localcontext() as ctx:
        ctx.prec = 34
        move = spot * Decimal(14) * factor / 100 / Decimal(252).sqrt()
        previous = spot - Decimal(gap) * move
    opening = datetime.combine(binding.scope.expiry, time(9, 15), EXCHANGE_ZONE)
    reference = OpeningGapReference(
        schema_version="stockbot.verified-opening-reference.v1",
        index=index,
        session_date=binding.scope.expiry,
        previous_session=decision.calendar.calendar.previous_session(
            binding.scope.expiry
        ).session_date,
        previous_close=previous,
        opening_spot=spot,
        opening_vix=Decimal(14),
        opening_at=opening,
        available_at=opening,
        verified_official_close=True,
        official_close_source="FIXTURE_OFFICIAL",
        official_close_evidence_hash="a" * 64,
        opening_source="FIXTURE_OPENING",
        opening_evidence_hash="b" * 64,
        fixture_only=True,
    )
    output = adapter.reduce(
        adapter.initialize(binding), frame_for(binding, reference=reference), None
    )
    assert (output.request is None) == skipped
    saved = ScaledState.model_validate_json(output.state_json)
    assert abs(saved.opening_gap - Decimal(gap)) < Decimal("1e-24")
    if skipped:
        assert saved.reason == "SKIP_FLAT" and output.reasons == ("SKIP_FLAT",)


def test_sensex_daily_ratio_is_logged_but_never_applied_to_strikes():
    binding, adapter = setup(returns=20)
    decision = frame_for(binding)
    data = history_for(OptionIndex.SENSEX, decision.event.available_at.date(), "2")
    output = adapter.reduce(adapter.initialize(binding), frame_for(binding, history=data), None)
    plain_binding, plain_adapter = setup()
    plain = plain_adapter.reduce(
        plain_adapter.initialize(plain_binding), frame_for(plain_binding), None
    )
    selected = ScaledState.model_validate_json(output.state_json)
    assert selected.daily_ratio.value == Decimal("1.6")
    assert selected.scaled_selection.effective_vix == 14
    assert output.request.basket == plain.request.basket


@pytest.mark.parametrize("index", [OptionIndex.SENSEX, OptionIndex.BANKNIFTY])
@pytest.mark.parametrize(
    "model,config", [(OptionModel.MODEL6, "6A"), (OptionModel.MONTHLY_HEDGE, "6A-H-component")]
)
def test_scaled_puts_share_quote_execution_and_official_settlement_payoffs(index, model, config):
    from app.domain.live.events import InputKind, InputOrigin
    from app.domain.live.option_execution import OptionAccount, OptionAttempt, terminal_cash_flow
    from app.domain.live.option_settlement import settle_basket, settlement_times
    from app.domain.live.quotes import QuoteField, QuotePatch, QuoteView
    from tests.live.test_option_settlement import evidence

    binding, adapter = setup(
        index, model, config, returns=20 if index == OptionIndex.BANKNIFTY else None
    )
    decision = frame_for(binding)
    selected = adapter.reduce(adapter.initialize(binding), decision, None)
    request, at = selected.request, decision.event.available_at
    activation = replace(decision.event, kind=InputKind.INTENT_ACTIVATION, sequence=101)
    pending = OptionAttempt(request, activation, at, timedelta(seconds=30), at)
    books = {}
    for leg in request.basket.legs:
        rich = leg.side == ("BUY" if model == OptionModel.MONTHLY_HEDGE else "SELL")
        bid, ask = (Decimal(15), Decimal(16)) if rich else (Decimal(4), Decimal(5))
        books[leg.key] = QuoteView(leg.key).apply(
            QuotePatch(
                leg.key,
                at,
                InputOrigin.WS_UPDATE,
                {
                    QuoteField.BID_PRICE: bid,
                    QuoteField.ASK_PRICE: ask,
                    QuoteField.BID_UNITS: leg.lot_size,
                    QuoteField.ASK_UNITS: leg.lot_size,
                },
            ),
            102,
        )
    first = replace(
        decision.event,
        sequence=103,
        kind=InputKind.QUOTE_PATCH,
        origin=InputOrigin.WS_UPDATE,
        available_at=at + timedelta(milliseconds=100),
        received_at=at + timedelta(milliseconds=100),
    )
    step = pending.advance(first, books, first, session_ready=True)
    final = replace(
        first,
        sequence=104,
        kind=InputKind.TIMER,
        origin=InputOrigin.SYSTEM,
        available_at=at + timedelta(seconds=1.1),
        received_at=at + timedelta(seconds=1.1),
    )
    entry = step.attempt.advance(final, books, first, session_ready=True).fill
    assert entry is not None
    account = OptionAccount().apply(entry)
    close, _ = settlement_times(decision.calendar, binding.scope.expiry)
    price = request.basket.legs[0].strike - 800
    proof = evidence(
        str(price),
        index=index,
        expiry=binding.scope.expiry,
        source_url="https://www.bseindia.com/FIXTURE.csv"
        if index == OptionIndex.SENSEX
        else "https://nsearchives.nseindia.com/FIXTURE.csv",
        published_at=close + timedelta(minutes=20),
        verified_at=close + timedelta(minutes=30),
        available_at=close + timedelta(minutes=30),
    )
    result = settle_basket(
        request.basket,
        request.position_id,
        entry.cash_flow,
        proof,
        index=index,
        at=proof.available_at,
        closes_at=close,
        fixture_only=True,
    )
    closed = account.settle(result)
    assert result.cash_flow == terminal_cash_flow(request.basket, price)
    assert result.net_pnl == entry.cash_flow + result.cash_flow - 200
    assert closed.entry is None and len(closed.settlements) == 1 and not closed.trades
