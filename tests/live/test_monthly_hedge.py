from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint
from app.domain.live.algorithm import State
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.monthly_hedge import (
    ADAPTER_VERSION,
    CODE_VERSION,
    POLICY_HASH,
    POLICY_VERSION,
    STATE_SCHEMA,
    MonthlyHedgeState,
    monthly_hedge_input_deadline,
    select_monthly_hedge_nifty,
)
from app.domain.live.option_execution import (
    OptionAccount,
    OptionAttempt,
    maximum_loss,
    terminal_cash_flow,
)
from app.domain.live.option_strategy import (
    OptionCheckpoint,
    OptionFrame,
    OptionIndex,
    OptionModel,
    OptionPosition,
    PositionStatus,
    advance_checkpoint,
    initial_checkpoint,
)
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteView
from app.infrastructure.live.monthly_hedge_adapter import monthly_hedge_adapter
from tests.live.test_model6_paper import NOW, bar, frame, master_for
from tests.live.test_model6_paper import setup as setup_model6
from tests.live.test_option_execution import event
from tests.live.test_option_market_inputs import calendar_for
from tests.live.test_option_strategy import binding_for

MONTHLY = date(2026, 12, 29)


def setup(*, shadow=False):
    adapter = monthly_hedge_adapter()
    binding = binding_for(OptionModel.MONTHLY_HEDGE, shadow=shadow)
    binding = binding.model_copy(
        update={
            "scope": binding.scope.model_copy(
                update={"expiry": MONTHLY, "configuration": "6A-H-component"}
            ),
            "code_version": CODE_VERSION,
            "adapter_version": ADAPTER_VERSION,
            "state_schema": STATE_SCHEMA,
            "policy_version": POLICY_VERSION,
            "policy_hash": POLICY_HASH,
            "artifact_hash": adapter.artifact_hash,
        }
    )
    return binding, adapter


def hedge_frame(sequence=100, seconds=0, **kwargs):
    kwargs.setdefault("master", master_for(expiry=MONTHLY))
    return frame(sequence, seconds, **kwargs)


def test_first_eligible_trading_day_after_weekend_has_debit_legs_and_dynamic_lot():
    binding, adapter = setup()
    calendar = calendar_for()
    assert MONTHLY - timedelta(days=30) == date(2026, 11, 29)  # Sunday in this fixture.
    assert calendar.hedge_entry_day(MONTHLY) == NOW.date()
    output = adapter.reduce(adapter.initialize(binding), hedge_frame(), None)
    selected = MonthlyHedgeState.model_validate_json(output.state_json)
    assert selected.hedge_selection.calendar_days == 29
    assert selected.selection is None  # Monthly long-strike diagnostics keep their own names.
    request = output.request
    assert [leg.side for leg in request.basket.legs] == ["BUY", "SELL"]
    assert request.basket.legs[0].strike - request.basket.legs[1].strike == 500
    assert all(leg.lot_size == 75 for leg in request.basket.legs)
    assert request.entry_acceptance.kind == "DEBIT"
    assert request.entry_acceptance.maximum_debit_points is None
    assert request.entry_acceptance.maximum_loss_inr is None


def test_monthly_and_weekly_positions_are_independent_and_no_second_monthly_entry():
    hb, hedge = setup()
    wb, weekly = setup_model6()
    h = hedge.reduce(hedge.initialize(hb), hedge_frame(), None)
    w = weekly.reduce(weekly.initialize(wb), frame(), None)
    assert h.request.position_id != w.request.position_id and h.request.basket != w.request.basket
    foreign = OptionPosition(
        id=w.request.position_id, basket=w.request.basket, status=PositionStatus.OPEN
    )
    with pytest.raises(ValueError, match="another signal"):
        hedge.reduce(State(STATE_SCHEMA, h.state_json), hedge_frame(), foreign)
    pending = State.freeze(
        "stockbot.option-execution-context.v1", {"pending_request_id": str(h.request.id)}
    )
    repeated = hedge.reduce(
        State(STATE_SCHEMA, h.state_json), hedge_frame(110, 1, execution=pending), None
    )
    assert repeated.request is None
    # A fresh session on another date cannot invent an additional monthly entry.
    next_day = NOW + timedelta(days=1)
    late = hedge.reduce(
        hedge.initialize(hb),
        hedge_frame(120, 86400, master=master_for(next_day.date(), expiry=MONTHLY)),
        None,
    )
    assert late.request is None


