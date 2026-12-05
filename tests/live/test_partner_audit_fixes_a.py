"""Audit fixes A: Model 5 D03, resume alert, halt status, market-hours gap, late settlement."""

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import pytest

from app.domain.live.algorithm import State
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.expiry_condors import Model4PartnerState, Model5State
from app.domain.live.model2_expanded import PARTNER_STATE_SCHEMA, ExpandedModel2PartnerState
from app.domain.live.option_strategy import OptionModel
from app.domain.live.partner_risk import (
    _tracks_resume,
    dump_risk,
    feed_gap_due,
    market_hours_lost,
    prior_risk_context,
)
from app.domain.live.scaled_strategy import ScaledModel2State, ScaledModel4State
from app.domain.live.strike_rules import STRIKE_RULES_PARTNER_2026_12_05
from app.domain.model2.market import EXCHANGE_ZONE
from app.domain.model2.risk import RiskState
from app.infrastructure.live.expiry_condor_adapters import (
    model5_adapter,
    model5_partner_adapter,
)
from app.infrastructure.live.option_operator_store import ALERT_CODES
from app.infrastructure.live.option_runtime import EXPANDED_ADAPTERS, partner_diagnostics
from tests.live import test_expiry_condors as m4
from tests.live import test_model2_expanded as m2
from tests.live.test_model6_paper import NOW as M2_NOW
from tests.live.test_option_execution import event as m2_event
from tests.live.test_partner_decisions_d01_d04_d05 import (
    CTX,
    acceptance_store,
    ctx,
    m2_feedback,
    m2_partner_entered,
    m4_entered,
    m4_setup,
    partner_binding,
)
from tests.live.test_partner_decisions_d03_d06_scaled import (
    BANK,
    SENSEX,
    scaled_request,
    scaled_setup,
)

IST = EXCHANGE_ZONE


# ---------------------------------------------------------------- 1. Model 5 partner adapter


def m5_out(adapter, **frame_args):
    binding, _ = m4.setup()
    binding = binding.model_copy(
        update={
            "code_version": adapter.adapter_identity[1],
            "adapter_version": adapter.adapter_identity[2],
            "state_schema": adapter.state_schema,
            "policy_version": adapter.policy_version,
            "policy_hash": adapter.policy_hash,
            "artifact_hash": adapter.artifact_hash,
        }
    )
    initial = adapter.initialize(binding)
    return initial, adapter.reduce(
        initial, m4.frame(reference=m4.opening("0.21"), **frame_args), None
    )


def test_model5_partner_adapter_is_current_and_the_old_one_stays_registered():
    old, new = model5_adapter(), model5_partner_adapter()
    assert EXPANDED_ADAPTERS[old.adapter_identity].policy_version == old.policy_version
    assert EXPANDED_ADAPTERS[new.adapter_identity].policy_version == new.policy_version
    assert old.strike_rules is None and not getattr(old, "current_policy", False)
    assert new.strike_rules == STRIKE_RULES_PARTNER_2026_12_05 and new.current_policy
    assert new.policy_version == "model5-nifty-paper-v1-partner-2026-12-05"
    assert new.adapter_identity[:2] == old.adapter_identity[:2] != new.adapter_identity[1:]
    assert new.adapter_identity != old.adapter_identity and new.policy_hash != old.policy_hash
    assert old.policy_version == "model5-nifty-paper-v1-draft1"


def test_model5_partner_substitutes_unlisted_short_and_old_adapter_still_fails_closed():
    _, plain = m5_out(model5_partner_adapter(), contracts=m4.master())
    short = int(plain.request.basket.legs[0].strike)
    missing = m4.master(missing=(short,))
    initial, new = m5_out(model5_partner_adapter(), contracts=missing)
    assert new.request is not None and new.request.basket.legs[0].strike != short
    state = Model5State.model_validate_json(new.state_json)
    assert state.condor_selection.strike_subs
    outputs, reasons = partner_diagnostics(
        model5_partner_adapter(), initial.body, new.state_json, {}
    )
    assert reasons == ("STRIKE_SUB",) and outputs["strike_subs"]
    # Once logged the reason is not repeated; scaled chains keep their own diagnostics.
    assert (
        partner_diagnostics(model5_partner_adapter(), new.state_json, new.state_json, {})[1] == ()
    )
    assert partner_diagnostics(
        model5_partner_adapter(), initial.body, new.state_json, {"x": 1}
    ) == (
        {},
        (),
    )
    _, old = m5_out(model5_adapter(), contracts=missing)
    assert old.request is None  # historical behavior is unchanged


