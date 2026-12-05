"""Partner decisions D03-D06 (2026-12-05): NIFTY condor strikes, scaled Models 2/4, store limits."""

import json
from dataclasses import replace
from datetime import date, datetime, time
from decimal import Decimal

import pytest

from app.domain.live.algorithm import State
from app.domain.live.errors import LiveDomainError
from app.domain.live.expiry_condors import CondorSelection, select_expiry_condor
from app.domain.live.model2_expanded import select_expanded_model2_nifty
from app.domain.live.model6 import Model6PartnerAdapter
from app.domain.live.monthly_hedge import MonthlyHedgePartnerAdapter
from app.domain.live.option_execution import assess_entry
from app.domain.live.option_strategy import (
    EntryAcceptance,
    OptionIndex,
    OptionModel,
    OptionPosition,
    PositionStatus,
)
from app.domain.live.scaled_options import select_scaled_options
from app.domain.live.scaled_strategy import (
    SCALED_MODEL2_PARTNER_POLICY_VERSION,
    SCALED_MODEL2_SCHEMA,
    SCALED_MODEL4_PARTNER_POLICY_VERSION,
    SCALED_MODEL4_SCHEMA,
    SCALED_PARTNER_POLICY_VERSION,
    STATE_SCHEMA,
    ScaledModel2State,
    ScaledModel4State,
    ScaledState,
    scaled_diagnostics,
    scaled_input_deadline,
)
from app.domain.live.strike_rules import STRIKE_RULES_PARTNER_2026_12_05 as PARTNER
from app.domain.model2.market import EXCHANGE_ZONE
from app.domain.model2.selection import short_strikes
from app.infrastructure.live.option_execution_store import OptionExecutionStore
from app.infrastructure.live.option_runtime import EXPANDED_ADAPTERS
from app.infrastructure.live.scaled_strategy_adapter import (
    scaled_fixture_adapter,
    scaled_partner_adapter,
)
from tests.live import test_expiry_condors as m4
from tests.live import test_model2_expanded as m2
from tests.live.test_model6_paper import NOW
from tests.live.test_option_strategy import EXPIRY, binding_for
from tests.live.test_partner_decisions_d01_d04_d05 import ctx, mark_ctx
from tests.live.test_scaled_options import frame_for, history_for, master
from tests.live.test_scaled_options import setup as legacy_setup

BANK_EXPIRY = date(2026, 12, 29)

# ---------------------------------------------------------------- NIFTY condors (D03)


def nifty_m4(missing=(), rules=PARTNER):
    return select_expiry_condor(
        m4.master(missing=missing),
        expiry=m4.NOW.date(),
        spot=Decimal(25400),
        vix=Decimal(14),
        model=OptionModel.MODEL4,
        configuration="primary_150",
        rules=rules,
    )


def test_nifty_condor_unlisted_short_uses_nearest_listed_further_from_spot_with_evidence():
    legacy = nifty_m4((25500,), rules=None)
    assert legacy.basket is None and legacy.reason == "MISSING_OR_AMBIGUOUS_SHORT_CONTRACT"
    chosen = nifty_m4((25500,))
    assert chosen.reason is None and chosen.substituted_shorts
    call, call_wing = chosen.basket.legs[:2]
    assert (call.strike, call_wing.strike) == (25550, 25700)
    assert [(e.kind, e.leg, e.target, e.used) for e in chosen.strike_subs] == [
        ("STRIKE_SUB", "SHORT_CALL", Decimal(25500), Decimal(25550))
    ]


def test_nifty_condor_unlisted_wing_only_widens_and_guard_skips_beyond_two_steps():
    legacy = nifty_m4((25650,), rules=None)
    assert legacy.reason == "D03_MISSING_WING_SUBSTITUTION"
    widened = nifty_m4((25650,))
    assert widened.basket.legs[1].strike == 25700
    assert widened.strike_subs[0].leg == "WING_CALL" and widened.strike_subs[0].target == 25650
    guard = nifty_m4((25650, 25700, 25750))
    assert guard.basket is None and guard.reason == "SKIP_STRIKE"
    assert [e.leg for e in guard.strike_subs] == [
        "WING_CALL"
    ]  # evidence of the rejected substitution


def test_condor_selection_without_evidence_serializes_and_validates_as_before():
    selected = nifty_m4(rules=None)
    body = selected.model_dump(mode="json")
    assert "strike_subs" not in body
    assert CondorSelection.model_validate(body) == selected
    assert "strike_subs" in nifty_m4((25500,)).model_dump(mode="json")
    with pytest.raises(ValueError, match="Unknown strike rule"):
        nifty_m4(rules="OTHER")


