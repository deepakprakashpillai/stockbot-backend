from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

import pytest

from app.domain.live.algorithm import State
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.model6 import (
    ADAPTER_VERSION,
    CODE_VERSION,
    POLICY_HASH,
    POLICY_VERSION,
    STATE_SCHEMA,
    Model6State,
    model6_input_deadline,
    select_model6_nifty,
)
from app.domain.live.option_contracts import DailyOptionMaster, ListedOption
from app.domain.live.option_execution import OptionAccount, OptionAttempt, terminal_cash_flow
from app.domain.live.option_strategy import (
    OptionFrame,
    OptionIndex,
    OptionModel,
    OptionPosition,
    PositionStatus,
    advance_checkpoint,
    initial_checkpoint,
)
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteView
from app.infrastructure.live.model6_adapter import model6_adapter
from tests.live.test_option_execution import NOW, event
from tests.live.test_option_market_inputs import calendar_for
from tests.live.test_option_strategy import EXPIRY, binding_for


def master_for(day=NOW.date(), expiry=EXPIRY, *, lot=75, missing=()):
    return DailyOptionMaster(
        OptionIndex.NIFTY,
        day,
        tuple(
            ListedOption(
                snapshot_id=uuid5(NAMESPACE_URL, f"m6:{expiry}:{strike}"),
                key=f"FIXTURE|PE{strike}",
                index=OptionIndex.NIFTY,
                snapshot_date=day,
                expiry=expiry,
                strike=Decimal(strike),
                option_type="PE",
                lot_size=lot,
                tick_size=Decimal("0.05"),
                source_hash="a" * 64,
            )
            for strike in range(22000, 26501, 50)
            if strike not in missing
        ),
    )


def setup(configuration="6A", *, shadow=False):
    adapter = model6_adapter()
    binding = binding_for(OptionModel.MODEL6, shadow=shadow)
    binding = binding.model_copy(
        update={
            "scope": binding.scope.model_copy(update={"configuration": configuration}),
            "code_version": CODE_VERSION,
            "adapter_version": ADAPTER_VERSION,
            "state_schema": STATE_SCHEMA,
            "policy_version": POLICY_VERSION,
            "policy_hash": POLICY_HASH,
            "artifact_hash": adapter.artifact_hash,
        }
    )
    return binding, adapter


def bar(sequence, key, value, *, end=NOW):
    return replace(
        event(sequence, (end - NOW).total_seconds(), InputKind.BAR_FINAL),
        instrument_key=key,
        origin=InputOrigin.REST_HISTORY,
        source_at=end,
        payload={
            "start": (end - timedelta(minutes=5)).isoformat(),
            "end": end.isoformat(),
            "close": value,
            "fidelity": "PROVIDER_COMPLETE",
        },
    )


def frame(
    sequence=100, seconds=0, *, observations=None, calendar=None, master=None, execution=None
):
    market = State.freeze(
        "stockbot.option-market-context.v1",
        {
            "current": True,
            "blockers": [],
            "profile": {"spot_key": "FIXTURE|SPOT", "vix_key": "FIXTURE|VIX"},
        },
    )
    return OptionFrame(
        replace(event(sequence, seconds), quality=("FIXTURE_ONLY",)),
        (bar(10, "FIXTURE|SPOT", "25400"), bar(11, "FIXTURE|VIX", "14"))
        if observations is None
        else observations,
        market,
        execution,
        master_for() if master is None else master,
        calendar_for() if calendar is None else calendar,
    )


@pytest.mark.parametrize("days,expected_short", [(1, 25100), (4, 24850)])
def test_calendar_day_move_and_dynamic_lot_size(days, expected_short):
    day = EXPIRY - timedelta(days=days)
    selected = select_model6_nifty(
        master_for(day), expiry=EXPIRY, spot=Decimal(25400), vix=Decimal(14), configuration="6A"
    )
    assert selected.calendar_days == days and selected.reason is None
    assert [leg.strike for leg in selected.basket.legs] == [expected_short, expected_short - 500]
    assert all(leg.lot_size == 75 for leg in selected.basket.legs)
    assert selected.expected_move > Decimal(186) * days ** Decimal("0.5")


def test_holiday_calendar_drives_friday_entry_for_tuesday_expiry():
    binding, adapter = setup()
    end = NOW - timedelta(days=3)
    output = adapter.reduce(
        adapter.initialize(binding),
        frame(
            seconds=-3 * 86400,
            calendar=calendar_for(holiday=NOW.date()),
            master=master_for(end.date()),
            observations=(
                bar(10, "FIXTURE|SPOT", "25400", end=end),
                bar(11, "FIXTURE|VIX", "14", end=end),
            ),
        ),
        None,
    )
    assert output.request.scheduled_at == end
    assert Model6State.model_validate_json(output.state_json).selection.calendar_days == 4