def test_partner_diagnostics_expose_stop_shadow_for_nifty_partner_schemas():
    adapter, entered, _ = m4_entered()
    outputs, reasons = partner_diagnostics(adapter, entered.state_json, entered.state_json, {})
    assert outputs["stop_shadow"]["tag"] == "STOP_SHADOW_BIDASK" and reasons == ()
    assert partner_diagnostics(model5_adapter(), b"{}", entered.state_json, {}) == ({}, ())


# ---------------------------------------------------------------- 2. resume alert


def paused_risk(day, month, **changes):
    return RiskState(Decimal(500000), day=day, month=month, **changes)


def run_m4(risk, **context):
    binding, adapter = m4_setup()
    return adapter.reduce(
        adapter.initialize(binding),
        m4.frame(execution=ctx(prior_risk_status="READY", prior_risk=dump_risk(risk), **context)),
        None,
    )


def test_alert_code_is_registered_as_an_operator_alert():
    assert ALERT_CODES["LOSS_STREAK_RESUMED"] == "INFO"


def test_model4_last_paused_cycle_marks_the_pause_ended_and_carries_it():
    risk = paused_risk(m4.NOW.date(), (2026, 12), losing_streak=3, pause_remaining=1)
    out = run_m4(risk)
    state = Model4PartnerState.model_validate_json(out.state_json)
    assert out.reasons == ("LOSS_STREAK_PAUSE",) and state.risk.pause_remaining == 0
    assert state.pause_ended and not state.pause_resumed
    carried = prior_risk_context([("STOPPED", {"state_json": out.state_json.decode()})])
    assert carried["prior_pause_ended"] is True
    # The first pause cycle (2 -> 1) has not ended it.
    first = run_m4(paused_risk(m4.NOW.date(), (2026, 12), losing_streak=3, pause_remaining=2))
    assert not Model4PartnerState.model_validate_json(first.state_json).pause_ended


def test_model4_first_allowed_gate_after_the_pause_alerts_once():
    risk = paused_risk(m4.NOW.date(), (2026, 12))
    out = run_m4(risk, prior_pause_ended=True)
    state = Model4PartnerState.model_validate_json(out.state_json)
    assert out.request is not None and "LOSS_STREAK_RESUMED" in out.reasons
    assert state.pause_resumed and not state.pause_ended
    binding, adapter = m4_setup()
    again = adapter.reduce(
        State("stockbot.model4-nifty-state.v2", out.state_json),
        m4.frame(execution=ctx(prior_risk_status="READY", prior_risk=dump_risk(risk))),
        None,
    )
    assert "LOSS_STREAK_RESUMED" not in again.reasons
    plain = run_m4(risk)
    assert "LOSS_STREAK_RESUMED" not in plain.reasons


def test_model4_other_skip_after_the_pause_keeps_the_pending_alert():
    risk = paused_risk(m4.NOW.date(), (2026, 12), day_net=Decimal(-7500))
    out = run_m4(risk, prior_pause_ended=True)
    state = Model4PartnerState.model_validate_json(out.state_json)
    assert out.reasons == ("DAILY_LOSS_LIMIT",) and state.pause_ended and not state.pause_resumed


def test_expanded_model2_resume_alert():
    adapter, _, _ = m2_partner_entered()
    binding = partner_binding(
        adapter, OptionModel.MODEL2, fixture_only=True, configuration="primary_200"
    )
    risk = paused_risk(M2_NOW.date(), (2026, 11))
    out = adapter.reduce(
        adapter.initialize(binding),
        m2.frame(
            execution=ctx(
                prior_risk_status="READY", prior_risk=dump_risk(risk), prior_pause_ended=True
            )
        ),
        None,
    )
    assert out.request is not None and "LOSS_STREAK_RESUMED" in out.reasons
    assert ExpandedModel2PartnerState.model_validate_json(out.state_json).pause_resumed


def test_scaled_logged_only_chains_never_raise_the_resume_alert():
    assert not _tracks_resume(ScaledModel4State.model_construct())
    assert not _tracks_resume(ScaledModel2State.model_construct())
    assert _tracks_resume(Model4PartnerState.model_construct())


# ---------------------------------------------------------------- 3. market halt