def test_special_first_eligible_day_skips_without_moving_to_next_session():
    binding, adapter = setup()
    output = adapter.reduce(
        adapter.initialize(binding), hedge_frame(calendar=calendar_for(special=NOW.date())), None
    )
    assert output.reasons == ("SKIP_SESSION",) and output.request is None
    again = adapter.reduce(
        State(STATE_SCHEMA, output.state_json),
        hedge_frame(110, 86400, master=master_for(NOW.date() + timedelta(days=1), expiry=MONTHLY)),
        None,
    )
    assert again.request is None


def test_missing_calendar_coverage_cannot_guess_the_first_monthly_entry_day():
    binding, adapter = setup()
    calendar = calendar_for()
    changed = replace(
        calendar.calendar,
        coverage_start=NOW.date(),
        weekly_expiries=(date(2026, 12, 1), MONTHLY),
        sessions=tuple(row for row in calendar.calendar.sessions if row.session_date >= NOW.date()),
    )
    truncated = replace(calendar, calendar=changed)
    with pytest.raises(ValueError):
        adapter.reduce(adapter.initialize(binding), hedge_frame(calendar=truncated), None)


def test_weekly_expiry_cannot_be_used_as_a_monthly_contract():
    binding, adapter = setup()
    binding = binding.model_copy(
        update={"scope": binding.scope.model_copy(update={"expiry": date(2026, 12, 1)})}
    )
    with pytest.raises(ValueError, match="classified monthly"):
        adapter.reduce(adapter.initialize(binding), hedge_frame(), None)


def test_retry_after_no_fill_uses_new_inputs_and_preserves_one_monthly_signal():
    binding, adapter = setup()
    first = adapter.reduce(adapter.initialize(binding), hedge_frame(), None)
    feedback = State.freeze(
        "stockbot.option-execution-context.v1",
        {
            "retry_at": (NOW + timedelta(minutes=5)).isoformat(),
            "retry_position_id": str(first.request.position_id),
            "outcome": "ENTRY_RETRY_PENDING",
        },
    )
    output = adapter.reduce(
        State(STATE_SCHEMA, first.state_json),
        hedge_frame(
            210,
            300,
            execution=feedback,
            observations=(
                bar(200, "FIXTURE|SPOT", "26000", end=NOW + timedelta(minutes=5)),
                bar(201, "FIXTURE|VIX", "14", end=NOW + timedelta(minutes=5)),
            ),
        ),
        None,
    )
    assert output.request.attempt_number == 2
    assert (
        output.request.position_id == first.request.position_id
        and output.request.id != first.request.id
    )
    assert output.request.basket != first.request.basket
    assert MonthlyHedgeState.model_validate_json(output.state_json).spot_sequence == 200


def test_missing_input_deadline_survives_checkpoint_and_is_terminal():
    binding, adapter = setup()
    decision = hedge_frame(observations=())
    checkpoint, result = advance_checkpoint(
        binding,
        adapter,
        initial_checkpoint(binding, adapter),
        decision.event,
        observations=(),
        market=decision.market,
        contracts=decision.contracts,
        calendar=decision.calendar,
    )
    restored = OptionCheckpoint.model_validate(checkpoint.body())
    state = State(STATE_SCHEMA, restored.state_json)
    assert result.request is None and monthly_hedge_input_deadline(state) == NOW + timedelta(
        seconds=60
    )
    expired = adapter.reduce(state, OptionFrame(event(110, 60)), None)
    assert expired.reasons == ("SKIP_DATA",) and expired.request is None