@pytest.mark.parametrize("age,eligible", [(299, True), (300, False)])
def test_model6_logs_qualified_vix_fallback_and_rejects_expired_value(age, eligible):
    binding, adapter = setup()
    live = replace(
        event(11, -age, InputKind.QUOTE_PATCH),
        instrument_key="FIXTURE|VIX",
        payload={"fields": {"last_price": "14"}},
    )
    output = adapter.reduce(
        adapter.initialize(binding),
        frame(observations=(bar(10, "FIXTURE|SPOT", "25400"), live)),
        None,
    )
    assert (output.request is not None) == eligible
    saved = Model6State.model_validate_json(output.state_json)
    assert saved.vix_source == ("LIVE_FALLBACK" if eligible else None)


def test_special_expiry_does_not_inherit_model_two_entry_veto():
    binding, adapter = setup()
    output = adapter.reduce(
        adapter.initialize(binding), frame(calendar=calendar_for(special=EXPIRY)), None
    )
    assert output.request is not None


def test_primary_and_shadow_have_fixed_distances_and_independent_positions():
    b1, a1 = setup()
    b2, a2 = setup("6B", shadow=True)
    r1 = a1.reduce(a1.initialize(b1), frame(), None).request
    r2 = a2.reduce(a2.initialize(b2), frame(), None).request
    assert r1.basket.legs[0].strike == 25100 and r2.basket.legs[0].strike == 25050
    assert r1.position_id != r2.position_id and r1.id != r2.id
    assert r1.entry_acceptance.minimum_credit_points == Decimal("0.5")
    assert r1.entry_acceptance.maximum_loss_inr is None


@pytest.mark.parametrize("vix", ["1", "40"])
def test_observed_low_or_high_vix_patterns_do_not_become_new_filters(vix):
    selection = select_model6_nifty(
        master_for(), expiry=EXPIRY, spot=Decimal(25400), vix=Decimal(vix), configuration="6A"
    )
    assert selection.basket is not None


@pytest.mark.parametrize(
    "missing,reason",
    [
        ((24600,), "D03_MISSING_WING_SUBSTITUTION"),
        ((25100,), "AMBIGUOUS_SHORT_STRIKE_TIE"),
    ],
)
def test_ambiguous_missing_contract_cases_are_blocked(missing, reason):
    selected = select_model6_nifty(
        master_for(missing=missing),
        expiry=EXPIRY,
        spot=Decimal(25400),
        vix=Decimal(14),
        configuration="6A",
    )
    assert selected.basket is None and selected.reason == reason


def test_unique_short_substitution_is_logged_without_reducing_the_wing():
    selected = select_model6_nifty(
        master_for(missing=(25050, 25100)),
        expiry=EXPIRY,
        spot=Decimal(25400),
        vix=Decimal(14),
        configuration="6A",
    )
    assert selected.substituted_short and selected.basket.legs[0].strike == 25150
    assert selected.basket.legs[1].strike == 24650


def test_short_rounding_tie_is_not_silently_resolved():
    expiry = NOW.date() + timedelta(days=365)
    selected = select_model6_nifty(
        master_for(expiry=expiry),
        expiry=expiry,
        spot=Decimal(25000),
        vix=Decimal(1),
        configuration="6A",
    )
    assert selected.raw_short == 24625 and selected.reason == "AMBIGUOUS_SHORT_STRIKE_TIE"


def test_retry_uses_next_candles_new_strikes_and_same_signal_after_restore():
    binding, adapter = setup()
    output = adapter.reduce(adapter.initialize(binding), frame(), None)
    first = output.request
    state = State(STATE_SCHEMA, output.state_json)
    feedback = State.freeze(
        "stockbot.option-execution-context.v1",
        {
            "retry_at": (NOW + timedelta(minutes=5)).isoformat(),
            "retry_position_id": str(first.position_id),
            "outcome": "ENTRY_RETRY_PENDING",
        },
    )
    retry = adapter.reduce(
        state,
        frame(
            210,
            300,
            execution=feedback,
            observations=(
                bar(10, "FIXTURE|SPOT", "25400"),
                bar(11, "FIXTURE|VIX", "14"),
                bar(200, "FIXTURE|SPOT", "26000", end=NOW + timedelta(minutes=5)),
                bar(201, "FIXTURE|VIX", "14", end=NOW + timedelta(minutes=5)),
            ),
        ),
        None,
    )
    assert retry.request.position_id == first.position_id and retry.request.id != first.id
    assert retry.request.attempt_number == 2 and retry.request.scheduled_at == NOW + timedelta(
        minutes=5
    )
    assert retry.request.basket != first.basket
    assert Model6State.model_validate_json(retry.state_json).spot_sequence == 200
    assert Model6State.model_validate_json(retry.state_json).vix_sequence == 201