def test_expanded_model2_nifty_substitutes_unlisted_strikes_under_partner_rules_only():
    base = m2.master()
    call = Decimal(short_strikes(Decimal(25400), Decimal(14))[0])
    master_missing = type(base)(
        base.index,
        base.session_date,
        tuple(row for row in base.contracts if row.strike != call),
    )
    args = dict(expiry=EXPIRY, spot=Decimal(25400), vix=Decimal(14), configuration="primary_200")
    legacy = select_expanded_model2_nifty(master_missing, **args)
    partner = select_expanded_model2_nifty(master_missing, rules=PARTNER, **args)
    assert legacy.reason == "MISSING_OR_AMBIGUOUS_SHORT_CONTRACT"
    assert partner.reason is None and partner.substituted_shorts
    assert partner.strike_subs[0].target == call and partner.strike_subs[0].used == call + 50
    wide = select_expanded_model2_nifty(base, rules=PARTNER, **args)
    assert wide.strike_subs == () and wide == select_expanded_model2_nifty(base, **args)


def test_nifty_partner_adapters_use_partner_rules_and_old_ones_do_not():
    from app.domain.model2.risk import RiskState
    from app.infrastructure.live.expiry_condor_adapters import (
        model4_fixture_adapter,
        model4_partner_adapter,
        model5_adapter,
    )
    from app.infrastructure.live.model2_expanded_adapter import (
        expanded_model2_fixture_adapter,
        expanded_model2_partner_adapter,
    )

    assert model4_partner_adapter().strike_rules == PARTNER
    assert expanded_model2_partner_adapter().strike_rules == PARTNER
    assert (
        model4_partner_adapter().current_policy and expanded_model2_partner_adapter().current_policy
    )
    old = (
        model4_fixture_adapter(stop_basis="MID", maximum_loss=Decimal(12500)),
        expanded_model2_fixture_adapter(
            inheritance_hypothesis="LEGACY_NIFTY_CONTROLS", risk_state=RiskState(Decimal(500000))
        ),
        model5_adapter(),
    )
    assert all(a.strike_rules is None and not getattr(a, "current_policy", False) for a in old)


def test_partner_nifty_model4_entry_with_unlisted_short_logs_strike_sub_and_checks_that_basket():
    binding, adapter = m4_partner_binding()
    out = adapter.reduce(
        adapter.initialize(binding),
        m4.frame(execution=ctx(), contracts=m4.master(missing=(25500,))),
        None,
    )
    assert out.request is not None
    assert [leg.strike for leg in out.request.basket.legs] == [25550, 25700, 25300, 25150]
    state = json.loads(out.state_json)
    assert state["condor_selection"]["strike_subs"][0]["used"] == "25550"
    # Acceptance numbers are computed from the basket actually requested (wider wing than 150? no: 150).
    assert out.request.entry_acceptance.maximum_loss_inr == 12500


def m4_partner_binding():
    from app.infrastructure.live.expiry_condor_adapters import model4_partner_adapter
    from tests.live.test_partner_decisions_d01_d04_d05 import partner_binding

    adapter = model4_partner_adapter()
    return (
        partner_binding(
            adapter, OptionModel.MODEL4, fixture_only=True, configuration="primary_150"
        ),
        adapter,
    )


# ---------------------------------------------------------------- Model 6 / hedge on NIFTY


def test_nifty_model6_and_hedge_partner_adapters_are_registered_beside_the_old_ones():
    by_model = {}
    for identity, adapter in EXPANDED_ADAPTERS.items():
        by_model.setdefault(identity[0], []).append(adapter)
    for model, cls in (
        (OptionModel.MODEL6, Model6PartnerAdapter),
        (OptionModel.MONTHLY_HEDGE, MonthlyHedgePartnerAdapter),
    ):
        adapters = by_model[model]
        assert len(adapters) == 2
        current = [a for a in adapters if getattr(a, "current_policy", False)]
        old = [a for a in adapters if not getattr(a, "current_policy", False)]
        assert len(current) == 1 and isinstance(current[0], cls) and len(old) == 1
        assert current[0].strike_rules == PARTNER and old[0].strike_rules is None
        assert current[0].policy_version.endswith("-partner-2026-12-05")
        assert current[0].policy_hash != old[0].policy_hash
        assert current[0].adapter_identity != old[0].adapter_identity
        assert current[0].artifact_hash == old[0].artifact_hash
    old6 = next(a for a in by_model[OptionModel.MODEL6] if a.strike_rules is None)
    assert old6.policy_version == "model6-nifty-paper-v1-draft1"
    # Single-adapter models keep their identity and no current_policy marker.
    for model in (OptionModel.MODEL4, OptionModel.MODEL2):
        assert len(by_model[model]) == 1
    # Model 5 keeps its original adapter for replay beside the D03 partner adapter.
    assert len(by_model[OptionModel.MODEL5]) == 2


