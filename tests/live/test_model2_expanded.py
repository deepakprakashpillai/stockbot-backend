from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from app.domain.live.algorithm import State
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.model2_expanded import (
    STATE_SCHEMA,
    ExpandedModel2State,
    select_expanded_model2_nifty,
    vix_emergency,
)
from app.domain.live.option_contracts import DailyOptionMaster
from app.domain.live.option_strategy import OptionModel, OptionPosition, PositionStatus
from app.domain.model2.risk import RiskState
from app.domain.model2.selection import short_strikes
from app.infrastructure.live.model2_expanded_adapter import expanded_model2_fixture_adapter
from tests.live.test_expiry_condors import master as expiry_master
from tests.live.test_model6_paper import NOW, bar
from tests.live.test_model6_paper import frame as base_frame
from tests.live.test_option_execution import event
from tests.live.test_option_market_inputs import calendar_for
from tests.live.test_option_strategy import EXPIRY, binding_for


def master():
    previous = expiry_master()
    return DailyOptionMaster(
        previous.index,
        NOW.date(),
        tuple(row.model_copy(update={"snapshot_date": NOW.date()}) for row in previous.contracts),
    )


def setup(*, risk=None, configuration="primary_200", shadow=False):
    risk = risk or RiskState(Decimal(500000))
    adapter = expanded_model2_fixture_adapter(
        inheritance_hypothesis="LEGACY_NIFTY_CONTROLS", risk_state=risk
    )
    binding = binding_for(OptionModel.MODEL2, shadow=shadow)
    binding = binding.model_copy(
        update={
            "scope": binding.scope.model_copy(update={"configuration": configuration}),
            "code_version": adapter.adapter_identity[1],
            "adapter_version": adapter.adapter_identity[2],
            "state_schema": adapter.state_schema,
            "policy_version": adapter.policy_version,
            "policy_hash": adapter.policy_hash,
            "artifact_hash": adapter.artifact_hash,
        }
    )
    return binding, adapter


def frame(sequence=100, seconds=0, *, execution=None, **kwargs):
    kwargs.setdefault("master", master())
    if execution is None:
        execution = State.freeze(
            "stockbot.option-execution-context.v1", {"starting_capital": "500000"}
        )
    return base_frame(sequence, seconds, execution=execution, **kwargs)


def entry(risk=None):
    binding, adapter = setup(risk=risk)
    chosen = adapter.reduce(adapter.initialize(binding), frame(), None)
    position = OptionPosition(
        id=chosen.request.position_id, basket=chosen.request.basket, status=PositionStatus.OPEN
    )
    return binding, adapter, chosen, position


def feedback(position, sequence, mark=None, **kwargs):
    return State.freeze(
        "stockbot.option-execution-context.v1",
        {
            "starting_capital": "500000",
            "open_position_id": str(position.id),
            "entry_credit_points": "40",
            "mark_ready": mark is not None,
            "mark_sequence": sequence,
            "closing_mid_points": mark,
            "mark_evidence": [50, 51, 52, 53],
            **kwargs,
        },
    )


@pytest.mark.parametrize(
    "config,shadow,width", [("primary_200", False, 200), ("alternative_150", True, 150)]
)
def test_legacy_short_strikes_and_new_configurations_have_dynamic_lots_and_fixed_acceptance(
    config, shadow, width
):
    binding, adapter = setup(configuration=config, shadow=shadow)
    selected = adapter.reduce(adapter.initialize(binding), frame(), None)
    request = selected.request
    call, put = short_strikes(Decimal(25400), Decimal(14))
    assert [leg.strike for leg in request.basket.legs] == [call, call + width, put, put - width]
    assert all(leg.lot_size == 75 for leg in request.basket.legs)
    assert request.entry_acceptance.minimum_credit_points == 12
    assert request.entry_acceptance.maximum_loss_inr == 12500