def status_frame(position, sequence, seconds, status, segment="NSE_FO"):
    base = m2.frame(sequence, seconds, execution=m2_feedback(position, sequence), observations=())
    payload = {"segment_status": {segment: status} if status is not None else {}}
    return replace(
        base,
        event=replace(
            m2_event(sequence, seconds, InputKind.MARKET_STATUS),
            origin=InputOrigin.WS_UPDATE,
            payload=payload,
        ),
    )


def exit_reason(out):
    return ExpandedModel2PartnerState.model_validate_json(out.state_json).exit_reason


def at_ist(hour, minute):
    target = datetime.combine(M2_NOW.astimezone(IST).date(), time(hour, minute), IST)
    return int((target - M2_NOW).total_seconds())


@pytest.mark.parametrize("status", ["NORMAL_CLOSE", "CLOSING_START", "CLOSING_END", "PRE_OPEN_END"])
def test_mid_session_non_open_fo_status_is_a_halt(status):
    adapter, chosen, position = m2_partner_entered()
    out = adapter.reduce(
        State(PARTNER_STATE_SCHEMA, chosen.state_json),
        status_frame(position, 111, at_ist(11, 0), status),
        position,
    )
    assert exit_reason(out) == "EMERGENCY" and out.request is not None


@pytest.mark.parametrize(
    "status,hour,minute",
    [
        ("NORMAL_OPEN", 11, 0),
        ("PRE_OPEN_START", 9, 0),
        ("PRE_OPEN_END", 9, 8),
        ("NORMAL_OPEN", 9, 15),
        ("NORMAL_CLOSE", 15, 30),
        ("CLOSING_START", 15, 40),
        ("NORMAL_CLOSE", 15, 25),
        ("NORMAL_CLOSE", 9, 15),
        (None, 11, 0),
        ("SOMETHING_NEW", 11, 0),
    ],
)
def test_normal_transitions_and_missing_status_never_exit(status, hour, minute):
    adapter, chosen, position = m2_partner_entered()
    out = adapter.reduce(
        State(PARTNER_STATE_SCHEMA, chosen.state_json),
        status_frame(position, 111, at_ist(hour, minute), status),
        position,
    )
    assert exit_reason(out) is None


def test_other_segment_status_and_non_ws_status_do_not_exit():
    adapter, chosen, position = m2_partner_entered()
    other = adapter.reduce(
        State(PARTNER_STATE_SCHEMA, chosen.state_json),
        status_frame(position, 111, at_ist(11, 0), "NORMAL_CLOSE", segment="BSE_FO"),
        position,
    )
    assert exit_reason(other) is None
    replayed = status_frame(position, 112, at_ist(11, 0), "NORMAL_CLOSE")
    replayed = replace(replayed, event=replace(replayed.event, origin=InputOrigin.REST_HISTORY))
    assert (
        exit_reason(
            adapter.reduce(State(PARTNER_STATE_SCHEMA, chosen.state_json), replayed, position)
        )
        is None
    )


def test_old_expanded_model2_policy_ignores_the_new_status_rule():
    binding, adapter = m2.setup()
    assert adapter.halt_on_non_open_status is False


# ---------------------------------------------------------------- 4. feed gap, market hours


def ist(day, hour, minute):
    return datetime(2026, 12, day, hour, minute, tzinfo=IST)


def gap(start, end):
    return {
        "feed_gap_last": {
            "started_at": start.astimezone(UTC).isoformat(),
            "resumed_at": end.astimezone(UTC).isoformat(),
            "end_sequence": 7,
        }
    }


def test_market_hours_lost_counts_only_session_time():
    assert market_hours_lost(ist(1, 15, 25), ist(2, 9, 25)) == timedelta(minutes=15)
    assert market_hours_lost(ist(4, 15, 29), ist(7, 9, 16)) == timedelta(minutes=2)  # weekend
    assert market_hours_lost(ist(1, 10, 0), ist(1, 10, 11)) == timedelta(minutes=11)
    assert market_hours_lost(ist(1, 8, 0), ist(1, 9, 20)) == timedelta(minutes=5)
    assert market_hours_lost(ist(1, 16, 0), ist(1, 20, 0)) == timedelta(0)


