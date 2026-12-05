"""Partner decisions D01 (mid stop + bid/ask shadow), D04 (Model 4) and D05 (Model 2), NIFTY."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from app.domain.live.algorithm import State
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.expiry_condors import (
    MODEL4_PARTNER_SCHEMA,
    Model4PartnerState,
    condor_input_deadline,
)
from app.domain.live.model2_expanded import (
    PARTNER_STATE_SCHEMA,
    ExpandedModel2PartnerState,
    expanded_model2_input_deadline,
)
from app.domain.live.option_marks import (
    StopShadow,
    basket_mark,
    observe_shadow,
    stop_reading,
)
from app.domain.live.option_strategy import (
    EntryAcceptance,
    OptionIndex,
    OptionModel,
    OptionPosition,
    PositionStatus,
)
from app.domain.live.partner_risk import (
    feed_gap_context,
    feed_gap_due,
    prior_risk_context,
)
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteView
from app.domain.model2.risk import RiskState
from app.infrastructure.live.expiry_condor_adapters import (
    model4_fixture_adapter,
    model4_partner_adapter,
)
from app.infrastructure.live.model2_expanded_adapter import (
    expanded_model2_fixture_adapter,
    expanded_model2_partner_adapter,
)
from app.infrastructure.live.option_execution_store import OptionExecutionStore
from app.infrastructure.live.option_runtime import EXPANDED_ADAPTERS
from tests.live import test_expiry_condors as m4
from tests.live import test_model2_expanded as m2
from tests.live.test_model6_paper import NOW as M2_NOW
from tests.live.test_model6_paper import bar
from tests.live.test_option_execution import event as m2_event
from tests.live.test_option_strategy import binding_for

CTX = "stockbot.option-execution-context.v1"


def ctx(**values):
    return State.freeze(CTX, {"starting_capital": "500000", "prior_risk_status": "NONE"} | values)


# ---------------------------------------------------------------- registration / identity


def partner_binding(adapter, model, *, fixture_only, configuration, shadow=False):
    binding = binding_for(model, shadow=shadow)
    return binding.model_copy(
        update={
            "scope": binding.scope.model_copy(update={"configuration": configuration}),
            "code_version": adapter.adapter_identity[1],
            "adapter_version": adapter.adapter_identity[2],
            "state_schema": adapter.state_schema,
            "policy_version": adapter.policy_version,
            "policy_hash": adapter.policy_hash,
            "artifact_hash": adapter.artifact_hash,
            "fixture_only": fixture_only,
        }
    )


def test_partner_policies_initialize_on_real_feed_and_are_the_registered_reducers():
    model4, model2 = model4_partner_adapter(), expanded_model2_partner_adapter()
    for adapter, model, config in (
        (model4, OptionModel.MODEL4, "primary_150"),
        (model2, OptionModel.MODEL2, "primary_200"),
    ):
        real = partner_binding(adapter, model, fixture_only=False, configuration=config)
        assert adapter.initialize(real).schema == adapter.state_schema
        assert EXPANDED_ADAPTERS[adapter.adapter_identity] is not None
        assert adapter.policy_version.endswith("-partner-2026-12-05")
    registered = [i for i in EXPANDED_ADAPTERS if i[0] in {OptionModel.MODEL4, OptionModel.MODEL2}]
    assert sorted(i[2] for i in registered) == ["partner-2026-12-05-v1"] * 2


def test_fixture_policies_stay_byte_identical_and_still_block_real_feed():
    old4 = model4_fixture_adapter(stop_basis="MID", maximum_loss=Decimal(12500))
    assert old4.policy_version == "model4-nifty-controlled-v1-draft1"
    assert old4.adapter_identity[2] == "fixture-mid-e12c9ab6-v1"
    assert old4.policy_hash == "d72d27a62f0834ec3e1dc9f38d5ddc427182990097e3bcf71329e080ad018beb"
    old2 = expanded_model2_fixture_adapter(
        inheritance_hypothesis="LEGACY_NIFTY_CONTROLS", risk_state=RiskState(Decimal(500000))
    )
    assert old2.policy_version == "model2-expanded-nifty-controlled-v1-draft1"
    assert old2.policy_hash == "4dfef7463125e676346321957c45699fa290fdd30a0e35dc787b97924c92ecbf"
    real4 = partner_binding(
        old4, OptionModel.MODEL4, fixture_only=False, configuration="primary_150"
    )
    with pytest.raises(ValueError, match="D01_D04"):
        old4.initialize(real4)
    real2 = partner_binding(
        old2, OptionModel.MODEL2, fixture_only=False, configuration="primary_200"
    )
    with pytest.raises(ValueError, match="D05"):
        old2.initialize(real2)


# ---------------------------------------------------------------- D01 trigger and shadow


def m4_setup(*, config="primary_150", fixture_only=True):
    adapter = model4_partner_adapter()
    shadow = config != "primary_150"
    return partner_binding(
        adapter, OptionModel.MODEL4, fixture_only=fixture_only, configuration=config, shadow=shadow
    ), adapter


def m4_entered(**kwargs):
    binding, adapter = m4_setup(**kwargs)
    entered = adapter.reduce(adapter.initialize(binding), m4.frame(execution=ctx()), None)
    position = OptionPosition(
        id=entered.request.position_id, basket=entered.request.basket, status=PositionStatus.OPEN
    )
    return adapter, entered, position


def mark_ctx(sequence, *, mid, executable, credit="20", ready=True, **extra):
    return ctx(
        mark_ready=ready,
        mark_sequence=sequence,
        entry_credit_points=credit,
        closing_mid_points=mid,
        closing_executable_points=executable,
        mark_evidence=[101, 102, 103, 104],
        open_position_id=None,
        **extra,
    )


def manage(adapter, state_json, sequence, seconds, position, **mark):
    return adapter.reduce(
        State(MODEL4_PARTNER_SCHEMA, state_json),
        m4.frame(sequence, seconds, execution=mark_ctx(sequence, **mark)),
        position,
    )


def test_model4_entry_uses_partner_limits():
    _, entered, _ = m4_entered()
    acceptance = entered.request.entry_acceptance
    assert acceptance.minimum_credit_points == 14 and acceptance.maximum_loss_inr == 12500
    assert all(leg.lot_size == 75 for leg in entered.request.basket.legs)  # one lot of 75


@pytest.mark.parametrize("mid,fires", [("39.99", False), ("40", True), ("41", True)])
def test_model4_stop_fires_on_mid_at_exactly_two_times_credit(mid, fires):
    adapter, entered, position = m4_entered()
    out = manage(adapter, entered.state_json, 110, 1, position, mid=mid, executable="45")
    assert (out.request is not None) == fires
    if fires:
        assert out.request.action.value == "EXIT" and "MODEL4_STOP_LATCHED" in out.reasons
        saved = Model4PartnerState.model_validate_json(out.state_json)
        assert saved.stop_requested and saved.stop_mark_points == Decimal(mid)


def test_executable_cost_alone_never_fires_but_is_shadowed_with_first_fire_time():
    adapter, entered, position = m4_entered()
    first = manage(adapter, entered.state_json, 110, 1, position, mid="39", executable="41")
    assert first.request is None and first.reasons == ("STOP_SHADOW_BIDASK",)
    shadow = Model4PartnerState.model_validate_json(first.state_json).stop_shadow
    assert shadow.tag == "STOP_SHADOW_BIDASK" and shadow.evaluated_updates == 1
    assert shadow.first_fire_sequence == 110 and shadow.first_fire_points == 41
    assert shadow.first_fire_at == m4.NOW + timedelta(seconds=1)
    # A later, lower and then higher executable cost does not move the first-fire record.
    low = manage(adapter, first.state_json, 111, 2, position, mid="30", executable="35")
    high = manage(adapter, low.state_json, 112, 3, position, mid="30", executable="60")
    saved = Model4PartnerState.model_validate_json(high.state_json).stop_shadow
    assert low.reasons == () and high.reasons == ()
    assert saved.evaluated_updates == 3 and saved.last_executable_points == 60
    assert saved.first_fire_sequence == 110 and saved.first_fire_at == shadow.first_fire_at


def test_model4_one_sided_or_stale_marks_skip_the_update_and_never_fire():
    adapter, entered, position = m4_entered()
    not_ready = manage(
        adapter, entered.state_json, 110, 1, position, mid="1000", executable="1000", ready=False
    )
    missing = adapter.reduce(
        State(MODEL4_PARTNER_SCHEMA, entered.state_json),
        m4.frame(
            111,
            2,
            execution=ctx(
                mark_ready=False,
                mark_sequence=None,
                entry_credit_points="20",
                closing_mid_points=None,
                closing_executable_points=None,
            ),
        ),
        position,
    )
    stale = adapter.reduce(  # mark computed for a different input sequence
        State(MODEL4_PARTNER_SCHEMA, entered.state_json),
        m4.frame(113, 4, execution=mark_ctx(112, mid="1000", executable="1000")),
        position,
    )
    for result in (not_ready, missing, stale):
        assert result.request is None
        assert Model4PartnerState.model_validate_json(result.state_json).stop_shadow == StopShadow()


def quote_books(request, *, wing_bid="2", wing_ask="3", short_bid="22", short_ask="23"):
    result = {}
    for leg in request.basket.legs:
        bid, ask = (short_bid, short_ask) if leg.side == "SELL" else (wing_bid, wing_ask)
        result[leg.key] = QuoteView(leg.key).apply(
            QuotePatch(
                leg.key,
                m4.NOW + timedelta(seconds=2),
                InputOrigin.WS_UPDATE,
                {
                    QuoteField.BID_PRICE: Decimal(bid),
                    QuoteField.ASK_PRICE: Decimal(ask),
                    QuoteField.BID_UNITS: 75,
                    QuoteField.ASK_UNITS: 75,
                },
            ),
            110,
        )
    return result


def test_basket_mark_requires_a_two_sided_quote_on_every_leg_and_closes_at_ask_bid():
    _, entered, _ = m4_entered()
    request = entered.request
    cut, feed = m4.event(112, 2), m4.event(111, 2, InputKind.QUOTE_PATCH)
    age = timedelta(seconds=30)
    full = basket_mark(request.basket, cut, quote_books(request), feed, max_age=age)
    # mid: 2 shorts at (22+23)/2 less 2 wings at (2+3)/2 ; executable: shorts at ask, wings at bid
    assert full.mid_points == 40 and full.executable_points == 42
    for kwargs in ({"wing_bid": "0"}, {"short_ask": "0"}, {"short_bid": "0"}, {"wing_ask": "0"}):
        one_sided = quote_books(request, **kwargs)
        assert basket_mark(request.basket, cut, one_sided, feed, max_age=age) is None
    books = quote_books(request)
    books.pop(request.basket.legs[1].key)
    assert basket_mark(request.basket, cut, books, feed, max_age=age) is None


def test_stop_reading_and_shadow_helpers():
    assert stop_reading({"mark_ready": False}, 1) is None
    assert stop_reading({"mark_ready": True, "mark_sequence": 2}, 1) is None
    context = {
        "mark_ready": True,
        "mark_sequence": 5,
        "entry_credit_points": "20",
        "closing_mid_points": "40",
        "closing_executable_points": "39",
    }
    reading = stop_reading(context, 5)
    assert reading.fires_on_mid and not reading.shadow_fires
    shadow, first = observe_shadow(StopShadow(), reading, sequence=5, at=m4.NOW)
    assert not first and shadow.evaluated_updates == 1 and shadow.first_fire_at is None


# ---------------------------------------------------------------- D04 risk limits and counters


def closed(position, net, seconds=10):
    return State.freeze(
        CTX,
        {
            "starting_capital": "500000",
            "last_closed_position_id": str(position.id),
            "last_closed_at": (m4.NOW + timedelta(seconds=seconds)).isoformat(),
            "last_realized_net": net,
            "signal_complete": True,
            "outcome": "PAPER_CLOSED",
        },
    )


def run_closed(adapter, entered, position, net, streak):
    gated = Model4PartnerState.model_validate_json(entered.state_json)
    seeded = gated.model_copy(update={"risk": replace(gated.risk, losing_streak=streak)})
    return adapter.reduce(seeded.state(), m4.frame(120, 10, execution=closed(position, net)), None)


@pytest.mark.parametrize(
    "net,streak,pause",
    [("-3550", 3, 2), ("0", 2, 0), ("100", 0, 0)],
)
def test_model4_third_straight_loss_pauses_and_zero_is_not_a_loss(net, streak, pause):
    adapter, entered, position = m4_entered()
    out = run_closed(adapter, entered, position, net, 2)
    risk = Model4PartnerState.model_validate_json(out.state_json).risk
    assert risk.losing_streak == streak and risk.pause_remaining == pause


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"day_net": Decimal(-7500)}, "DAILY_LOSS_LIMIT"),
        ({"month_net": Decimal(-20000)}, "MONTHLY_LOSS_LIMIT"),
        ({"losing_streak": 3, "pause_remaining": 2}, "LOSS_STREAK_PAUSE"),
    ],
)
def test_model4_carried_counters_block_the_next_entry(changes, reason):
    from app.domain.live.partner_risk import dump_risk

    risk = RiskState(Decimal(500000), day=m4.NOW.date(), month=(2026, 12), **changes)
    binding, adapter = m4_setup()
    out = adapter.reduce(
        adapter.initialize(binding),
        m4.frame(execution=ctx(prior_risk_status="READY", prior_risk=dump_risk(risk))),
        None,
    )
    assert out.request is None and out.reasons == (reason,)


def test_model4_waits_for_prior_cycle_result_and_for_the_carry_evidence():
    binding, adapter = m4_setup()
    pending = adapter.reduce(
        adapter.initialize(binding),
        m4.frame(execution=ctx(prior_risk_status="PENDING")),
        None,
    )
    assert pending.request is None and pending.reasons == ("WAITING_FOR_PRIOR_CYCLE_RESULT",)
    missing = adapter.reduce(
        adapter.initialize(binding),
        m4.frame(execution=State.freeze(CTX, {"starting_capital": "500000"})),
        None,
    )
    assert missing.request is None and missing.reasons == ("WAITING_FOR_PRIOR_RISK_STATE",)
    wrong = adapter.reduce(
        adapter.initialize(binding),
        m4.frame(execution=State.freeze(CTX, {"starting_capital": "100000"})),
        None,
    )
    assert wrong.reasons == ("WAITING_FOR_MATCHING_EXECUTION_ACCOUNT",)
    deadline = condor_input_deadline(State(MODEL4_PARTNER_SCHEMA, pending.state_json))
    assert deadline is None or deadline > m4.NOW


def test_counters_are_per_model_and_per_index_through_the_carry_chain():
    def row(trial_state, phase, risk, result=None):
        import json

        body = {"phase": phase, "risk": risk, "risk_result": result}
        return trial_state, {"state_json": json.dumps(body)}

    streak = {"starting_capital": "500000", "losing_streak": 2, "pause_remaining": 0}
    # Chain rows are selected per (owner, model, index) by the store, newest first.
    assert prior_risk_context([])["prior_risk_status"] == "NONE"
    ready = prior_risk_context([row("STOPPED", "CLOSED", streak, {"x": 1})])
    assert ready == {"prior_risk_status": "READY", "prior_risk": streak}
    assert prior_risk_context([row("RUNNING", "HOLDING", streak)])["prior_risk_status"] == "PENDING"
    assert prior_risk_context([row("RUNNING", "CLOSED", streak)])["prior_risk_status"] == "PENDING"
    # Never-gated sessions carry nothing; the next older gated one does.
    older = row("STOPPED", "SKIPPED", streak)
    assert prior_risk_context([row("STOPPED", "SKIPPED", None), older])["prior_risk"] == streak


def test_store_scopes_the_carry_query_by_owner_model_index_and_shadow():
    def statement(model, index):
        store = object.__new__(OptionExecutionStore)
        binding = binding_for(model, index=index)
        store.binding = binding
        store.session = MagicMock()
        store.session.execute.return_value.all.return_value = []
        store._load_carry()
        return [
            str(call.args[0].compile(compile_kwargs={"literal_binds": True}))
            for call in store.session.execute.call_args_list
        ]

    first = statement(OptionModel.MODEL4, OptionIndex.NIFTY)[0]
    assert "option_strategy_instances.model = 'MODEL4'" in first
    assert "option_strategy_instances.index_name = 'NIFTY'" in first
    assert "option_strategy_instances.owner = 'test-owner'" in first
    assert "option_strategy_instances.expiry <" in first
    sensex = statement(OptionModel.MODEL4, OptionIndex.SENSEX)[0]
    assert "index_name = 'SENSEX'" in sensex
    queries = statement(OptionModel.MODEL4, OptionIndex.NIFTY)
    assert len(queries) == 2 and "option_strategy_instances.model = 'MODEL2'" in queries[1]
    assert len(statement(OptionModel.MODEL2, OptionIndex.NIFTY)) == 1  # no overlap query for M2


def test_model4_logs_overlap_with_open_model2_but_still_enters():
    binding, adapter = m4_setup()
    open_id = "00000000-0000-0000-0000-000000000042"
    out = adapter.reduce(
        adapter.initialize(binding),
        m4.frame(execution=ctx(overlap_m2_session_ids=[open_id])),
        None,
    )
    assert out.request is not None and "OVERLAP_M2" in out.reasons
    saved = Model4PartnerState.model_validate_json(out.state_json)
    assert saved.overlap_m2 == (open_id,) and saved.phase == "REQUESTED"
    clean = adapter.reduce(adapter.initialize(binding), m4.frame(execution=ctx()), None)
    assert "OVERLAP_M2" not in clean.reasons and clean.request is not None


# ---------------------------------------------------------------- store acceptance


def acceptance_store(binding):
    store = object.__new__(OptionExecutionStore)
    store.binding = binding
    return store


def request_with(acceptance):
    _, entered, _ = m4_entered()
    return entered.request.model_copy(update={"entry_acceptance": acceptance})


def credit(minimum, cap):
    return EntryAcceptance(kind="CREDIT", minimum_credit_points=minimum, maximum_loss_inr=cap)


def test_store_accepts_partner_model4_nifty_14_points_and_12500_cap_only():
    adapter = model4_partner_adapter()
    real = partner_binding(
        adapter, OptionModel.MODEL4, fixture_only=False, configuration="primary_150"
    )
    store = acceptance_store(real)
    store._validate_entry_limits(request_with(credit(Decimal(14), Decimal(12500))))
    for bad in (credit(Decimal(12), Decimal(12500)), credit(Decimal(14), Decimal(20000))):
        with pytest.raises(LiveDomainError, match="partner decision D04"):
            store._validate_entry_limits(request_with(bad))
    with pytest.raises(LiveDomainError, match="explicit final-price"):
        store._validate_entry_limits(request_with(None))
    sensex = real.model_copy(
        update={"scope": real.scope.model_copy(update={"index": OptionIndex.SENSEX})}
    )
    with pytest.raises(LiveDomainError, match="SCALED_ENTRY"):
        acceptance_store(sensex)._validate_entry_limits(
            request_with(credit(Decimal(14), Decimal(12500)))
        )


def test_store_still_blocks_the_old_model4_policy_on_real_feed():
    old = model4_fixture_adapter(stop_basis="MID", maximum_loss=Decimal(12500))
    real = partner_binding(old, OptionModel.MODEL4, fixture_only=False, configuration="primary_150")
    with pytest.raises(LiveDomainError, match="D04_MODEL4_RISK_SCOPE_UNRESOLVED"):
        acceptance_store(real)._validate_entry_limits(
            request_with(credit(Decimal(14), Decimal(12500)))
        )


def test_store_accepts_expanded_model2_nifty_under_partner_policy():
    adapter = expanded_model2_partner_adapter()
    real = partner_binding(
        adapter, OptionModel.MODEL2, fixture_only=False, configuration="primary_200"
    )
    store = acceptance_store(real)
    store._validate_entry_limits(request_with(credit(Decimal(12), Decimal(12500))))
    with pytest.raises(LiveDomainError, match="frozen source rules"):
        store._validate_entry_limits(request_with(credit(Decimal(14), Decimal(12500))))


# ---------------------------------------------------------------- D05 expanded Model 2


def m2_partner_entered():
    adapter = expanded_model2_partner_adapter()
    binding = partner_binding(
        adapter, OptionModel.MODEL2, fixture_only=True, configuration="primary_200"
    )
    chosen = adapter.reduce(adapter.initialize(binding), m2.frame(execution=ctx()), None)
    position = OptionPosition(
        id=chosen.request.position_id, basket=chosen.request.basket, status=PositionStatus.OPEN
    )
    return adapter, chosen, position


def m2_feedback(position, sequence, mark=None, executable=None, **extra):
    return ctx(
        open_position_id=str(position.id),
        entry_credit_points="40",
        mark_ready=mark is not None,
        mark_sequence=sequence,
        closing_mid_points=mark,
        closing_executable_points=executable,
        mark_evidence=[50, 51, 52, 53],
        **extra,
    )


def m2_manage(adapter, state_json, sequence, seconds, position, **kwargs):
    observations = kwargs.pop("observations", None)
    extra = {} if observations is None else {"observations": observations}
    return adapter.reduce(
        State(PARTNER_STATE_SCHEMA, state_json),
        m2.frame(sequence, seconds, execution=m2_feedback(position, sequence, **kwargs), **extra),
        position,
    )


def test_expanded_model2_partner_entry_gate_and_limits():
    _, chosen, _ = m2_partner_entered()
    assert chosen.request.entry_acceptance.minimum_credit_points == 12
    assert chosen.request.entry_acceptance.maximum_loss_inr == 12500
    state = ExpandedModel2PartnerState.model_validate_json(chosen.state_json)
    assert state.risk.starting_capital == 500000 and state.risk_prepared
    adapter = expanded_model2_partner_adapter()
    binding = partner_binding(
        adapter, OptionModel.MODEL2, fixture_only=True, configuration="primary_200"
    )
    risk = RiskState(Decimal(500000), day=M2_NOW.date(), month=(2026, 11), day_net=Decimal(-7500))
    from app.domain.live.partner_risk import dump_risk

    blocked = adapter.reduce(
        adapter.initialize(binding),
        m2.frame(execution=ctx(prior_risk_status="READY", prior_risk=dump_risk(risk))),
        None,
    )
    assert blocked.request is None and blocked.reasons == ("DAILY_LOSS_LIMIT",)
    assert expanded_model2_input_deadline(State(PARTNER_STATE_SCHEMA, blocked.state_json)) is None


def test_expanded_model2_ignores_model4_history_by_starting_a_fresh_chain():
    # No Model 2 history (carry NONE) starts with zero counters, whatever Model 4 has lost.
    adapter = expanded_model2_partner_adapter()
    binding = partner_binding(
        adapter, OptionModel.MODEL2, fixture_only=True, configuration="primary_200"
    )
    out = adapter.reduce(adapter.initialize(binding), m2.frame(execution=ctx()), None)
    saved = ExpandedModel2PartnerState.model_validate_json(out.state_json)
    assert out.request is not None and saved.risk.losing_streak == 0 and saved.risk.day_net == 0


@pytest.mark.parametrize("mark,reason", [("80", "STOP"), ("79.99", None)])
def test_expanded_model2_stop_on_mid_with_shadow_on_executable(mark, reason):
    adapter, chosen, position = m2_partner_entered()
    out = m2_manage(adapter, chosen.state_json, 110, 10, position, mark=mark, executable="85")
    saved = ExpandedModel2PartnerState.model_validate_json(out.state_json)
    assert saved.exit_reason == reason and (out.request is not None) == (reason is not None)
    assert "STOP_SHADOW_BIDASK" in out.reasons
    assert (
        saved.stop_shadow.first_fire_points == 85 and saved.stop_shadow.first_fire_sequence == 110
    )


def test_expanded_model2_executable_only_breach_is_shadow_only_and_one_sided_is_skipped():
    adapter, chosen, position = m2_partner_entered()
    out = m2_manage(adapter, chosen.state_json, 110, 10, position, mark="79", executable="81")
    assert out.request is None and out.reasons == ("STOP_SHADOW_BIDASK",)
    skipped = m2_manage(adapter, out.state_json, 111, 11, position, mark=None)
    assert skipped.request is None
    saved = ExpandedModel2PartnerState.model_validate_json(skipped.state_json)
    assert saved.stop_shadow.evaluated_updates == 1 and saved.exit_reason is None


def gap_context(minutes, end_sequence=120):
    start = M2_NOW - timedelta(hours=1)  # inside the session: only market-hours loss counts
    return {
        "feed_gap_last": {
            "started_at": start.isoformat(),
            "resumed_at": (start + timedelta(minutes=minutes)).isoformat(),
            "end_sequence": end_sequence,
        }
    }


def test_feed_gap_longer_than_ten_minutes_forces_an_emergency_exit_once():
    adapter, chosen, position = m2_partner_entered()
    short = m2_manage(adapter, chosen.state_json, 130, 900, position, mark="60", **gap_context(10))
    assert short.request is None  # exactly two candles is not "more than"
    long = m2_manage(adapter, chosen.state_json, 131, 900, position, mark="60", **gap_context(11))
    saved = ExpandedModel2PartnerState.model_validate_json(long.state_json)
    assert long.request is not None and long.request.action.value == "EXIT"
    assert saved.exit_reason == "EMERGENCY" and saved.feed_gap_handled_sequence == 120
    again = m2_manage(adapter, long.state_json, 132, 901, position, mark="60", **gap_context(11))
    assert again.request is None


def test_feed_gap_context_and_due_rules():
    from app.domain.live.option_recovery import FeedGapInterval

    start = M2_NOW - timedelta(hours=1)
    gap = FeedGapInterval(start, 5, "CAPTURE_GAP", start + timedelta(minutes=11, seconds=30), 9)
    context = feed_gap_context([gap], blocked=False, healthy_since=start + timedelta(minutes=11))
    assert context["feed_gap_open_since"] is None
    assert feed_gap_due(context, None) == 9 and feed_gap_due(context, 9) is None
    open_gap = FeedGapInterval(start, 5, "CAPTURE_GAP")
    assert feed_gap_context([open_gap], blocked=True, healthy_since=None)["feed_gap_open_since"]
    assert (
        feed_gap_due(feed_gap_context([open_gap], blocked=True, healthy_since=None), None) is None
    )


def test_missing_vix_bar_is_logged_as_vix_gap_after_grace_and_does_not_exit():
    adapter, chosen, position = m2_partner_entered()
    early = m2_manage(
        adapter, chosen.state_json, 110, 300 + 60, position, mark="60", observations=()
    )
    assert "VIX_GAP" not in early.reasons
    late = m2_manage(
        adapter, chosen.state_json, 111, 300 + 200, position, mark="60", observations=()
    )
    assert "VIX_GAP" in late.reasons and late.request is None
    saved = ExpandedModel2PartnerState.model_validate_json(late.state_json)
    assert saved.vix_gap_window == saved.vix_gap_logged is not None
    again = m2_manage(
        adapter, late.state_json, 112, 300 + 210, position, mark="60", observations=()
    )
    assert "VIX_GAP" not in again.reasons


def test_vix_rise_of_fifteen_percent_over_thirty_minutes_still_triggers_emergency():
    adapter, chosen, position = m2_partner_entered()
    observations = (
        bar(5, "FIXTURE|VIX", "14", end=M2_NOW - timedelta(minutes=25)),
        bar(105, "FIXTURE|VIX", "16.10", end=M2_NOW + timedelta(minutes=5)),
    )
    out = m2_manage(
        adapter, chosen.state_json, 110, 300, position, mark="60", observations=observations
    )
    assert ExpandedModel2PartnerState.model_validate_json(out.state_json).exit_reason == "EMERGENCY"


def test_market_halt_still_forces_emergency_under_partner_policy():
    adapter, chosen, position = m2_partner_entered()
    halted = replace(
        m2.frame(111, 11, execution=m2_feedback(position, 111)),
        event=replace(
            m2_event(111, 11, InputKind.MARKET_STATUS),
            origin=InputOrigin.WS_UPDATE,
            payload={"segment_status": {"NSE_FO": "HALTED"}},
        ),
    )
    out = adapter.reduce(State(PARTNER_STATE_SCHEMA, chosen.state_json), halted, position)
    assert ExpandedModel2PartnerState.model_validate_json(out.state_json).exit_reason == "EMERGENCY"
    assert out.request is not None


def test_model4_same_day_gate_rolls_the_month_on_the_expiry_day():
    from app.domain.live.partner_risk import dump_risk

    november = RiskState(
        Decimal(500000),
        day=m4.NOW.date() - timedelta(days=1),
        month=(2026, 11),
        month_net=Decimal(-20000),
    )
    binding, adapter = m4_setup()
    out = adapter.reduce(
        adapter.initialize(binding),
        m4.frame(execution=ctx(prior_risk_status="READY", prior_risk=dump_risk(november))),
        None,
    )
    assert out.request is not None  # December 1 starts a fresh month