@pytest.mark.parametrize("vix,skip", [("28", False), ("28.00001", True)])
def test_nifty_vix_ceiling_is_preserved(vix, skip):
    selected = select_expanded_model2_nifty(
        master(), expiry=EXPIRY, spot=Decimal(25400), vix=Decimal(vix), configuration="primary_200"
    )
    assert (selected.reason == "VIX_LIMIT") == skip
    assert (selected.basket is None) == skip


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"day_net": Decimal(-7500)}, "DAILY_LOSS_LIMIT"),
        ({"month_net": Decimal(-20000)}, "MONTHLY_LOSS_LIMIT"),
        ({"losing_streak": 3, "pause_remaining": 2}, "LOSS_STREAK_PAUSE"),
    ],
)
def test_explicit_legacy_counter_hypotheses_are_not_reset_or_consumed_twice(changes, reason):
    risk = RiskState(Decimal(500000), day=NOW.date(), month=(2026, 11), **changes)
    binding, adapter = setup(risk=risk)
    first = adapter.reduce(adapter.initialize(binding), frame(), None)
    saved = ExpandedModel2State.model_validate_json(first.state_json)
    assert first.request is None and first.reasons == (reason,)
    again = adapter.reduce(State(STATE_SCHEMA, first.state_json), frame(110, 300), None)
    assert ExpandedModel2State.model_validate_json(again.state_json).risk == saved.risk


def test_unproven_execution_capital_cannot_admit_an_entry_and_real_policy_is_blocked():
    binding, adapter = setup()
    empty = State.freeze("stockbot.option-execution-context.v1", {})
    result = adapter.reduce(adapter.initialize(binding), frame(execution=empty), None)
    assert result.request is None and result.reasons == ("WAITING_FOR_MATCHING_EXECUTION_ACCOUNT",)
    with pytest.raises(ValueError, match="D05"):
        adapter.initialize(binding.model_copy(update={"fixture_only": False}))


@pytest.mark.parametrize("mark,reason", [("20", "TARGET"), ("80", "STOP"), ("79.99", None)])
def test_midpoint_target_stop_and_final_risk_budget(mark, reason):
    binding, adapter, chosen, position = entry()
    managed = adapter.reduce(
        State(STATE_SCHEMA, chosen.state_json),
        frame(110, 10, execution=feedback(position, 110, mark)),
        position,
    )
    saved = ExpandedModel2State.model_validate_json(managed.state_json)
    assert saved.entry_budget.maximum_loss == 12400 and saved.entry_budget.assumed_margin == 18600
    assert saved.entry_budget.target_exceeded
    assert saved.exit_reason == reason
    assert (managed.request is not None) == (reason is not None)


def test_opening_stop_is_checked_before_target_then_target_can_fire_after_first_candle():
    _, adapter, chosen, position = entry()
    opening_seconds = 17 * 3600 + 55 * 60
    first = adapter.reduce(
        State(STATE_SCHEMA, chosen.state_json),
        frame(110, opening_seconds, execution=feedback(position, 110, "20")),
        position,
    )
    saved = ExpandedModel2State.model_validate_json(first.state_json)
    assert saved.opening_checked and first.request is None
    after = adapter.reduce(
        State(STATE_SCHEMA, first.state_json),
        frame(111, opening_seconds + 300, execution=feedback(position, 111, "20")),
        position,
    )
    assert (
        after.request is not None
        and ExpandedModel2State.model_validate_json(after.state_json).exit_reason == "TARGET"
    )
    gap = adapter.reduce(
        State(STATE_SCHEMA, chosen.state_json),
        frame(112, opening_seconds, execution=feedback(position, 112, "80")),
        position,
    )
    assert ExpandedModel2State.model_validate_json(gap.state_json).exit_reason == "STOP_GAP"


def test_time_exit_latches_without_a_fresh_book_and_stop_has_priority_if_both_apply():
    _, adapter, chosen, position = entry()
    expiry_1430 = 23 * 3600 + 10 * 60
    timed = adapter.reduce(
        State(STATE_SCHEMA, chosen.state_json),
        frame(110, expiry_1430, execution=feedback(position, 110)),
        position,
    )
    assert (
        timed.request is not None
        and ExpandedModel2State.model_validate_json(timed.state_json).exit_reason == "TIME"
    )
    stopped = adapter.reduce(
        State(STATE_SCHEMA, chosen.state_json),
        frame(111, expiry_1430, execution=feedback(position, 111, "80")),
        position,
    )
    assert ExpandedModel2State.model_validate_json(stopped.state_json).exit_reason == "STOP"


@pytest.mark.parametrize("current,spike", [("16.10", True), ("16.09", False)])
def test_vix_emergency_uses_thirty_minutes_not_five(current, spike):
    _, adapter, chosen, position = entry()
    observations = (
        bar(5, "FIXTURE|VIX", "14", end=NOW - timedelta(minutes=25)),
        bar(105, "FIXTURE|VIX", current, end=NOW + timedelta(minutes=5)),
    )
    cut = frame(110, 300, observations=observations, execution=feedback(position, 110, "20"))
    assert vix_emergency(cut)[0] == spike
    result = adapter.reduce(State(STATE_SCHEMA, chosen.state_json), cut, position)
    assert ExpandedModel2State.model_validate_json(result.state_json).exit_reason == (
        "EMERGENCY" if spike else "TARGET"
    )