def test_partner_model6_selects_with_substitution_through_the_reducer():
    from app.infrastructure.live.model6_adapter import model6_partner_adapter
    from tests.live.test_model6_paper import frame as m6_frame
    from tests.live.test_model6_paper import master_for
    from tests.live.test_partner_decisions_d01_d04_d05 import partner_binding

    adapter = model6_partner_adapter()
    binding = partner_binding(adapter, OptionModel.MODEL6, fixture_only=True, configuration="6A")
    plain = adapter.reduce(adapter.initialize(binding), m6_frame(), None)
    short = plain.request.basket.legs[0].strike
    gap = adapter.reduce(
        adapter.initialize(binding),
        m6_frame(master=master_for(missing=(int(short),))),
        None,
    )
    assert gap.request is not None and "MODEL6_ENTRY_SELECTED_SUBSTITUTED" in gap.reasons
    assert gap.request.basket.legs[0].strike != short


# ---------------------------------------------------------------- scaled helpers


def scaled_setup(model, index, config=None, *, fixture_only=True, shadow=False):
    adapter = scaled_partner_adapter(model=model, index=index)
    config = config or adapter.configurations[0]
    expiry = (
        BANK_EXPIRY
        if index == OptionIndex.BANKNIFTY or model == OptionModel.MONTHLY_HEDGE
        else EXPIRY
    )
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
            "fixture_only": fixture_only,
        }
    )
    return binding, adapter


def entry_at(binding):
    scope = binding.scope
    if scope.model == OptionModel.MODEL4:
        return datetime.combine(scope.expiry, time(9, 20), EXCHANGE_ZONE)
    return None


def run_entry(model, index, config=None, *, execution=None, history=None, **frame_args):
    binding, adapter = scaled_setup(model, index, config)
    frame = frame_for(
        binding,
        at=entry_at(binding),
        execution=ctx() if execution is None else execution,
        history=history,
    )
    if frame_args.get("vix") is not None:
        vix_bar = replace(
            frame.observations[1],
            payload=dict(frame.observations[1].payload) | {"close": frame_args["vix"]},
        )
        frame = replace(frame, observations=(frame.observations[0], vix_bar))
    out = adapter.reduce(adapter.initialize(binding), frame, None)
    return binding, adapter, frame, out


def position_of(out):
    return OptionPosition(
        id=out.request.position_id, basket=out.request.basket, status=PositionStatus.OPEN
    )


SENSEX, BANK = OptionIndex.SENSEX, OptionIndex.BANKNIFTY


# ---------------------------------------------------------------- D06 scaled Model 2


@pytest.mark.parametrize("index,spot", [(SENSEX, "82000"), (BANK, "55000")])
def test_scaled_model2_entry_uses_partner_minimum_credit_margin_and_flag(index, spot):
    _, adapter, _, out = run_entry(OptionModel.MODEL2, index)
    request = out.request
    assert request is not None and "SCALED_MODEL2_ENTRY_SELECTED" in out.reasons
    limits = request.entry_acceptance
    assert limits.minimum_credit_points == Decimal(spot) * Decimal("0.00047")
    assert limits.maximum_loss_inr is None  # never enforced on scaled indices
    assert limits.flag_maximum_loss_above_inr == 12500
    assert (limits.margin_multiple, limits.maximum_margin_inr) == (Decimal("1.5"), Decimal(200000))
    saved = ScaledModel2State.model_validate_json(out.state_json)
    assert saved.filters.vix_filter == "PASS" and saved.filters.plain_vix == 14
    assert saved.filters.filter_4b == saved.filters.filter_4d == "OFF"
    assert saved.risk_prepared and saved.condor_selection.basket == request.basket
    assert adapter.current_policy and adapter.policy_version == SCALED_MODEL2_PARTNER_POLICY_VERSION
    assert adapter.state_schema == SCALED_MODEL2_SCHEMA


