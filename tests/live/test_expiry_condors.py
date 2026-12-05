from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from uuid import NAMESPACE_URL, uuid5

import pytest
from pydantic import ValidationError

from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint
from app.domain.live.algorithm import IntentAction, State
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.expiry_condors import (
    MODEL4_SCHEMA,
    MODEL5_SCHEMA,
    Model4State,
    Model5State,
    OpeningGapReference,
    condor_input_deadline,
    select_expiry_condor,
)
from app.domain.live.option_contracts import DailyOptionMaster
from app.domain.live.option_execution import OptionAccount, OptionAttempt
from app.domain.live.option_marks import basket_mark
from app.domain.live.option_strategy import (
    OptionFrame,
    OptionIndex,
    OptionModel,
    OptionPosition,
    PositionStatus,
)
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteView
from app.infrastructure.live.expiry_condor_adapters import model4_fixture_adapter, model5_adapter
from tests.live.test_model6_paper import master_for
from tests.live.test_option_execution import NOW as OLD_NOW
from tests.live.test_option_execution import event as old_event
from tests.live.test_option_market_inputs import calendar_for
from tests.live.test_option_strategy import EXPIRY, binding_for

NOW = datetime(2026, 12, 1, 3, 50, tzinfo=UTC)


def event(sequence, seconds, kind=InputKind.TIMER):
    old = old_event(sequence, seconds, kind)
    delta = NOW - OLD_NOW
    return replace(
        old,
        received_at=old.received_at + delta,
        available_at=old.available_at + delta,
        quality=("FIXTURE_ONLY",),
    )


def master(*, missing=()):
    puts = master_for(NOW.date(), missing=missing).contracts
    calls = tuple(
        row.model_copy(
            update={
                "option_type": "CE",
                "key": row.key.replace("PE", "CE"),
                "snapshot_id": uuid5(NAMESPACE_URL, row.key + "CE"),
            }
        )
        for row in puts
    )
    return DailyOptionMaster(OptionIndex.NIFTY, NOW.date(), (*puts, *calls))


def setup(model=OptionModel.MODEL5, configuration=None, *, basis="MID", shadow=None):
    adapter = (
        model5_adapter()
        if model == OptionModel.MODEL5
        else model4_fixture_adapter(stop_basis=basis, maximum_loss=Decimal(12500))
    )
    config = configuration or ("5A-v0.2" if model == OptionModel.MODEL5 else "primary_150")
    if shadow is None:
        shadow = config not in {"5A-v0.2", "primary_150"}
    binding = binding_for(model, shadow=shadow)
    binding = binding.model_copy(
        update={
            "scope": binding.scope.model_copy(update={"configuration": config}),
            "code_version": adapter.adapter_identity[1],
            "adapter_version": adapter.adapter_identity[2],
            "state_schema": adapter.state_schema,
            "policy_version": adapter.policy_version,
            "policy_hash": adapter.policy_hash,
            "artifact_hash": adapter.artifact_hash,
        }
    )
    return binding, adapter


def opening(gap="0.21"):
    with localcontext() as context:
        context.prec = 34
        vix = Decimal(252).sqrt()
    return OpeningGapReference(
        schema_version="stockbot.verified-opening-reference.v1",
        index=OptionIndex.NIFTY,
        session_date=EXPIRY,
        previous_session=EXPIRY - timedelta(days=1),
        previous_close=Decimal(25000) - Decimal(gap) * 250,
        opening_spot=Decimal(25000),
        opening_vix=vix,
        opening_at=NOW - timedelta(minutes=5),
        available_at=NOW - timedelta(minutes=5) + timedelta(seconds=1),
        verified_official_close=True,
        official_close_source="CONTROLLED official-close fixture",
        official_close_evidence_hash="a" * 64,
        opening_source="CONTROLLED 09:15 opening fixture",
        opening_evidence_hash="b" * 64,
        fixture_only=True,
    )