def test_missing_data_has_durable_deadline_and_no_late_entry_or_made_up_values():
    binding, adapter = setup()
    output = adapter.reduce(adapter.initialize(binding), frame(observations=()), None)
    state = State(STATE_SCHEMA, output.state_json)
    assert output.request is None and model6_input_deadline(state) == NOW + timedelta(seconds=60)
    no_context = OptionFrame(replace(event(110, 60), quality=("FIXTURE_ONLY",)))
    skipped = adapter.reduce(state, no_context, None)
    assert skipped.reasons == ("SKIP_DATA",) and skipped.request is None
    again = adapter.reduce(State(STATE_SCHEMA, skipped.state_json), frame(111, 300), None)
    assert (
        again.request is None
        and Model6State.model_validate_json(again.state_json).phase == "SKIPPED"
    )


def test_special_entry_is_skipped_without_retry():
    binding, adapter = setup()
    output = adapter.reduce(
        adapter.initialize(binding), frame(calendar=calendar_for(special=NOW.date())), None
    )
    assert output.request is None and output.reasons == ("SKIP_SESSION",)


def test_pending_request_is_not_emitted_twice_and_credit_rejection_is_terminal():
    binding, adapter = setup()
    first = adapter.reduce(adapter.initialize(binding), frame(), None)
    state = State(STATE_SCHEMA, first.state_json)
    assert adapter.reduce(state, frame(101, 0.1), None).request is None
    feedback = State.freeze(
        "stockbot.option-execution-context.v1",
        {
            "signal_complete": True,
            "outcome": "SKIP_CREDIT",
        },
    )
    skipped = adapter.reduce(state, frame(102, 1, execution=feedback), None)
    assert skipped.reasons == ("SKIP_CREDIT",) and skipped.request is None
    assert (
        adapter.reduce(State(STATE_SCHEMA, skipped.state_json), frame(300, 300), None).request
        is None
    )


def test_shared_checkpoint_engine_entry_and_hold_to_official_settlement():
    binding, adapter = setup()
    decision = frame()
    checkpoint, selected = advance_checkpoint(
        binding,
        adapter,
        initial_checkpoint(binding, adapter),
        decision.event,
        observations=decision.observations,
        market=decision.market,
        contracts=decision.contracts,
        calendar=decision.calendar,
    )
    request = selected.request
    checkpoint = type(checkpoint).model_validate(checkpoint.body())
    assert checkpoint.pending_request == request and checkpoint.position is None
    activation = replace(event(101, 0.01, InputKind.INTENT_ACTIVATION), quality=("FIXTURE_ONLY",))
    pending = OptionAttempt(request, activation, NOW, timedelta(seconds=30), NOW)
    views = {}
    for leg in request.basket.legs:
        bid, ask = ("15", "16") if leg.side == "SELL" else ("4", "5")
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
    first = pending.advance(
        event(104, 0.1), views, event(103, 0.1, InputKind.QUOTE_PATCH), session_ready=True
    )
    restored = OptionAttempt(
        **{name: getattr(first.attempt, name) for name in first.attempt.__dataclass_fields__}
    )
    second = restored.advance(
        event(105, 1.1), views, event(103, 0.1, InputKind.QUOTE_PATCH), session_ready=True
    )
    assert second.fill is not None and second.fill.cash_flow == Decimal(750)
    account = OptionAccount().apply(second.fill)
    position = OptionPosition(
        id=request.position_id, basket=request.basket, status=PositionStatus.OPEN
    )
    holding = adapter.reduce(State(STATE_SCHEMA, selected.state_json), frame(106, 1.2), position)
    assert holding.request is None and holding.reasons == ("HOLD_TO_SETTLEMENT",)
    expiry = adapter.reduce(
        State(STATE_SCHEMA, holding.state_json), frame(107, 86400 + 600), position
    )
    assert expiry.request is None and expiry.reasons == ("AWAITING_OFFICIAL_SETTLEMENT",)
    assert account.entry is not None and account.trades == ()  # No fabricated settlement.
    short, long = (leg.strike for leg in request.basket.legs)
    assert terminal_cash_flow(request.basket, short + 100) == 0
    assert terminal_cash_flow(request.basket, short - 100) == -7500
    assert terminal_cash_flow(request.basket, long - 100) == -37500


@pytest.mark.parametrize("change", ["shadow", "index", "policy", "artifact"])
def test_unapproved_binding_variants_do_not_initialize(change):
    binding, adapter = setup()
    if change == "shadow":
        binding = binding.model_copy(
            update={"scope": binding.scope.model_copy(update={"configuration": "6B"})}
        )
    elif change == "index":
        binding = binding.model_copy(
            update={"scope": binding.scope.model_copy(update={"index": OptionIndex.BANKNIFTY})}
        )
    elif change == "policy":
        binding = binding.model_copy(update={"policy_hash": "f" * 64})
    else:
        binding = binding.model_copy(update={"artifact_hash": "f" * 64})
    with pytest.raises(ValueError, match="binding"):
        adapter.initialize(binding)