def test_sensex_example_minimum_credit_is_38_5_points_and_bank_nifty_28_2():
    assert Decimal(82000) * Decimal("0.00047") == Decimal("38.54")
    assert Decimal(60000) * Decimal("0.00047") == Decimal("28.2")


def test_scaled_model2_skips_when_plain_india_vix_is_above_28_on_the_decision_candle():
    _, _, _, out = run_entry(OptionModel.MODEL2, BANK, vix="28.01")
    assert out.request is None and out.reasons == ("VIX_LIMIT", "R_DEFAULT")
    saved = ScaledModel2State.model_validate_json(out.state_json)
    assert saved.phase == "SKIPPED" and saved.filters.vix_filter == "SKIP"
    assert saved.filters.plain_vix == Decimal("28.01") and saved.scaled_selection is None
    _, _, _, edge = run_entry(OptionModel.MODEL2, BANK, vix="28")
    assert edge.request is not None  # exactly 28 passes; VIX x R is not used for the filter


def test_vix_times_ratio_only_places_strikes_not_the_filter():
    # Plain VIX 25 passes even though 25 x 1.2 = 30 is above 28.
    _, _, _, out = run_entry(OptionModel.MODEL2, BANK, vix="25")
    assert out.request is not None
    selection = ScaledModel2State.model_validate_json(out.state_json).scaled_selection
    assert selection.effective_vix == Decimal(25) * Decimal("1.2") and selection.raw_vix == 25


def test_scaled_model2_uses_the_partner_strike_rules_with_substitution_evidence():
    binding, adapter = scaled_setup(OptionModel.MODEL2, SENSEX)
    probe = run_entry(OptionModel.MODEL2, SENSEX)[3]
    call = probe.request.basket.legs[0].strike
    frame = frame_for(binding, execution=ctx())
    holes = replace(
        frame,
        contracts=type(frame.contracts)(
            frame.contracts.index,
            frame.contracts.session_date,
            tuple(
                r
                for r in frame.contracts.contracts
                if not (r.strike == call and r.option_type == "CE")
            ),
        ),
    )
    out = adapter.reduce(adapter.initialize(binding), holes, None)
    assert out.request is not None
    selection = ScaledModel2State.model_validate_json(out.state_json).scaled_selection
    assert selection.substituted_anchor and selection.strike_subs[0].leg == "SHORT_CALL"
    assert {abs(e.used - e.target) for e in selection.strike_subs} <= {Decimal(100)}


def test_scaled_model2_margin_skip_is_in_the_assessment_with_margin_assumed():
    _, _, _, out = run_entry(OptionModel.MODEL2, SENSEX)
    limits = out.request.entry_acceptance

    class Fill:
        request = out.request
        cash_flow = Decimal(40) * 20
        prices = ()

        class initial:
            cut = type("C", (), {"sequence": 1})()
            midpoints = spreads = ()

        final = initial

    # maximum loss ~ (width 700 - credit) x lot + charges; margin = loss x 1.5
    lot = Fill.request.basket.legs[0].lot_size
    for credit, reason in (("40", None), ("1", None)):
        Fill.cash_flow = Decimal(credit) * lot
        outcome = assess_entry(Fill)  # type: ignore[arg-type]
        assert outcome.margin_basis == "ASSUMED"
        assert outcome.margin_inr == outcome.maximum_loss_inr * Decimal("1.5")
        assert outcome.rejection in {reason, "SKIP_CREDIT"}
    big = Fill.request.model_copy(
        update={
            "entry_acceptance": limits.model_copy(
                update={"minimum_credit_points": Decimal(0), "maximum_margin_inr": Decimal(1000)}
            )
        }
    )
    Fill.request = big
    Fill.cash_flow = Decimal(40) * lot
    skipped = assess_entry(Fill)  # type: ignore[arg-type]
    assert skipped.rejection == "SKIP_MARGIN"
    Fill.request = out.request
    Fill.cash_flow = Decimal(1) * lot  # credit below 0.047% of spot
    assert assess_entry(Fill).rejection == "SKIP_CREDIT"  # type: ignore[arg-type]