def frame(
    sequence=100,
    seconds=0,
    *,
    reference=None,
    execution=None,
    spot="25400",
    vix="14",
    end=None,
    contracts=None,
    calendar=None,
):
    end = NOW if end is None else end
    bars = tuple(
        replace(
            event(n, (end - NOW).total_seconds(), InputKind.BAR_FINAL),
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
        for n, key, value in ((10, "FIXTURE|SPOT", spot), (11, "FIXTURE|VIX", vix))
    )
    body = {
        "current": True,
        "blockers": [],
        "profile": {"spot_key": "FIXTURE|SPOT", "vix_key": "FIXTURE|VIX"},
    }
    if reference is not None:
        body["opening_reference"] = reference.model_dump(mode="json")
    return OptionFrame(
        event(sequence, seconds),
        bars,
        State.freeze("stockbot.option-market-context.v1", body),
        execution,
        master() if contracts is None else contracts,
        calendar_for() if calendar is None else calendar,
    )


@pytest.mark.parametrize(
    "model,config,strikes",
    [
        (OptionModel.MODEL4, "primary_150", [25500, 25650, 25300, 25150]),
        (OptionModel.MODEL4, "wing_200", [25500, 25700, 25300, 25100]),
        (OptionModel.MODEL5, "5A-v0.2", [25600, 26100, 25200, 24700]),
        (OptionModel.MODEL5, "5A-original", [25600, 26100, 25200, 24700]),
        (OptionModel.MODEL5, "5A-alt", [25700, 26200, 25200, 24700]),
    ],
)
def test_frozen_four_leg_shapes_and_dynamic_lots(model, config, strikes):
    selected = select_expiry_condor(
        master(),
        expiry=EXPIRY,
        spot=Decimal(25400),
        vix=Decimal(14),
        model=model,
        configuration=config,
    )
    assert [leg.strike for leg in selected.basket.legs] == strikes
    assert [leg.side for leg in selected.basket.legs] == ["SELL", "BUY", "SELL", "BUY"]
    assert all(leg.lot_size == 75 for leg in selected.basket.legs)


@pytest.mark.parametrize(
    "gap,skip",
    [("0.19", True), ("-0.19", True), ("0.20", False), ("0.21", False), ("-0.21", False)],
)
def test_model5_flat_open_threshold_uses_opening_values_and_verified_previous_close(gap, skip):
    binding, adapter = setup()
    output = adapter.reduce(adapter.initialize(binding), frame(reference=opening(gap)), None)
    saved = Model5State.model_validate_json(output.state_json)
    assert saved.opening_gap == Decimal(gap)
    assert (output.request is None) == skip
    if skip:
        assert output.reasons == ("SKIP_FLAT",)
    else:
        assert saved.spot == 25400 and saved.opening_reference.opening_spot == 25000
        assert output.request.entry_acceptance.minimum_credit_points == 10
        assert output.request.entry_acceptance.maximum_loss_inr is None


def test_unverified_provider_close_cannot_unlock_model5_primary_and_deadline_is_durable():
    binding, adapter = setup()
    candidate = frame()
    context = candidate.market.read() | {
        "previous_close": "24900",
        "previous_close_source": "UPSTOX_QUOTE_OHLC_CLOSE_BEFORE_SESSION_CLOSE",
    }
    candidate = replace(candidate, market=State.freeze(candidate.market.schema, context))
    output = adapter.reduce(adapter.initialize(binding), candidate, None)
    saved = State(MODEL5_SCHEMA, output.state_json)
    assert output.request is None and condor_input_deadline(saved) == NOW + timedelta(seconds=60)
    assert output.reasons == ("WAITING_FOR_VERIFIED_OPENING_REFERENCE",)
    expired = adapter.reduce(saved, OptionFrame(event(110, 60)), None)
    assert expired.reasons == ("SKIP_DATA",) and expired.request is None


@pytest.mark.parametrize("config", ["5A-original", "5A-alt"])
def test_model5_shadows_do_not_inherit_gap_skip_and_have_separate_positions(config):
    b, a = setup(configuration=config)
    shadow = a.reduce(a.initialize(b), frame(reference=opening("0.19")), None)
    pb, pa = setup()
    primary = pa.reduce(pa.initialize(pb), frame(reference=opening("0.19")), None)
    assert shadow.request is not None and primary.request is None
    assert shadow.request.entry_acceptance.maximum_loss_inr is None


@pytest.mark.parametrize("fault", ["future", "previous_day", "fixture", "unverified", "open_time"])
def test_model5_rejects_invalid_opening_evidence(fault):
    binding, adapter = setup()
    data = opening().model_dump(mode="json")
    if fault == "future":
        data["available_at"] = (NOW + timedelta(seconds=1)).isoformat()
    elif fault == "previous_day":
        data["previous_session"] = "2026-11-27"
    elif fault == "fixture":
        data["fixture_only"] = False
    elif fault == "unverified":
        data["verified_official_close"] = False
    else:
        data["opening_at"] = NOW.isoformat()
    context = frame().market.read() | {"opening_reference": data}
    with pytest.raises((ValueError, ValidationError)):
        adapter.reduce(
            adapter.initialize(binding),
            replace(frame(), market=State.freeze(frame().market.schema, context)),
            None,
        )


def test_expiry_session_special_skips_and_dropped_model5b_cannot_initialize():
    binding, adapter = setup()
    output = adapter.reduce(
        adapter.initialize(binding), frame(calendar=calendar_for(special=EXPIRY)), None
    )
    assert output.reasons == ("SKIP_SESSION",) and output.request is None
    dropped = binding.model_copy(
        update={"scope": binding.scope.model_copy(update={"configuration": "5B"})}
    )
    with pytest.raises(ValueError):
        adapter.initialize(dropped)


def test_bad_optional_opening_data_does_not_block_model5_comparison_shadow():
    binding, adapter = setup(configuration="5A-original")
    context = frame().market.read() | {"opening_reference": {"previous_close": "unverified"}}
    candidate = replace(frame(), market=State.freeze(frame().market.schema, context))
    output = adapter.reduce(adapter.initialize(binding), candidate, None)
    assert output.request is not None


@pytest.mark.parametrize("basis,stop", [("MID", False), ("EXECUTABLE", True)])
def test_model4_explicit_hypotheses_do_not_silently_resolve_stop_basis(basis, stop):
    binding, adapter = setup(OptionModel.MODEL4, basis=basis)
    entered = adapter.reduce(adapter.initialize(binding), frame(), None)
    position = OptionPosition(
        id=entered.request.position_id, basket=entered.request.basket, status=PositionStatus.OPEN
    )
    feedback = State.freeze(
        "stockbot.option-execution-context.v1",
        {
            "mark_ready": True,
            "mark_sequence": 110,
            "entry_credit_points": "20",
            "closing_mid_points": "39",
            "closing_executable_points": "41",
            "mark_evidence": [101, 102, 103, 104],
        },
    )
    managed = adapter.reduce(
        State(MODEL4_SCHEMA, entered.state_json), frame(110, 1, execution=feedback), position
    )
    assert (managed.request is not None) == stop
    if stop:
        assert (
            managed.request.action == IntentAction.EXIT and managed.request.entry_acceptance is None
        )
        original = Model4State.model_validate_json(managed.state_json).stop_triggered_at
        low = State.freeze(
            feedback.schema,
            feedback.read() | {"closing_executable_points": "1", "mark_sequence": 111},
        )
        repeated = adapter.reduce(
            State(MODEL4_SCHEMA, managed.state_json), frame(111, 2, execution=low), position
        )
        assert (
            repeated.request is None
            and Model4State.model_validate_json(repeated.state_json).stop_triggered_at == original
        )
    real = binding.model_copy(update={"fixture_only": False})
    with pytest.raises(ValueError, match="D01_D04"):
        adapter.initialize(real)


def test_model4_marks_latch_at_equal_threshold_before_full_lot_liquidity_then_exit_atomically():
    binding, adapter = setup(OptionModel.MODEL4)
    selected = adapter.reduce(adapter.initialize(binding), frame(), None)
    request = selected.request

    def books(seq, seconds, *, exit=False, units=75):
        result = {}
        for leg in request.basket.legs:
            bid, ask = (
                (("22", "23") if leg.side == "SELL" else ("2", "3"))
                if exit
                else (("15", "16") if leg.side == "SELL" else ("4", "5"))
            )
            result[leg.key] = QuoteView(leg.key).apply(
                QuotePatch(
                    leg.key,
                    NOW + timedelta(seconds=seconds),
                    InputOrigin.WS_UPDATE,
                    {
                        QuoteField.BID_PRICE: Decimal(bid),
                        QuoteField.ASK_PRICE: Decimal(ask),
                        QuoteField.BID_UNITS: units,
                        QuoteField.ASK_UNITS: units,
                    },
                ),
                seq,
            )
        return result

    activation = event(101, 0.01, InputKind.INTENT_ACTIVATION)
    attempt = OptionAttempt(request, activation, NOW, timedelta(seconds=30), NOW)
    entry_books = books(102, 0.1)
    first_cut, final_cut = event(104, 0.1), event(105, 1.1)
    feed = event(103, 0.1, InputKind.QUOTE_PATCH)
    first = attempt.advance(first_cut, entry_books, feed, session_ready=True)
    filled = first.attempt.advance(final_cut, entry_books, feed, session_ready=True)
    account = OptionAccount().apply(filled.fill)
    shallow, cut, feed = (
        books(110, 2, exit=True, units=1),
        event(112, 2),
        event(111, 2, InputKind.QUOTE_PATCH),
    )
    mark = basket_mark(request.basket, cut, shallow, feed, max_age=timedelta(seconds=30))
    assert mark.mid_points == 40 and mark.executable_points == 42
    assert (
        basket_mark(
            request.basket,
            replace(cut, kind=InputKind.GAP),
            shallow,
            feed,
            max_age=timedelta(seconds=30),
        )
        is None
    )
    assert (
        basket_mark(
            request.basket,
            event(112, 32.001),
            shallow,
            event(111, 32, InputKind.QUOTE_PATCH),
            max_age=timedelta(seconds=30),
        )
        is None
    )
    feedback = State.freeze(
        "stockbot.option-execution-context.v1",
        {
            "mark_ready": True,
            "mark_sequence": cut.sequence,
            "entry_credit_points": "20",
            "closing_mid_points": mark.mid_points,
            "closing_executable_points": mark.executable_points,
            "mark_evidence": mark.evidence,
        },
    )
    position = OptionPosition(
        id=request.position_id, basket=request.basket, status=PositionStatus.OPEN
    )
    stopped = adapter.reduce(
        State(MODEL4_SCHEMA, selected.state_json), frame(112, 2, execution=feedback), position
    )
    exit_activation = event(113, 2.01, InputKind.INTENT_ACTIVATION)
    closing = OptionAttempt(
        stopped.request, exit_activation, cut.available_at, timedelta(seconds=30), cut.available_at
    )
    waiting = closing.advance(event(114, 2.1), shallow, feed, session_ready=True)
    assert waiting.fill is None and waiting.attempt.initial is None
    deep = books(115, 3, exit=True)
    exit_feed, exit_first, exit_last = (
        event(116, 3, InputKind.QUOTE_PATCH),
        event(117, 3),
        event(118, 4),
    )
    waiting = waiting.attempt.advance(exit_first, deep, exit_feed, session_ready=True)
    saved = OptionExecutionCheckpoint(account, waiting.attempt).snapshot()
    journal = {
        101: activation,
        104: first_cut,
        105: final_cut,
        113: exit_activation,
        117: exit_first,
    }
    restored = OptionExecutionCheckpoint.restore(saved, journal.__getitem__, cursor=117)
    closed = restored.attempt.advance(exit_last, deep, exit_feed, session_ready=True)
    updated = restored.account.apply(closed.fill)
    assert (
        updated.entry is None
        and updated.trades[0].fees == 400
        and updated.trades[0].net_pnl == -2050
    )


def test_model4_counterfactual_and_model5_hold_without_targets_stops_or_time_exits():
    for model, config in (
        (OptionModel.MODEL4, "held_to_settlement_counterfactual"),
        (OptionModel.MODEL5, "5A-original"),
    ):
        binding, adapter = setup(model, config)
        output = adapter.reduce(adapter.initialize(binding), frame(), None)
        position = OptionPosition(
            id=output.request.position_id, basket=output.request.basket, status=PositionStatus.OPEN
        )
        extreme = State.freeze(
            "stockbot.option-execution-context.v1",
            {
                "mark_ready": True,
                "mark_sequence": 110,
                "entry_credit_points": "20",
                "closing_mid_points": "1000",
                "closing_executable_points": "1100",
                "mark_evidence": [],
            },
        )
        held = adapter.reduce(
            State(adapter.state_schema, output.state_json),
            frame(110, 60, execution=extreme),
            position,
        )
        assert held.request is None
        settled = adapter.reduce(
            State(adapter.state_schema, held.state_json), frame(120, 6 * 3600 + 10 * 60), position
        )
        assert settled.reasons == ("AWAITING_OFFICIAL_SETTLEMENT",) and settled.request is None


def test_model5_retry_recomputes_all_four_strikes_from_new_completed_candles():
    binding, adapter = setup(configuration="5A-original")
    initial = adapter.reduce(adapter.initialize(binding), frame(), None)
    feedback = State.freeze(
        "stockbot.option-execution-context.v1",
        {
            "retry_at": (NOW + timedelta(minutes=5)).isoformat(),
            "retry_position_id": str(initial.request.position_id),
            "outcome": "ENTRY_RETRY_PENDING",
        },
    )
    retried = adapter.reduce(
        State(MODEL5_SCHEMA, initial.state_json),
        frame(210, 300, end=NOW + timedelta(minutes=5), spot="25500", execution=feedback),
        None,
    )
    assert (
        retried.request.attempt_number == 2
        and retried.request.position_id == initial.request.position_id
    )
    assert retried.request.basket != initial.request.basket


def test_missing_protective_strike_is_blocked_without_narrower_substitution():
    selected = select_expiry_condor(
        master(missing=(25650,)),
        expiry=EXPIRY,
        spot=Decimal(25400),
        vix=Decimal(14),
        model=OptionModel.MODEL4,
        configuration="primary_150",
    )
    assert selected.basket is None and selected.reason == "D03_MISSING_WING_SUBSTITUTION"