def test_latched_exit_survives_reversal_and_can_promote_reason_without_duplicate_request():
    _, adapter, chosen, position = entry()
    target = adapter.reduce(
        State(STATE_SCHEMA, chosen.state_json),
        frame(110, 10, execution=feedback(position, 110, "20")),
        position,
    )
    halted = replace(
        frame(111, 11, execution=feedback(position, 111)),
        event=replace(
            event(111, 11, InputKind.MARKET_STATUS),
            origin=InputOrigin.WS_UPDATE,
            payload={"segment_status": {"NSE_FO": "HALTED"}},
        ),
    )
    promoted = adapter.reduce(State(STATE_SCHEMA, target.state_json), halted, position)
    state = ExpandedModel2State.model_validate_json(promoted.state_json)
    assert (
        promoted.request is None
        and state.exit_reason == "EMERGENCY"
        and state.original_exit_reason == "TARGET"
    )
    assert state.exit_triggered_at == NOW + timedelta(seconds=10)
    repeated = adapter.reduce(
        State(STATE_SCHEMA, promoted.state_json),
        frame(112, 12, execution=feedback(position, 112, "40")),
        position,
    )
    assert (
        repeated.request is None
        and ExpandedModel2State.model_validate_json(repeated.state_json).exit_reason == "EMERGENCY"
    )


def test_closed_trade_updates_counters_once_and_third_loss_starts_two_cycle_pause():
    _, adapter, chosen, position = entry(RiskState(Decimal(500000), losing_streak=2))
    held = adapter.reduce(
        State(STATE_SCHEMA, chosen.state_json),
        frame(110, 2, execution=feedback(position, 110, "40")),
        position,
    )
    closed_context = State.freeze(
        "stockbot.option-execution-context.v1",
        {
            "starting_capital": "500000",
            "last_closed_position_id": str(position.id),
            "last_closed_at": (NOW + timedelta(seconds=10)).isoformat(),
            "last_realized_net": "-3550",
            "signal_complete": True,
            "outcome": "PAPER_CLOSED",
        },
    )
    closed = adapter.reduce(
        State(STATE_SCHEMA, held.state_json), frame(111, 10, execution=closed_context), None
    )
    saved = ExpandedModel2State.model_validate_json(closed.state_json)
    assert (
        saved.risk.losing_streak == 3
        and saved.risk.pause_remaining == 2
        and saved.risk_result.risk_amount == -3550
    )
    again = adapter.reduce(
        State(STATE_SCHEMA, closed.state_json), frame(112, 11, execution=closed_context), None
    )
    assert ExpandedModel2State.model_validate_json(again.state_json).risk == saved.risk


def test_retry_recalculates_strikes_and_preserves_risk_admission_for_same_signal():
    binding, adapter = setup()
    first = adapter.reduce(adapter.initialize(binding), frame(), None)
    retry = State.freeze(
        "stockbot.option-execution-context.v1",
        {
            "starting_capital": "500000",
            "retry_at": (NOW + timedelta(minutes=5)).isoformat(),
            "retry_position_id": str(first.request.position_id),
        },
    )
    result = adapter.reduce(
        State(STATE_SCHEMA, first.state_json),
        frame(
            210,
            300,
            observations=(
                bar(200, "FIXTURE|SPOT", "25500", end=NOW + timedelta(minutes=5)),
                bar(201, "FIXTURE|VIX", "14", end=NOW + timedelta(minutes=5)),
            ),
            execution=retry,
        ),
        None,
    )
    assert (
        result.request.position_id == first.request.position_id
        and result.request.attempt_number == 2
    )
    assert result.request.basket != first.request.basket
    assert ExpandedModel2State.model_validate_json(result.state_json).risk_prepared


def test_special_expiry_veto_and_missing_data_do_not_become_new_emergency_exits():
    binding, adapter = setup()
    skipped = adapter.reduce(
        adapter.initialize(binding), frame(calendar=calendar_for(special=EXPIRY)), None
    )
    assert skipped.reasons == ("SKIP_SESSION",) and skipped.request is None
    _, adapter, chosen, position = entry()
    no_prices = replace(
        frame(110, 10, execution=feedback(position, 110), observations=()),
        event=event(110, 10, InputKind.GAP),
    )
    result = adapter.reduce(State(STATE_SCHEMA, chosen.state_json), no_prices, position)
    assert result.request is None