def test_margin_cap_boundary_is_exactly_forty_percent_of_capital():
    request_limits = EntryAcceptance(
        kind="CREDIT",
        minimum_credit_points=Decimal(1),
        margin_multiple=Decimal("1.5"),
        maximum_margin_inr=Decimal(200000),
    )
    assert request_limits.model_dump(mode="json")["maximum_margin_inr"] == "200000"
    assert Decimal(200000) / Decimal("1.5") * Decimal("1.5") == Decimal(200000)
    plain = EntryAcceptance(kind="CREDIT", minimum_credit_points=Decimal(1))
    assert "margin_multiple" not in plain.model_dump(mode="json")  # earlier requests unchanged
    with pytest.raises(ValueError, match="together"):
        EntryAcceptance(kind="CREDIT", minimum_credit_points=1, margin_multiple=Decimal(1))


# ---------------------------------------------------------------- D04 scaled Model 4


@pytest.mark.parametrize("index,spot", [(SENSEX, "82000"), (BANK, "55000")])
def test_scaled_model4_entry_one_lot_minimum_credit_and_no_target(index, spot):
    _, adapter, _, out = run_entry(OptionModel.MODEL4, index)
    request = out.request
    assert request is not None and "SCALED_MODEL4_ENTRY_SELECTED" in out.reasons
    limits = request.entry_acceptance
    assert limits.minimum_credit_points == Decimal(spot) * Decimal("0.00055")
    assert limits.maximum_loss_inr is None and limits.flag_maximum_loss_above_inr == 12500
    assert limits.maximum_margin_inr is None and limits.margin_multiple is None  # no margin skip
    assert adapter.policy_version == SCALED_MODEL4_PARTNER_POLICY_VERSION
    assert adapter.state_schema == SCALED_MODEL4_SCHEMA
    saved = ScaledModel4State.model_validate_json(out.state_json)
    assert saved.filters is None  # Model 4 has no VIX filter


def test_scaled_model4_stop_is_on_mid_with_bid_ask_shadow_and_holds_otherwise():
    binding, adapter, _, out = run_entry(OptionModel.MODEL4, SENSEX)
    position = position_of(out)
    at = entry_at(binding)

    def manage(sequence, **mark):
        frame = frame_for(
            binding,
            at=at.replace(minute=25),
            sequence=sequence,
            execution=mark_ctx(sequence, **mark),
        )
        return adapter.reduce(State(SCALED_MODEL4_SCHEMA, out.state_json), frame, position)

    held = manage(300, mid="79", executable="95", credit="40")
    assert held.request is None and "STOP_SHADOW_BIDASK" in held.reasons
    fired = manage(301, mid="80", executable="95", credit="40")
    assert fired.request is not None and "MODEL4_STOP_LATCHED" in fired.reasons
    one_sided = manage(302, mid="500", executable="500", credit="40", ready=False)
    assert one_sided.request is None  # missing quote never fires


def test_scaled_model4_logs_overlap_with_open_model2_but_still_enters():
    open_id = "00000000-0000-0000-0000-000000000042"
    _, _, _, out = run_entry(
        OptionModel.MODEL4, SENSEX, execution=ctx(overlap_m2_session_ids=[open_id])
    )
    assert out.request is not None and "OVERLAP_M2" in out.reasons
    assert ScaledModel4State.model_validate_json(out.state_json).overlap_m2 == (open_id,)


# ---------------------------------------------------------------- D04/D05 logged-only risk


@pytest.mark.parametrize(
    "changes,flag",
    [
        ({"day_net": Decimal(-7500)}, "WOULD_PAUSE_DAILY"),
        ({"month_net": Decimal(-20000)}, "WOULD_PAUSE_MONTHLY"),
        ({"losing_streak": 3, "pause_remaining": 2}, "WOULD_PAUSE_STREAK"),
    ],
)
@pytest.mark.parametrize("model", [OptionModel.MODEL2, OptionModel.MODEL4])
def test_rupee_limits_are_logged_flags_that_never_skip_a_scaled_entry(model, changes, flag):
    from app.domain.live.partner_risk import dump_risk
    from app.domain.model2.risk import RiskState

    binding, adapter = scaled_setup(model, SENSEX)
    at = entry_at(binding)
    day = (at or frame_for(binding).event.available_at).astimezone(EXCHANGE_ZONE).date()
    risk = RiskState(Decimal(500000), day=day, month=(day.year, day.month), **changes)
    execution = ctx(prior_risk_status="READY", prior_risk=dump_risk(risk))
    out = adapter.reduce(
        adapter.initialize(binding), frame_for(binding, at=at, execution=execution), None
    )
    assert out.request is not None  # still enters
    assert flag in out.reasons
    saved = (
        ScaledModel2State if model == OptionModel.MODEL2 else ScaledModel4State
    ).model_validate_json(out.state_json)
    assert flag in saved.risk_flags and saved.phase == "REQUESTED" and saved.reason is None


