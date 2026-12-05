"""Controlled NIFTY adapter for expanded paper execution; legacy Model 2 is untouched."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal, DecimalException, localcontext
from typing import ClassVar, Literal
from uuid import uuid5

from pydantic import TypeAdapter

from app.domain.live.algorithm import IntentAction, State
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.expiry_condors import CondorSelection, _nearest, select_condor_partner
from app.domain.live.model6 import Model6Adapter, Model6State
from app.domain.live.option_contracts import DailyOptionMaster
from app.domain.live.option_inputs import OptionEntryInputs
from app.domain.live.option_marks import STOP_SHADOW_TAG, StopShadow, observe_shadow, stop_reading
from app.domain.live.option_strategy import (
    BasketRequest,
    EntryAcceptance,
    OptionBasket,
    OptionFrame,
    OptionIndex,
    OptionModel,
    OptionPosition,
    OptionTransition,
    StrategyBinding,
)
from app.domain.live.partner_risk import (
    calendar_session_hours,
    feed_gap_due,
    record_risk_result,
    risk_gate,
    with_resume_alert,
)
from app.domain.live.strike_rules import (
    STRIKE_RULES_PARTNER_2026_12_05,
    StrikeRules,
    require_strike_rules,
)
from app.domain.live.values import canonical_hash
from app.domain.model2.approved_specification import approved_specification_digest
from app.domain.model2.calendar import WeeklyCycle
from app.domain.model2.clock import choose_exit_reason
from app.domain.model2.market import EXCHANGE_ZONE
from app.domain.model2.risk import (
    RiskBudget,
    RiskEntry,
    RiskState,
    prepare_cycle,
    record_priced_result,
    risk_budget,
)
from app.domain.model2.selection import short_strikes

CODE_VERSION = "model2-expanded-nifty-controlled-v1"
STATE_SCHEMA = "stockbot.model2-expanded-nifty-state.v1"
POLICY_VERSION = "model2-expanded-nifty-controlled-v1-draft1"


def select_expanded_model2_nifty(
    master: DailyOptionMaster,
    *,
    expiry: date,
    spot: Decimal,
    vix: Decimal,
    configuration: str,
    rules: StrikeRules | None = None,
) -> CondorSelection:
    """``rules=STRIKE_RULES_PARTNER_2026_12_05`` opts into partner decision D03 (unlisted strikes)."""
    partner = require_strike_rules(rules)
    if (
        master.index != OptionIndex.NIFTY
        or master.session_date >= expiry
        or configuration not in {"primary_200", "alternative_150"}
        or any(not value.is_finite() or value <= 0 for value in (spot, vix))
    ):
        raise ValueError("Expanded Model 2 requires fixed NIFTY expiry-eve inputs")
    with localcontext() as context:
        context.prec = 42
        move = spot * vix / 100 / Decimal(252).sqrt()
        call_target, put_target = short_strikes(spot, vix)
    result = CondorSelection(
        one_day_move=move,
        raw_call=spot + move,
        raw_put=spot - move,
        computed_call=Decimal(call_target),
        computed_put=Decimal(put_target),
    )
    if vix > 28:
        return result.model_copy(update={"reason": "VIX_LIMIT"})
    if partner:
        # The legacy target already rounds ties away from spot; only listing differs.
        return select_condor_partner(
            master,
            expiry,
            result,
            Decimal(call_target),
            Decimal(put_target),
            Decimal(200 if configuration == "primary_200" else 150),
        )
    call, put = (
        _nearest(master, expiry, Decimal(call_target), "CE"),
        _nearest(master, expiry, Decimal(put_target), "PE"),
    )
    if call is None or put is None:
        return result.model_copy(update={"reason": "MISSING_OR_AMBIGUOUS_SHORT_CONTRACT"})
    width = 200 if configuration == "primary_200" else 150
    call_wing, put_wing = (
        master.exact(expiry, call.strike + width, "CE"),
        master.exact(expiry, put.strike - width, "PE"),
    )
    if call_wing is None or put_wing is None:
        return result.model_copy(update={"reason": "D03_MISSING_WING_SUBSTITUTION"})
    if put.strike > call.strike:
        return result.model_copy(update={"reason": "INVALID_PROTECTIVE_STRUCTURE"})
    return result.model_copy(
        update={
            "basket": OptionBasket(
                legs=(call.leg("SELL"), call_wing.leg("BUY"), put.leg("SELL"), put_wing.leg("BUY"))
            ),
            "substituted_shorts": call.strike != call_target or put.strike != put_target,
        }
    )


def basket_width(basket: OptionBasket) -> Decimal:
    """Widest short-to-wing distance of the actual four-leg basket."""
    return max(
        abs(basket.legs[1].strike - basket.legs[0].strike),
        abs(basket.legs[3].strike - basket.legs[2].strike),
    )


def vix_emergency(frame: OptionFrame) -> tuple[bool, tuple[int, ...], Decimal | None]:
    at = frame.event.available_at.astimezone(EXCHANGE_ZONE)
    end = at.replace(minute=at.minute // 5 * 5, second=0, microsecond=0)
    reference = end - timedelta(minutes=30)
    if reference.time() < time(9, 20) or frame.market is None:
        return False, (), None
    key = frame.market.read()["profile"]["vix_key"]
    rows: dict[datetime, tuple[int, Decimal]] = {}
    for row in frame.observations:
        if (
            row.kind != InputKind.BAR_FINAL
            or row.origin != InputOrigin.REST_HISTORY
            or row.instrument_key != key
            or row.payload.get("fidelity") != "PROVIDER_COMPLETE"
            or row.source_at is None
            or row.source_at.astimezone(EXCHANGE_ZONE).date() != at.date()
        ):
            continue
        try:
            start, actual_end = (
                datetime.fromisoformat(row.payload["start"]),
                datetime.fromisoformat(row.payload["end"]),
            )
            value = Decimal(row.payload["close"])
        except (KeyError, TypeError, ValueError, DecimalException):
            continue
        if (
            start != actual_end - timedelta(minutes=5)
            or actual_end != row.source_at
            or actual_end > end
            or not value.is_finite()
            or value <= 0
        ):
            continue
        if actual_end in rows and rows[actual_end][1] != value:
            raise ValueError("Conflicting completed VIX observations")
        rows[actual_end] = (row.sequence, value)

    def near(desired: datetime) -> tuple[int, Decimal] | None:
        for point in (desired, desired - timedelta(minutes=5), desired + timedelta(minutes=5)):
            if (
                point.date() == at.date()
                and time(9, 20) <= point.time()
                and point <= end
                and point in rows
            ):
                return rows[point]
        return None

    current, previous = near(end), near(reference)
    if current is None or previous is None:
        return False, (), None
    return (
        current[1] >= previous[1] * Decimal("1.15"),
        (previous[0], current[0]),
        current[1] / previous[1] - 1,
    )


class ExpandedModel2State(Model6State):
    condor_selection: CondorSelection | None = None
    risk: RiskState | None = None
    risk_prepared: bool = False
    entry_budget: RiskBudget | None = None
    risk_result: RiskEntry | None = None
    opening_checked: bool = False
    exit_requested: bool = False
    exit_reason: str | None = None
    original_exit_reason: str | None = None
    exit_triggered_at: datetime | None = None
    exit_promoted_at: datetime | None = None
    exit_mark_points: Decimal | None = None
    exit_evidence: tuple[int, ...] = ()
    vix_rise: Decimal | None = None
    vix_evidence: tuple[int, ...] = ()
    vix_emergency_triggered: bool = False


class ExpandedModel2Adapter(Model6Adapter):
    state_schema = STATE_SCHEMA
    state_model: ClassVar[type[Model6State]] = ExpandedModel2State
    policy_version = POLICY_VERSION
    configurations = ("primary_200", "alternative_150")
    shadow_configurations = ("alternative_150",)
    signal_namespace = "stockbot:model2-expanded:"
    # Legacy controls refuse an entry whose risk budget fails; scaled partner adapters only log it.
    enforce_entry_budget = True
    fo_segment = "NSE_FO"
    halt_on_non_open_status = False  # partner policies treat any mid-session non-open as a halt

    def __init__(
        self,
        artifact_hash: str,
        *,
        inheritance_hypothesis: Literal["LEGACY_NIFTY_CONTROLS"],
        fixture_risk: RiskState,
    ) -> None:
        super().__init__(artifact_hash)
        if (
            inheritance_hypothesis != "LEGACY_NIFTY_CONTROLS"
            or fixture_risk.starting_capital != Decimal(500000)
        ):
            raise ValueError(
                "Controlled NIFTY trial requires an explicit legacy-controls hypothesis and fixed five-lakh fixture capital"
            )
        self.fixture_risk = fixture_risk
        self.policy_hash = canonical_hash(
            {
                "version": POLICY_VERSION,
                "D05": "UNRESOLVED",
                "hypothesis": inheritance_hypothesis,
                "fixture_only": True,
                "legacy_specification": approved_specification_digest(),
                "initial_risk": TypeAdapter(RiskState).dump_python(fixture_risk, mode="json"),
                "requirements": "index-options-paper-v1-draft1",
                "minimum_credit": "12",
                "hard_maximum_loss": "12500",
                "trigger_basis": "MID",
                "retry_inputs": "NEXT_COMPLETED_CANDLE",
                "feed_gap_exit": False,
            }
        )
        self.adapter_identity = (
            OptionModel.MODEL2,
            CODE_VERSION,
            f"fixture-{self.policy_hash[:12]}-v1",
        )

    def initialize(self, binding: StrategyBinding) -> State:
        if not binding.fixture_only:
            raise ValueError("D05_EXPANDED_MODEL2_REAL_FEED_INHERITANCE_UNRESOLVED")
        state = ExpandedModel2State.model_validate(super().initialize(binding).read())
        return state.model_copy(update={"risk": self.fixture_risk}).state()

    def entry_gate(
        self, current: Model6State, frame: OptionFrame
    ) -> tuple[Model6State, bool, str | None]:
        if (
            not isinstance(current, ExpandedModel2State)
            or current.risk is None
            or current.scheduled_at is None
        ):
            raise ValueError("Expanded Model 2 requires its pinned risk state")
        risk_state, scheduled = current.risk, current.scheduled_at
        context = frame.execution.read() if frame.execution else {}
        if Decimal(str(context.get("starting_capital", "0"))) != risk_state.starting_capital:
            return current, False, "WAITING_FOR_MATCHING_EXECUTION_ACCOUNT"
        if not current.risk_prepared:
            cycle = WeeklyCycle(
                current.binding.scope.expiry,
                scheduled.astimezone(EXCHANGE_ZONE).date(),
                "READY",
            )
            decision = prepare_cycle(risk_state, cycle)
            current = current.model_copy(update={"risk": decision.state, "risk_prepared": True})
            if not decision.allowed:
                return (
                    current.model_copy(update={"phase": "SKIPPED", "reason": decision.reason}),
                    False,
                    decision.reason,
                )
        return current, True, None

    def make_entry(
        self, current: Model6State, inputs: OptionEntryInputs, master: DailyOptionMaster
    ) -> tuple[Model6State, str | None, BasketRequest | None]:
        selected = select_expanded_model2_nifty(
            master,
            expiry=current.binding.scope.expiry,
            spot=inputs.spot.value,
            vix=inputs.vix.value,
            configuration=current.binding.scope.configuration,
            rules=self.strike_rules,
        )
        updated = current.model_copy(update={"condor_selection": selected})
        if selected.basket is None:
            return (
                updated.model_copy(update={"phase": "SKIPPED", "reason": selected.reason}),
                selected.reason,
                None,
            )
        request = BasketRequest(
            id=uuid5(current.signal_id, f"entry:{current.attempt}"),
            position_id=current.signal_id,
            action=IntentAction.ENTRY,
            basket=selected.basket,
            scheduled_at=current.scheduled_at,
            attempt_number=current.attempt,
            entry_acceptance=EntryAcceptance(
                kind="CREDIT", minimum_credit_points=Decimal(12), maximum_loss_inr=Decimal(12500)
            ),
        )
        return (
            updated.model_copy(update={"phase": "REQUESTED"}),
            "MODEL2_EXPANDED_CONTROLLED_ENTRY_SELECTED",
            request,
        )

    def prepare_state(self, current: Model6State, frame: OptionFrame) -> Model6State:
        if not isinstance(current, ExpandedModel2State) or current.risk is None:
            raise ValueError("Invalid expanded Model 2 risk state")
        risk_state = current.risk
        context = frame.execution.read() if frame.execution else {}
        if context.get("open_position_id") == str(current.signal_id):
            spike, evidence, rise = vix_emergency(frame)
            current = current.model_copy(
                update={
                    "vix_rise": rise,
                    "vix_evidence": evidence,
                    "vix_emergency_triggered": spike,
                }
            )
        if (
            context.get("open_position_id") == str(current.signal_id)
            and current.entry_budget is None
        ):
            if current.condor_selection is None or current.condor_selection.basket is None:
                raise ValueError("Expanded entry has no selected contracts")
            basket = current.condor_selection.basket
            # Widest wing actually used: equals the fixed width unless D03 substituted a wing.
            width = basket_width(basket)
            budget = risk_budget(
                width - Decimal(str(context["entry_credit_points"])),
                basket.legs[0].lot_size,
                risk_state.starting_capital,
            )
            if budget.reason is not None and self.enforce_entry_budget:
                raise ValueError("Expanded entry failed inherited risk validation before commit")
            current = current.model_copy(update={"entry_budget": budget})
        if (
            context.get("last_closed_position_id") == str(current.signal_id)
            and current.risk_result is None
        ):
            risk, result = record_priced_result(
                risk_state,
                datetime.fromisoformat(context["last_closed_at"]),
                Decimal(str(context["last_realized_net"])),
            )
            current = current.model_copy(update={"risk": risk, "risk_result": result})
        return current

    def _left_open_status(self, frame: OptionFrame, at: datetime, trading_day: bool) -> bool:
        """Upstox never sends HALTED: a provider-sent non-open F&O status mid-session is a halt.

        Only statuses the provider actually sent count; normal open/close transitions fall
        outside 09:16-15:24 and an absent or unknown status never exits.
        """
        status = frame.event.payload.get("segment_status", {}).get(self.fo_segment)
        return (
            trading_day
            and status in NON_OPEN_SEGMENT_STATUSES
            and HALT_WINDOW[0] <= at.time() <= HALT_WINDOW[1]
        )

    def manage_position(
        self, current: Model6State, frame: OptionFrame, position: OptionPosition
    ) -> OptionTransition | None:
        if not isinstance(current, ExpandedModel2State):
            raise ValueError("Invalid expanded Model 2 state")
        context, at = (
            frame.execution.read() if frame.execution else {},
            frame.event.available_at.astimezone(EXCHANGE_ZONE),
        )
        expiry, reasons = current.binding.scope.expiry, []
        session = frame.calendar.calendar.session(at.date()) if frame.calendar else None
        halted = (
            frame.event.kind == InputKind.MARKET_STATUS
            and frame.event.origin == InputOrigin.WS_UPDATE
            and (
                frame.event.payload.get("segment_status", {}).get(self.fo_segment) == "HALTED"
                or (
                    self.halt_on_non_open_status
                    and self._left_open_status(frame, at, session is not None)
                )
            )
        )
        if (
            current.vix_emergency_triggered
            or halted
            or getattr(current, "feed_gap_emergency", False)
        ):
            reasons.append("EMERGENCY")
        opened = (
            session is not None
            and session.opens_at is not None
            and session.closes_at is not None
            and session.opens_at <= at.time() < session.closes_at
        )
        if opened and at.date() == expiry and at.time() >= time(14, 30):
            reasons.append("TIME")
        mark = None
        was_opening_checked = current.opening_checked
        if (
            context.get("mark_ready") is True
            and context.get("mark_sequence") == frame.event.sequence
        ):
            mark, credit = (
                Decimal(str(context["closing_mid_points"])),
                Decimal(str(context["entry_credit_points"])),
            )
            if not mark.is_finite() or not credit.is_finite() or credit <= 0:
                raise ValueError("Expanded exit requires finite fresh midpoint/entry prices")
            opening = at.date() == expiry and time(9, 15) <= at.time() < time(9, 20)
            if opening and not current.opening_checked:
                current = current.model_copy(update={"opening_checked": True})
                if mark >= credit * 2:
                    reasons.append("STOP_GAP")
            elif mark >= credit * 2:
                reasons.append("STOP")
            if not opening and mark <= credit / 2:
                reasons.append("TARGET")
        chosen = choose_exit_reason(
            tuple(reasons + ([current.exit_reason] if current.exit_reason else []))
        )
        if chosen is None:
            if current.opening_checked and not was_opening_checked:
                updated = current.model_copy(update={"phase": "HOLDING"})
                return OptionTransition(
                    state_json=updated.state().body, reasons=("MODEL2_OPENING_STOP_CLEAR",)
                )
            return None
        if current.exit_requested:
            if chosen == current.exit_reason:
                return OptionTransition(state_json=current.state().body)
            promoted = current.model_copy(
                update={
                    "exit_reason": chosen,
                    "exit_promoted_at": frame.event.available_at,
                    "exit_mark_points": mark,
                    "exit_evidence": tuple(context.get("mark_evidence", ())),
                }
            )
            return OptionTransition(
                state_json=promoted.state().body, reasons=("MODEL2_EXIT_REASON_PROMOTED",)
            )
        updated = current.model_copy(
            update={
                "phase": "HOLDING",
                "exit_requested": True,
                "exit_reason": chosen,
                "original_exit_reason": chosen,
                "exit_triggered_at": frame.event.available_at,
                "exit_mark_points": mark,
                "exit_evidence": tuple(context.get("mark_evidence", ())),
            }
        )
        request = BasketRequest(
            id=uuid5(current.signal_id, "exit"),
            position_id=position.id,
            action=IntentAction.EXIT,
            basket=position.basket,
            scheduled_at=frame.event.available_at,
        )
        return OptionTransition(
            state_json=updated.state().body, reasons=(f"MODEL2_{chosen}_LATCHED",), request=request
        )


# Upstox MarketStatus values other than NORMAL_OPEN; a halt is one of them mid-session.
NON_OPEN_SEGMENT_STATUSES = frozenset(
    {"PRE_OPEN_START", "PRE_OPEN_END", "NORMAL_CLOSE", "CLOSING_START", "CLOSING_END"}
)
HALT_WINDOW = (time(9, 16), time(15, 24))
PARTNER_POLICY_VERSION = "model2-expanded-nifty-controlled-v1-partner-2026-12-05"
PARTNER_STATE_SCHEMA = "stockbot.model2-expanded-nifty-state.v2"
PARTNER_ADAPTER_IDENTITY = (OptionModel.MODEL2, CODE_VERSION, "partner-2026-12-05-v1")
PARTNER_POLICY_HASH = canonical_hash(
    {
        "version": PARTNER_POLICY_VERSION,
        "decisions": {"D01": "MID_TRIGGER_BIDASK_SHADOW", "D05": "NIFTY_ENFORCED"},
        "source": "partner-review/2026-12-05-expanded-paper-decisions-D01-D06",
        "legacy_specification": approved_specification_digest(),
        "requirements": "index-options-paper-v1-draft1",
        "starting_capital": "500000",
        "minimum_credit": "12",
        "hard_maximum_loss": "12500",
        "daily_loss_inr": "7500",
        "monthly_loss_inr": "20000",
        "streak": "3_LOSSES_SKIP_2_CYCLES_AUTO_RESUME",
        "risk_scope": "PER_MODEL_PER_INDEX",
        "strike_rules": STRIKE_RULES_PARTNER_2026_12_05,
        "trigger_basis": "MID",
        "evaluate_only_when_all_legs_two_sided": True,
        "shadow": STOP_SHADOW_TAG,
        "vix_emergency": "RISE_15_PERCENT_VS_30_MINUTES_EARLIER_SAME_SESSION_VIX_GAP_LOGGED",
        "retry_inputs": "NEXT_COMPLETED_CANDLE",
        "feed_gap_exit": True,
        "feed_gap_minutes": 10,
        "feed_gap_counts": "MARKET_HOURS_ONLY",
        "market_halt": "MID_SESSION_NON_OPEN_FO_STATUS_0916_1524",
        "resume_alert": "LOSS_STREAK_RESUMED",
        "late_settlement_booking": "CLAMPED_TO_EXPIRY_SESSION",
    }
)
# A missing completed bar is a VIX_GAP only after the provider had time to deliver it.
VIX_GAP_GRACE = timedelta(minutes=3)


class ExpandedModel2PartnerState(ExpandedModel2State):
    feed_gap_emergency: bool = False
    feed_gap_handled_sequence: int | None = None
    vix_gap_window: datetime | None = None
    vix_gap_logged: datetime | None = None
    stop_shadow: StopShadow = StopShadow()
    pause_ended: bool = False  # the previous cycle consumed the last paused cycle
    pause_resumed: bool = False  # LOSS_STREAK_RESUMED was raised for this cycle


class ExpandedModel2PartnerAdapter(ExpandedModel2Adapter):
    """Partner-approved NIFTY expanded Model 2 (D01 mid stop, D05 limits and exits)."""

    adapter_identity = PARTNER_ADAPTER_IDENTITY
    state_schema = PARTNER_STATE_SCHEMA
    state_model: ClassVar[type[Model6State]] = ExpandedModel2PartnerState
    policy_version = PARTNER_POLICY_VERSION
    policy_hash = PARTNER_POLICY_HASH
    strike_rules = STRIKE_RULES_PARTNER_2026_12_05
    current_policy = True
    halt_on_non_open_status = True

    def __init__(self, artifact_hash: str) -> None:
        Model6Adapter.__init__(self, artifact_hash)

    def initialize(self, binding: StrategyBinding) -> State:
        return Model6Adapter.initialize(self, binding)

    def entry_gate(
        self, current: Model6State, frame: OptionFrame
    ) -> tuple[Model6State, bool, str | None]:
        return risk_gate(current, frame)

    def prepare_state(self, current: Model6State, frame: OptionFrame) -> Model6State:
        if not isinstance(current, ExpandedModel2PartnerState):
            raise ValueError("Invalid expanded Model 2 state")
        if current.risk is None:
            return current  # No entry has passed the risk gate yet.
        context = frame.execution.read() if frame.execution else {}
        held = context.get("open_position_id") == str(current.signal_id)
        # Book a closed result first, clamped to the expiry session if settled late.
        current = record_risk_result(current, context)
        current = super().prepare_state(current, frame)
        assert isinstance(current, ExpandedModel2PartnerState)
        if held:
            due = feed_gap_due(
                context,
                current.feed_gap_handled_sequence,
                calendar_session_hours(frame.calendar),
            )
            if due is not None:
                current = current.model_copy(
                    update={"feed_gap_emergency": True, "feed_gap_handled_sequence": due}
                )
            current = self._vix_gap(current, frame)
        return current

    @staticmethod
    def _vix_gap(
        current: ExpandedModel2PartnerState, frame: OptionFrame
    ) -> ExpandedModel2PartnerState:
        at = frame.event.available_at.astimezone(EXCHANGE_ZONE)
        end = at.replace(minute=at.minute // 5 * 5, second=0, microsecond=0)
        if (
            current.vix_rise is not None
            or frame.market is None
            or (end - timedelta(minutes=30)).time() < time(9, 20)
            or at - end < VIX_GAP_GRACE
            or current.vix_gap_window == end
        ):
            return current
        return current.model_copy(update={"vix_gap_window": end})

    def reduce(
        self, state: State, frame: OptionFrame, position: OptionPosition | None
    ) -> OptionTransition:
        return with_resume_alert(state, super().reduce(state, frame, position), self.state_model)

    def manage_position(
        self, current: Model6State, frame: OptionFrame, position: OptionPosition
    ) -> OptionTransition | None:
        if not isinstance(current, ExpandedModel2PartnerState):
            raise ValueError("Invalid expanded Model 2 state")
        context = frame.execution.read() if frame.execution else {}
        reading = stop_reading(context, frame.event.sequence)
        reasons: tuple[str, ...] = ()
        pre = current
        if current.vix_gap_window != current.vix_gap_logged:
            pre = current.model_copy(update={"vix_gap_logged": current.vix_gap_window})
            reasons = ("VIX_GAP",)
        if reading is not None and not current.exit_requested:
            shadow, first = observe_shadow(
                current.stop_shadow,
                reading,
                sequence=frame.event.sequence,
                at=frame.event.available_at,
            )
            pre = pre.model_copy(update={"stop_shadow": shadow})
            reasons = (*reasons, STOP_SHADOW_TAG) if first else reasons
        result = super().manage_position(pre, frame, position)
        if result is None:
            if pre is current:
                return None
            return OptionTransition(state_json=pre.state().body, reasons=reasons)
        return result.model_copy(update={"reasons": (*reasons, *result.reasons)[:16]})


def expanded_model2_input_deadline(state: State) -> datetime | None:
    if state.schema == PARTNER_STATE_SCHEMA:
        saved: ExpandedModel2State = ExpandedModel2PartnerState.model_validate(state.read())
    elif state.schema == STATE_SCHEMA:
        saved = ExpandedModel2State.model_validate(state.read())
    else:
        return None
    return (
        saved.scheduled_at + timedelta(seconds=60)
        if saved.phase in {"INPUTS", "RETRY"} and saved.scheduled_at
        else None
    )