def test_overnight_gap_does_not_trigger_but_over_ten_market_minutes_does():
    assert feed_gap_due(gap(ist(1, 15, 29), ist(2, 9, 16)), None) is None
    assert feed_gap_due(gap(ist(1, 15, 25), ist(2, 9, 20)), None) is None  # exactly 10 minutes
    assert feed_gap_due(gap(ist(1, 15, 25), ist(2, 9, 21)), None) == 7
    assert feed_gap_due(gap(ist(1, 10, 0), ist(1, 10, 11)), None) == 7
    assert feed_gap_due(gap(ist(1, 10, 0), ist(1, 10, 11)), 7) is None


def test_session_calendar_hours_can_exclude_a_holiday():
    holiday = date(2026, 12, 2)

    def hours(day):
        return None if day == holiday else (time(9, 15), time(15, 30))

    assert feed_gap_due(gap(ist(2, 10, 0), ist(2, 11, 0)), None, hours) is None
    assert feed_gap_due(gap(ist(2, 10, 0), ist(2, 11, 0)), None) == 7


def test_partner_model2_ignores_an_overnight_gap_through_the_reducer():
    adapter, chosen, position = m2_partner_entered()
    start = datetime(2026, 11, 27, 15, 26, tzinfo=IST)  # Friday close to Monday open
    context = gap(start, datetime(2026, 11, 30, 9, 20, tzinfo=IST))
    out = adapter.reduce(
        State(PARTNER_STATE_SCHEMA, chosen.state_json),
        m2.frame(130, 900, execution=m2_feedback(position, 130, mark="60", **context)),
        position,
    )
    saved = ExpandedModel2PartnerState.model_validate_json(out.state_json)
    assert out.request is None and not saved.feed_gap_emergency


# ---------------------------------------------------------------- 5. late settlement


def late_context(position, expiry, net="-100"):
    closed_at = datetime.combine(expiry + timedelta(days=1), time(11, 0), IST)
    return State.freeze(
        CTX,
        {
            "starting_capital": "500000",
            "last_closed_position_id": str(position.id),
            "last_closed_at": closed_at.isoformat(),
            "last_realized_net": net,
            "signal_complete": True,
            "outcome": "PAPER_CLOSED",
        },
    )


def test_model4_next_day_settlement_books_on_the_expiry_session():
    adapter, entered, position = m4_entered()
    state = Model4PartnerState.model_validate_json(entered.state_json)
    expiry = state.risk.current_cycle.expiry
    out = adapter.reduce(
        entered.state_json and State("stockbot.model4-nifty-state.v2", entered.state_json),
        m4.frame(120, 10, execution=late_context(position, expiry)),
        None,
    )
    saved = Model4PartnerState.model_validate_json(out.state_json)
    assert saved.risk_result.booking_date == expiry
    assert saved.risk.day == expiry and saved.risk.day_net == Decimal(-100)
    assert saved.risk.month == (expiry.year, expiry.month)


def test_expanded_model2_next_day_settlement_books_on_the_expiry_session():
    adapter, chosen, position = m2_partner_entered()
    state = ExpandedModel2PartnerState.model_validate_json(chosen.state_json)
    expiry = state.risk.current_cycle.expiry
    out = adapter.reduce(
        State(PARTNER_STATE_SCHEMA, chosen.state_json),
        m2.frame(120, 10, execution=late_context(position, expiry)),
        None,
    )
    saved = ExpandedModel2PartnerState.model_validate_json(out.state_json)
    assert saved.risk_result.booking_date == expiry
    assert saved.risk.day == expiry and saved.risk.day_net == Decimal(-100)


# ---------------------------------------------------------------- 7. scaled Model 4 margin


@pytest.mark.parametrize("index", [SENSEX, BANK])
def test_scaled_model4_partner_has_no_margin_skip_but_model2_does(index):
    binding4, _ = scaled_setup(OptionModel.MODEL4, index, fixture_only=False)
    store4 = acceptance_store(binding4)
    store4._validate_entry_limits(
        scaled_request(OptionModel.MODEL4, index, margin_multiple=None, maximum_margin_inr=None)
    )
    with pytest.raises(LiveDomainError):
        store4._validate_entry_limits(
            scaled_request(
                OptionModel.MODEL4,
                index,
                margin_multiple=Decimal("1.5"),
                maximum_margin_inr=Decimal(200000),
            )
        )
    binding2, _ = scaled_setup(OptionModel.MODEL2, index, fixture_only=False)
    with pytest.raises(LiveDomainError):
        acceptance_store(binding2)._validate_entry_limits(
            scaled_request(OptionModel.MODEL2, index, margin_multiple=None, maximum_margin_inr=None)
        )