def test_maxloss_over_and_assumed_margin_are_logged_after_the_fill_without_skipping():
    binding, adapter, _, out = run_entry(OptionModel.MODEL2, SENSEX)
    position = position_of(out)
    lot = position.basket.legs[0].lot_size
    feedback = ctx(
        open_position_id=str(position.id),
        entry_credit_points="40",
        mark_ready=False,
        mark_sequence=0,
        closing_mid_points=None,
        closing_executable_points=None,
        mark_evidence=[],
    )
    frame = frame_for(binding, sequence=400, execution=feedback)
    after = adapter.reduce(State(SCALED_MODEL2_SCHEMA, out.state_json), frame, position)
    saved = ScaledModel2State.model_validate_json(after.state_json)
    loss = (Decimal(700) - 40) * lot + 400
    assert saved.scaled_budget.maximum_loss == loss
    assert saved.scaled_budget.assumed_margin == loss * Decimal("1.5")
    assert saved.margin_basis == "ASSUMED"
    assert ("MAXLOSS_OVER" in saved.risk_flags) == (loss > 12500)
    if loss > 12500:
        assert "MAXLOSS_OVER" in after.reasons
    diagnostics = scaled_diagnostics(State(SCALED_MODEL2_SCHEMA, after.state_json))
    assert diagnostics["margin_basis"] == "ASSUMED" and "risk_flags" in diagnostics


def test_scaled_model2_exit_rules_include_the_bse_halt_and_feed_gap_emergency():
    binding, adapter, _, out = run_entry(OptionModel.MODEL2, SENSEX)
    assert adapter.fo_segment == "BSE_FO"
    assert scaled_setup(OptionModel.MODEL2, BANK)[1].fo_segment == "NSE_FO"
    position = position_of(out)
    gap = ctx(
        open_position_id=str(position.id),
        entry_credit_points="40",
        mark_ready=False,
        mark_sequence=0,
        feed_gap_last={
            "started_at": "2026-12-28T09:30:00+05:30",
            "resumed_at": "2026-12-28T09:41:00+05:30",
            "end_sequence": 120,
        },
    )
    frame = frame_for(binding, sequence=500, execution=gap)
    after = adapter.reduce(State(SCALED_MODEL2_SCHEMA, out.state_json), frame, position)
    assert after.request is not None and "MODEL2_EMERGENCY_LATCHED" in after.reasons


# ---------------------------------------------------------------- D02 ratio on scaled indices


def partner_ratio_saved(index, history_factor="1.4"):
    binding, adapter = scaled_setup(OptionModel.MODEL2, index)
    day = BANK_EXPIRY if index == BANK else EXPIRY
    day = calendar_previous(index, day)
    history = history_for(index, day, history_factor)
    frame = frame_for(binding, execution=ctx(), history=history)
    out = adapter.reduce(adapter.initialize(binding), frame, None)
    return ScaledModel2State.model_validate_json(out.state_json)


def calendar_previous(index, expiry):
    from tests.live.test_option_market_inputs import calendar_for

    return calendar_for(index).calendar.previous_session(expiry).session_date


def test_bank_nifty_ratio_is_applied_with_partner_rule_version():
    saved = partner_ratio_saved(BANK)
    assert saved.daily_ratio.rule_version == "PARTNER_2026_12_05"
    assert saved.daily_ratio.return_count == 20 and len(saved.daily_ratio.sessions) == 21
    assert abs(saved.daily_ratio.value - Decimal("1.4")) < Decimal("1e-20")
    assert saved.scaled_selection.applied_ratio == saved.daily_ratio.value
    assert abs(saved.scaled_selection.effective_vix - 14 * saved.daily_ratio.value) < Decimal(
        "1e-20"
    )


def test_sensex_ratio_is_logged_but_not_applied():
    saved = partner_ratio_saved(SENSEX)
    assert saved.daily_ratio.value is not None and saved.daily_ratio.value != 1
    assert saved.scaled_selection.applied_ratio == 1
    assert saved.scaled_selection.effective_vix == 14


def test_bank_nifty_defaults_to_1_2_with_r_default_when_closes_are_missing():
    saved = partner_ratio_saved(BANK, "1.4")
    assert saved.scaled_selection is not None
    binding, adapter = scaled_setup(OptionModel.MODEL2, BANK)
    out = adapter.reduce(adapter.initialize(binding), frame_for(binding, execution=ctx()), None)
    ratio = ScaledModel2State.model_validate_json(out.state_json).daily_ratio
    assert (ratio.value, ratio.flags) == (Decimal("1.2"), ("R_DEFAULT",)) and out.request