def test_shared_engine_debit_accounting_restart_and_settlement_only_holding():
    binding, adapter = setup()
    result = adapter.reduce(adapter.initialize(binding), hedge_frame(), None)
    request = result.request
    activation = event(101, 0.01, InputKind.INTENT_ACTIVATION)
    pending = OptionAttempt(request, activation, NOW, timedelta(seconds=30), NOW)
    views = {}
    for leg in request.basket.legs:
        bid, ask = ("15", "16") if leg.side == "BUY" else ("4", "5")
        views[leg.key] = QuoteView(leg.key).apply(
            QuotePatch(
                leg.key,
                NOW,
                InputOrigin.WS_UPDATE,
                {
                    QuoteField.BID_PRICE: Decimal(bid),
                    QuoteField.ASK_PRICE: Decimal(ask),
                    QuoteField.BID_UNITS: 75,
                    QuoteField.ASK_UNITS: 75,
                },
            ),
            102,
        )
    feed = event(103, 0.1, InputKind.QUOTE_PATCH)
    initial = event(104, 0.1)
    step = pending.advance(initial, views, feed, session_ready=True)
    saved = OptionExecutionCheckpoint(OptionAccount(), step.attempt).snapshot()
    journal = {101: activation, 104: initial}
    restored = OptionExecutionCheckpoint.restore(saved, journal.__getitem__, cursor=104)
    step = restored.attempt.advance(event(105, 1.1), views, feed, session_ready=True)
    assert step.fill is not None and step.fill.cash_flow == -900
    assert maximum_loss(step.fill) == 1100  # Debit plus two-leg round-trip fee.
    account = restored.account.apply(step.fill)
    position = OptionPosition(
        id=request.position_id, basket=request.basket, status=PositionStatus.OPEN
    )
    held = adapter.reduce(State(STATE_SCHEMA, result.state_json), hedge_frame(106, 1.2), position)
    assert held.request is None and held.reasons == ("HOLD_TO_SETTLEMENT",)
    at_close = adapter.reduce(
        State(STATE_SCHEMA, held.state_json),
        hedge_frame(110, (MONTHLY - NOW.date()).days * 86400 + 600),
        position,
    )
    assert at_close.request is None and at_close.reasons == ("AWAITING_OFFICIAL_SETTLEMENT",)
    assert account.entry is not None and account.trades == ()
    # A refreshed master can drop an expired contract while settlement is pending.
    calendar = calendar_for()
    refreshed = replace(
        calendar,
        calendar=replace(calendar.calendar, weekly_expiries=(date(2026, 12, 1),)),
        monthly_expiries=(),
    )
    after_expiry = adapter.reduce(
        State(STATE_SCHEMA, at_close.state_json),
        hedge_frame(111, (MONTHLY - NOW.date()).days * 86400 + 601, calendar=refreshed),
        position,
    )
    assert (
        MonthlyHedgeState.model_validate_json(after_expiry.state_json).phase
        == "AWAITING_SETTLEMENT"
    )
    missing_calendar = adapter.reduce(
        State(STATE_SCHEMA, after_expiry.state_json),
        OptionFrame(event(112, (MONTHLY - NOW.date()).days * 86400 + 602)),
        position,
    )
    assert (
        MonthlyHedgeState.model_validate_json(missing_calendar.state_json).phase
        == "AWAITING_SETTLEMENT"
    )
    high, low = (leg.strike for leg in request.basket.legs)
    assert terminal_cash_flow(request.basket, high + 100) == 0
    assert terminal_cash_flow(request.basket, high - 100) == 7500
    assert terminal_cash_flow(request.basket, low - 100) == 37500


@pytest.mark.parametrize("fault", ["index", "configuration", "policy", "artifact"])
def test_incompatible_bindings_are_rejected(fault):
    binding, adapter = setup()
    if fault == "index":
        binding = binding.model_copy(
            update={"scope": binding.scope.model_copy(update={"index": OptionIndex.SENSEX})}
        )
    elif fault == "configuration":
        binding = binding.model_copy(
            update={"scope": binding.scope.model_copy(update={"configuration": "6A"})}
        )
    elif fault == "policy":
        binding = binding.model_copy(update={"policy_hash": "a" * 64})
    else:
        binding = binding.model_copy(update={"artifact_hash": "b" * 64})
    with pytest.raises(ValueError):
        adapter.initialize(binding)


def test_missing_wing_or_exact_nearest_tie_is_blocked_without_substitution():
    selected = select_monthly_hedge_nifty(
        master_for(expiry=MONTHLY), expiry=MONTHLY, spot=Decimal(25400), vix=Decimal(14)
    )
    missing = int(selected.basket.legs[1].strike)
    blocked = select_monthly_hedge_nifty(
        master_for(expiry=MONTHLY, missing=(missing,)),
        expiry=MONTHLY,
        spot=Decimal(25400),
        vix=Decimal(14),
    )
    assert blocked.basket is None and blocked.reason == "D03_MISSING_WING_SUBSTITUTION"
    tie = select_monthly_hedge_nifty(
        master_for(expiry=NOW.date()), expiry=NOW.date(), spot=Decimal(24625), vix=Decimal(14)
    )
    assert tie.basket is None and tie.reason == "AMBIGUOUS_LONG_STRIKE_TIE"


@pytest.mark.parametrize("days", [0, 1, 30])
def test_selector_respects_calendar_day_window_and_fixed_shape(days):
    day = MONTHLY - timedelta(days=days)
    selected = select_monthly_hedge_nifty(
        master_for(day, expiry=MONTHLY), expiry=MONTHLY, spot=Decimal(25400), vix=Decimal(14)
    )
    assert selected.calendar_days == days and selected.basket is not None
    assert selected.basket.legs[0].strike - selected.basket.legs[1].strike == 500


def test_selector_rejects_a_monthly_expiry_outside_the_thirty_day_window():
    day = MONTHLY - timedelta(days=31)
    with pytest.raises(ValueError, match="within 30"):
        select_monthly_hedge_nifty(
            master_for(day, expiry=MONTHLY), expiry=MONTHLY, spot=Decimal(25400), vix=Decimal(14)
        )