def test_partner_scaled_models_5_6_hedge_use_partner_ratio_and_strike_rules():
    for index in (SENSEX, BANK):
        for model, config in (
            (OptionModel.MODEL5, "5A-original"),
            (OptionModel.MODEL6, "6A"),
            (OptionModel.MONTHLY_HEDGE, "6A-H-component"),
        ):
            shadow = config == "5A-original"
            binding, adapter = scaled_setup(model, index, config, shadow=shadow)
            assert (
                adapter.current_policy and adapter.policy_version == SCALED_PARTNER_POLICY_VERSION
            )
            assert adapter.ratio_rules == PARTNER and adapter.strike_rules == PARTNER
            out = adapter.reduce(adapter.initialize(binding), frame_for(binding), None)
            assert out.request is not None
            saved = ScaledState.model_validate_json(out.state_json)
            assert saved.daily_ratio.rule_version == "PARTNER_2026_12_05"
            applied = saved.scaled_selection.applied_ratio
            assert applied == (saved.daily_ratio.value if index == BANK else 1)
            assert adapter.state_schema == STATE_SCHEMA


def test_partner_scaled_6_sensex_with_history_matches_the_ratio_but_ignores_it():
    binding, adapter = scaled_setup(OptionModel.MODEL6, SENSEX, "6A")
    day = calendar_previous(SENSEX, EXPIRY)
    history = history_for(SENSEX, day, "1.5")
    out = adapter.reduce(adapter.initialize(binding), frame_for(binding, history=history), None)
    saved = ScaledState.model_validate_json(out.state_json)
    assert abs(saved.daily_ratio.value - Decimal("1.5")) < Decimal("1e-20")
    assert saved.scaled_selection.applied_ratio == 1


# ---------------------------------------------------------------- identity, old policies, real feed


def test_old_scaled_policies_and_behaviour_are_unchanged():
    binding, adapter = legacy_setup()
    assert adapter.policy_version == "scaled-index-options-controlled-v1-draft1"
    assert adapter.strike_rules is None and adapter.ratio_rules is None
    assert not getattr(adapter, "current_policy", False)
    out = adapter.reduce(adapter.initialize(binding), frame_for(binding), None)
    saved = ScaledState.model_validate_json(out.state_json)
    assert saved.daily_ratio.rule_version is None
    assert "rule_version" not in json.loads(out.state_json)["daily_ratio"]
    assert "strike_subs" not in json.loads(out.state_json)["scaled_selection"]
    with pytest.raises(ValueError, match="D04"):
        scaled_fixture_adapter(model=OptionModel.MODEL2, index=SENSEX)
    with pytest.raises(ValueError):
        scaled_fixture_adapter(model=OptionModel.MODEL4, index=BANK, return_count=20)


def test_partner_scaled_identities_are_distinct_per_model_and_index_and_not_registered():
    seen = set()
    for model in OptionModel:
        for index in (SENSEX, BANK):
            adapter = scaled_partner_adapter(model=model, index=index)
            assert adapter.indices == (index,) and adapter.current_policy
            assert adapter.adapter_identity not in seen
            seen.add(adapter.adapter_identity)
            assert adapter.adapter_identity[2].startswith(
                f"{index.value.lower()}-partner-2026-12-05-"
            )
            assert adapter.adapter_identity not in EXPANDED_ADAPTERS
    assert len(seen) == 10


def test_real_feed_scaled_stays_blocked_with_the_renamed_code_and_old_code_for_old_policies():
    for model in OptionModel:
        for index in (SENSEX, BANK):
            binding, adapter = scaled_setup(model, index, fixture_only=False)
            with pytest.raises(
                ValueError, match="^SCALED_REAL_FEED_ADMISSION_PENDING_ACCESS_AND_DATA$"
            ):
                adapter.initialize(binding)
    binding, adapter = legacy_setup()
    with pytest.raises(
        ValueError, match="^SCALED_REAL_FEED_ADMISSION_PENDING_D02_ACCESS_AND_DATA$"
    ):
        adapter.initialize(binding.model_copy(update={"fixture_only": False}))


def test_scaled_input_deadline_covers_the_new_schemas():
    binding, adapter = scaled_setup(OptionModel.MODEL2, SENSEX)
    frame = frame_for(binding, execution=ctx(), observations=False)
    waiting = adapter.reduce(adapter.initialize(binding), frame, None)
    deadline = scaled_input_deadline(State(SCALED_MODEL2_SCHEMA, waiting.state_json))
    assert deadline is not None and deadline > frame.event.available_at


# ---------------------------------------------------------------- store acceptance


def acceptance_store(binding):
    store = object.__new__(OptionExecutionStore)
    store.binding = binding
    return store


def scaled_request(model, index, **limits):
    _, _, _, out = run_entry(model, index)
    base = out.request.entry_acceptance
    return out.request.model_copy(
        update={"entry_acceptance": base.model_copy(update=limits) if limits else base}
    )


@pytest.mark.parametrize("model", [OptionModel.MODEL2, OptionModel.MODEL4])
@pytest.mark.parametrize("index", [SENSEX, BANK])
def test_store_accepts_scaled_partner_condors_and_rejects_enforced_or_wrong_limits(model, index):
    binding, _ = scaled_setup(model, index, fixture_only=False)
    store = acceptance_store(binding)
    store._validate_entry_limits(scaled_request(model, index))
    for bad in (
        {"maximum_loss_inr": Decimal(12500)},
        {"flag_maximum_loss_above_inr": None},
        # Only Model 2 carries the margin skip; Model 4 must not.
        {"margin_multiple": None, "maximum_margin_inr": None}
        if model == OptionModel.MODEL2
        else {"margin_multiple": Decimal("1.5"), "maximum_margin_inr": Decimal(200000)},
        {"maximum_margin_inr": Decimal(250000)},
        {"minimum_credit_points": Decimal(1)},
    ):
        with pytest.raises(LiveDomainError):
            store._validate_entry_limits(scaled_request(model, index, **bad))
    with pytest.raises(LiveDomainError, match="explicit final-price"):
        store._validate_entry_limits(
            scaled_request(model, index).model_copy(update={"entry_acceptance": None})
        )


def test_store_percent_of_spot_minimum_differs_between_models_2_and_4():
    binding, _ = scaled_setup(OptionModel.MODEL2, SENSEX, fixture_only=False)
    request = scaled_request(OptionModel.MODEL2, SENSEX, minimum_credit_points=Decimal("45.1"))
    with pytest.raises(LiveDomainError, match="percent-of-spot"):
        # 0.055% of spot is above 0.047% of spot: a Model 4 minimum is not a Model 2 minimum.
        acceptance_store(binding)._validate_entry_limits(request)


def test_store_accepts_scaled_models_5_6_hedge_per_their_existing_rules():
    for model, config in (
        (OptionModel.MODEL5, "5A-original"),
        (OptionModel.MODEL6, "6A"),
        (OptionModel.MONTHLY_HEDGE, "6A-H-component"),
    ):
        binding, adapter = scaled_setup(model, SENSEX, config, shadow=config == "5A-original")
        out = adapter.reduce(adapter.initialize(binding), frame_for(binding), None)
        real = binding.model_copy(update={"fixture_only": False})
        acceptance_store(real)._validate_entry_limits(out.request)
        if model != OptionModel.MONTHLY_HEDGE:
            wrong = out.request.model_copy(
                update={
                    "entry_acceptance": out.request.entry_acceptance.model_copy(
                        update={"maximum_loss_inr": Decimal(12500)}
                    )
                }
            )
            with pytest.raises(LiveDomainError):
                acceptance_store(real)._validate_entry_limits(wrong)


def test_store_keeps_the_scaled_block_for_non_partner_policies():
    binding, _ = scaled_setup(OptionModel.MODEL2, SENSEX, fixture_only=False)
    old = binding.model_copy(update={"policy_version": "scaled-index-options-controlled-v1-draft1"})
    with pytest.raises(LiveDomainError, match="SCALED_ENTRY_ACCEPTANCE_NOT_IMPLEMENTED"):
        acceptance_store(old)._validate_entry_limits(scaled_request(OptionModel.MODEL2, SENSEX))


def test_select_scaled_options_still_fails_closed_without_partner_rules():
    selected = select_scaled_options(
        master(SENSEX, NOW.date(), EXPIRY),
        expiry=EXPIRY,
        spot=Decimal(82500),
        vix=Decimal(14),
        model=OptionModel.MODEL6,
        configuration="6A",
    )
    assert selected.basket is None and selected.reason == "D03_WING_ROUNDING_TIE"
