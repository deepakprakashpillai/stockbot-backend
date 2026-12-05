"""NIFTY expiry-day Models 4/5; unresolved Model 4 policies stay fixture-only."""

from datetime import date, datetime, time, timedelta
from decimal import ROUND_FLOOR, Decimal, localcontext
from typing import ClassVar, Literal, Self
from uuid import uuid5

from pydantic import Field, model_validator

from app.domain.live.algorithm import IntentAction, State
from app.domain.live.model6 import Model6Adapter, Model6State
from app.domain.live.option_contracts import DailyOptionMaster, ListedOption
from app.domain.live.option_inputs import OptionEntryInputs, normalized_opening_gap
from app.domain.live.option_marks import STOP_SHADOW_TAG, StopShadow, observe_shadow, stop_reading
from app.domain.live.option_strategy import (
    BasketRequest,
    EntryAcceptance,
    FrozenModel,
    OptionBasket,
    OptionFrame,
    OptionIndex,
    OptionModel,
    OptionPosition,
    OptionTransition,
    StrategyBinding,
)
from app.domain.live.partner_risk import record_risk_result, risk_gate, with_resume_alert
from app.domain.live.strike_rules import (
    STRIKE_RULES_PARTNER_2026_12_05,
    StrikeChoice,
    StrikeRules,
    StrikeSubEvidence,
    StrikeSubMixin,
    require_strike_rules,
    round_short_strike,
    strike_sub_evidence,
    substitute_short,
    substitute_wing,
)
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE
from app.domain.model2.risk import RiskEntry, RiskState


class CondorSelection(StrikeSubMixin):
    one_day_move: Decimal
    raw_call: Decimal
    raw_put: Decimal
    computed_call: Decimal | None = None
    computed_put: Decimal | None = None
    basket: OptionBasket | None = None
    reason: str | None = None
    substituted_shorts: bool = False


def _rounded(value: Decimal) -> Decimal | None:
    lower = (value / 50).to_integral_value(rounding=ROUND_FLOOR) * 50
    if value - lower == 25:
        return None
    return lower if value - lower < 25 else lower + 50


def _nearest(
    master: DailyOptionMaster, expiry: date, target: Decimal, kind: str
) -> ListedOption | None:
    rows = tuple(
        row for row in master.contracts if row.expiry == expiry and row.option_type == kind
    )
    if not rows:
        return None
    distance = min(abs(row.strike - target) for row in rows)
    nearest = tuple(row for row in rows if abs(row.strike - target) == distance)
    return nearest[0] if len(nearest) == 1 else None


NIFTY_STRIKE_STEP = Decimal(50)


def select_condor_partner(
    master: DailyOptionMaster,
    expiry: date,
    result: CondorSelection,
    call_target: Decimal,
    put_target: Decimal,
    width: Decimal,
    *,
    step: Decimal = NIFTY_STRIKE_STEP,
) -> CondorSelection:
    """Partner D03 for a condor: nearest-listed short, wider-only wing, 2-step guard."""
    evidence: list[StrikeSubEvidence] = []

    def strikes(kind: str) -> tuple[Decimal, ...]:
        return tuple(
            row.strike
            for row in master.contracts
            if row.expiry == expiry and row.option_type == kind
        )

    def note(leg: str, choice: StrikeChoice) -> None:
        item = strike_sub_evidence(leg, choice)
        if item is not None:
            evidence.append(item)

    def fail(reason: str) -> CondorSelection:
        return result.model_copy(update={"reason": reason, "strike_subs": tuple(evidence)})

    if put_target <= 0:
        return fail("SKIP_STRIKE")
    calls, puts = strikes("CE"), strikes("PE")
    put_choice = substitute_short(puts, put_target, side="PUT", step=step)
    note("SHORT_PUT", put_choice)
    if put_choice.reason is not None or put_choice.used is None:
        return fail(put_choice.reason or "SKIP_STRIKE")
    put_wing = substitute_wing(
        puts, put_choice.used - width, short=put_choice.used, side="PUT", step=step
    )
    note("WING_PUT", put_wing)
    if put_wing.reason is not None or put_wing.used is None:
        return fail(put_wing.reason or "SKIP_STRIKE")
    call_choice = substitute_short(calls, call_target, side="CALL", step=step)
    note("SHORT_CALL", call_choice)
    if call_choice.reason is not None or call_choice.used is None:
        return fail(call_choice.reason or "SKIP_STRIKE")
    call_wing = substitute_wing(
        calls, call_choice.used + width, short=call_choice.used, side="CALL", step=step
    )
    note("WING_CALL", call_wing)
    if call_wing.reason is not None or call_wing.used is None:
        return fail(call_wing.reason or "SKIP_STRIKE")
    if put_choice.used > call_choice.used:
        return fail("INVALID_PROTECTIVE_STRUCTURE")
    rows = (
        master.exact(expiry, call_choice.used, "CE"),
        master.exact(expiry, call_wing.used, "CE"),
        master.exact(expiry, put_choice.used, "PE"),
        master.exact(expiry, put_wing.used, "PE"),
    )
    if any(row is None for row in rows):
        return fail("SKIP_STRIKE")
    call, call_w, put, put_w = rows
    assert call and call_w and put and put_w
    return result.model_copy(
        update={
            "basket": OptionBasket(
                legs=(call.leg("SELL"), call_w.leg("BUY"), put.leg("SELL"), put_w.leg("BUY"))
            ),
            "substituted_shorts": call_choice.substituted or put_choice.substituted,
            "strike_subs": tuple(evidence),
        }
    )


def select_expiry_condor(
    master: DailyOptionMaster,
    *,
    expiry: date,
    spot: Decimal,
    vix: Decimal,
    model: OptionModel,
    configuration: str,
    rules: StrikeRules | None = None,
) -> CondorSelection:
    """``rules=STRIKE_RULES_PARTNER_2026_12_05`` opts into partner decision D03."""
    partner = require_strike_rules(rules)
    configurations = {
        OptionModel.MODEL4: {
            "primary_150": ("0.5", "0.5", 150),
            "wing_200": ("0.5", "0.5", 200),
            "held_to_settlement_counterfactual": ("0.5", "0.5", 150),
        },
        OptionModel.MODEL5: {
            "5A-v0.2": ("1", "1", 500),
            "5A-original": ("1", "1", 500),
            "5A-alt": ("1.25", "1", 500),
        },
    }
    if (
        master.index != OptionIndex.NIFTY
        or master.session_date != expiry
        or model not in configurations
        or configuration not in configurations[model]
        or any(not value.is_finite() or value <= 0 for value in (spot, vix))
    ):
        raise ValueError("Condor requires its fixed NIFTY configuration on actual expiry day")
    call_sd, put_sd, width = configurations[model][configuration]
    with localcontext() as context:
        context.prec = 34
        move = spot * vix / 100 / Decimal(252).sqrt()
        raw_call, raw_put = spot + Decimal(call_sd) * move, spot - Decimal(put_sd) * move
        call_target, put_target = _rounded(raw_call), _rounded(raw_put)
        if partner:
            call_target = round_short_strike(raw_call, NIFTY_STRIKE_STEP, side="CALL")
            put_target = round_short_strike(raw_put, NIFTY_STRIKE_STEP, side="PUT")
    result = CondorSelection(
        one_day_move=move,
        raw_call=raw_call,
        raw_put=raw_put,
        computed_call=call_target,
        computed_put=put_target,
    )
    if partner:
        assert call_target is not None and put_target is not None
        return select_condor_partner(
            master, expiry, result, call_target, put_target, Decimal(width)
        )
    if call_target is None or put_target is None:
        return result.model_copy(update={"reason": "AMBIGUOUS_SHORT_STRIKE_TIE"})
    if put_target <= 0:
        return result.model_copy(update={"reason": "SKIP_STRIKE"})
    call, put = (
        _nearest(master, expiry, call_target, "CE"),
        _nearest(master, expiry, put_target, "PE"),
    )
    if call is None or put is None:
        return result.model_copy(update={"reason": "MISSING_OR_AMBIGUOUS_SHORT_CONTRACT"})
    call_wing = master.exact(expiry, call.strike + width, "CE")
    put_wing = master.exact(expiry, put.strike - width, "PE")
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


class OpeningGapReference(FrozenModel):
    schema_version: Literal["stockbot.verified-opening-reference.v1"]
    index: OptionIndex
    session_date: date
    previous_session: date
    previous_close: Decimal = Field(gt=0, allow_inf_nan=False)
    opening_spot: Decimal = Field(gt=0, allow_inf_nan=False)
    opening_vix: Decimal = Field(gt=0, allow_inf_nan=False)
    opening_at: datetime
    available_at: datetime
    verified_official_close: bool = Field(strict=True)
    official_close_source: str = Field(min_length=1, max_length=500)
    official_close_evidence_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    opening_source: str = Field(min_length=1, max_length=500)
    opening_evidence_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    fixture_only: bool = Field(strict=True)

    @model_validator(mode="after")
    def causal_open(self) -> Self:
        if (
            self.opening_at.utcoffset() is None
            or self.available_at.utcoffset() is None
            or self.available_at < self.opening_at
            or self.previous_session >= self.session_date
            or self.opening_at.astimezone(EXCHANGE_ZONE).date() != self.session_date
            or self.opening_at.astimezone(EXCHANGE_ZONE).time() != time(9, 15)
            or self.verified_official_close is not True
        ):
            raise ValueError("Opening reference requires the dated 09:15 opening boundary")
        return self


class Model5State(Model6State):
    condor_selection: CondorSelection | None = None
    opening_reference: OpeningGapReference | None = None
    opening_gap: Decimal | None = None


def preserve_opening_reference(
    previous: OpeningGapReference | None, incoming: OpeningGapReference
) -> OpeningGapReference:
    if previous is None:
        return incoming
    identity = (
        "index",
        "session_date",
        "previous_session",
        "previous_close",
        "opening_spot",
        "opening_vix",
        "opening_at",
        "fixture_only",
        "official_close_evidence_hash",
        "official_close_source",
    )
    if any(getattr(previous, field) != getattr(incoming, field) for field in identity):
        raise ValueError("Conflicting immutable opening references")
    # A new capture may re-observe identical historical opens. Keep the original
    # first-availability and journal provenance instead of rewriting the decision.
    return previous


MODEL5_CODE = "model5-nifty-paper-v1"
MODEL5_SCHEMA = "stockbot.model5-nifty-state.v1"
MODEL5_POLICY_VERSION = "model5-nifty-paper-v1-draft1"
MODEL5_POLICY_HASH = canonical_hash(
    {
        "version": MODEL5_POLICY_VERSION,
        "requirements": "index-options-paper-v1-draft1",
        "primary": "5A-v0.2",
        "shadows": ["5A-original", "5A-alt"],
        "wing": 500,
        "flat_gap_abs_below": "0.2",
        "minimum_credit": "10",
        "rupee_limit": None,
        "exit": "OFFICIAL_SETTLEMENT_ONLY",
        "5B": "DROPPED",
        "holdout": "FAILED_KEPT_BY_OWNER",
    }
)


class Model5Adapter(Model6Adapter):
    adapter_identity = (OptionModel.MODEL5, MODEL5_CODE, "1")
    state_schema = MODEL5_SCHEMA
    state_model: ClassVar[type[Model6State]] = Model5State
    policy_version = MODEL5_POLICY_VERSION
    policy_hash = MODEL5_POLICY_HASH
    configurations = ("5A-v0.2", "5A-original", "5A-alt")
    shadow_configurations = ("5A-original", "5A-alt")
    signal_namespace = "stockbot:model5:"

    def prepare_state(self, current: Model6State, frame: OptionFrame) -> Model6State:
        if not isinstance(current, Model5State):
            raise ValueError("Invalid Model 5 state")
        if current.phase in {"HOLDING", "AWAITING_SETTLEMENT", "SKIPPED", "CLOSED"}:
            return current
        if current.binding.scope.configuration != "5A-v0.2":
            return current  # Opening evidence is not an entry dependency for comparison shadows.
        raw = frame.market.read().get("opening_reference") if frame.market else None
        if raw is None:
            return current
        reference = OpeningGapReference.model_validate(raw)
        scope, cut = current.binding.scope, frame.event
        if (
            reference.index != scope.index
            or reference.session_date != scope.expiry
            or reference.available_at > cut.available_at
            or reference.fixture_only != current.binding.fixture_only
            or frame.calendar is None
            or frame.calendar.calendar.previous_session(scope.expiry).session_date
            != reference.previous_session
        ):
            raise ValueError("Opening evidence is future, unverified or belongs to another session")
        reference = preserve_opening_reference(current.opening_reference, reference)
        gap = normalized_opening_gap(
            reference.opening_spot,
            reference.previous_close,
            reference.opening_vix,
            volatility_ratio=Decimal(1),
        )
        return current.model_copy(update={"opening_reference": reference, "opening_gap": gap})

    def entry_gate(
        self, current: Model6State, frame: OptionFrame
    ) -> tuple[Model6State, bool, str | None]:
        if not isinstance(current, Model5State):
            raise ValueError("Invalid Model 5 state")
        if current.binding.scope.configuration != "5A-v0.2":
            return current, True, None
        if current.opening_gap is None:
            reason = "WAITING_FOR_VERIFIED_OPENING_REFERENCE"
            return (
                current.model_copy(update={"reason": reason}),
                False,
                reason if current.reason != reason else None,
            )
        if abs(current.opening_gap) < Decimal("0.2"):
            return (
                current.model_copy(update={"phase": "SKIPPED", "reason": "SKIP_FLAT"}),
                False,
                "SKIP_FLAT",
            )
        return current, True, None

    def make_entry(
        self, current: Model6State, inputs: OptionEntryInputs, master: DailyOptionMaster
    ) -> tuple[Model6State, str | None, BasketRequest | None]:
        selected = select_expiry_condor(
            master,
            expiry=current.binding.scope.expiry,
            spot=inputs.spot.value,
            vix=inputs.vix.value,
            model=OptionModel.MODEL5,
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
            entry_acceptance=EntryAcceptance(kind="CREDIT", minimum_credit_points=Decimal(10)),
        )
        return updated.model_copy(update={"phase": "REQUESTED"}), "MODEL5_ENTRY_SELECTED", request


MODEL5_PARTNER_POLICY_VERSION = "model5-nifty-paper-v1-partner-2026-12-05"
MODEL5_PARTNER_ADAPTER = (OptionModel.MODEL5, MODEL5_CODE, "partner-2026-12-05-v1")
MODEL5_PARTNER_POLICY_HASH = canonical_hash(
    {
        "base_policy": MODEL5_POLICY_HASH,
        "version": MODEL5_PARTNER_POLICY_VERSION,
        "decisions": {"D03": "ROUND_AWAY_FROM_SPOT_AND_SUBSTITUTE_UNLISTED"},
        "source": "partner-review/2026-12-05-expanded-paper-decisions-D01-D06",
        "strike_rules": STRIKE_RULES_PARTNER_2026_12_05,
        "strike_substitution_log": "STRIKE_SUB",
    }
)


class Model5PartnerAdapter(Model5Adapter):
    """NIFTY Model 5 under partner decision D03; the earlier adapter stays registered for replay."""

    adapter_identity = MODEL5_PARTNER_ADAPTER
    policy_version = MODEL5_PARTNER_POLICY_VERSION
    policy_hash = MODEL5_PARTNER_POLICY_HASH
    strike_rules = STRIKE_RULES_PARTNER_2026_12_05
    current_policy = True


class Model4State(Model6State):
    condor_selection: CondorSelection | None = None
    stop_requested: bool = False
    stop_triggered_at: datetime | None = None
    stop_trigger_sequence: int | None = None
    stop_mark_points: Decimal | None = None
    stop_evidence: tuple[int, ...] = ()


MODEL4_CODE = "model4-nifty-paper-v1"
MODEL4_SCHEMA = "stockbot.model4-nifty-state.v1"
MODEL4_POLICY_VERSION = "model4-nifty-controlled-v1-draft1"


class Model4Adapter(Model6Adapter):
    state_schema = MODEL4_SCHEMA
    state_model: ClassVar[type[Model6State]] = Model4State
    policy_version = MODEL4_POLICY_VERSION
    configurations = ("primary_150", "wing_200", "held_to_settlement_counterfactual")
    shadow_configurations = ("wing_200", "held_to_settlement_counterfactual")
    signal_namespace = "stockbot:model4:"

    def __init__(
        self,
        artifact_hash: str,
        *,
        stop_basis: Literal["MID", "EXECUTABLE"],
        fixture_maximum_loss: Decimal,
    ) -> None:
        super().__init__(artifact_hash)
        if (
            stop_basis not in {"MID", "EXECUTABLE"}
            or not fixture_maximum_loss.is_finite()
            or fixture_maximum_loss <= 0
        ):
            raise ValueError("Controlled Model 4 needs explicit hypothetical stop/risk choices")
        self.stop_basis, self.fixture_maximum_loss = stop_basis, fixture_maximum_loss
        self.adapter_identity = (
            OptionModel.MODEL4,
            MODEL4_CODE,
            f"fixture-{stop_basis.lower()}-{canonical_hash(str(fixture_maximum_loss))[:8]}-v1",
        )
        self.policy_hash = canonical_hash(
            {
                "version": MODEL4_POLICY_VERSION,
                "fixture_only": True,
                "stop_basis_hypothesis": stop_basis,
                "maximum_loss_hypothesis": str(fixture_maximum_loss),
                "minimum_credit": "14",
                "D01": "UNRESOLVED",
                "D04": "UNRESOLVED",
            }
        )

    def initialize(self, binding: StrategyBinding) -> State:
        if not binding.fixture_only:
            raise ValueError("D01_D04_MODEL4_REAL_FEED_POLICY_UNRESOLVED")
        return super().initialize(binding)

    def make_entry(
        self, current: Model6State, inputs: OptionEntryInputs, master: DailyOptionMaster
    ) -> tuple[Model6State, str | None, BasketRequest | None]:
        selected = select_expiry_condor(
            master,
            expiry=current.binding.scope.expiry,
            spot=inputs.spot.value,
            vix=inputs.vix.value,
            model=OptionModel.MODEL4,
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
                kind="CREDIT",
                minimum_credit_points=Decimal(14),
                maximum_loss_inr=self.fixture_maximum_loss,
            ),
        )
        return (
            updated.model_copy(update={"phase": "REQUESTED"}),
            "MODEL4_CONTROLLED_ENTRY_SELECTED",
            request,
        )

    def manage_position(
        self, current: Model6State, frame: OptionFrame, position: OptionPosition
    ) -> OptionTransition | None:
        if not isinstance(current, Model4State):
            raise ValueError("Invalid Model 4 state")
        if current.binding.scope.configuration == "held_to_settlement_counterfactual":
            return None
        context = frame.execution.read() if frame.execution else {}
        if current.stop_requested or context.get("pending_request_id"):
            return OptionTransition(state_json=current.state().body)
        if (
            context.get("mark_ready") is not True
            or context.get("mark_sequence") != frame.event.sequence
        ):
            return None
        credit = Decimal(str(context["entry_credit_points"]))
        closing = Decimal(
            str(
                context[
                    "closing_mid_points"
                    if self.stop_basis == "MID"
                    else "closing_executable_points"
                ]
            )
        )
        if not credit.is_finite() or credit <= 0 or not closing.is_finite():
            raise ValueError("Model 4 stop requires finite qualified basket prices")
        if closing < credit * 2:
            return None
        updated = current.model_copy(
            update={
                "phase": "HOLDING",
                "stop_requested": True,
                "stop_triggered_at": frame.event.available_at,
                "stop_trigger_sequence": frame.event.sequence,
                "stop_mark_points": closing,
                "stop_evidence": tuple(context["mark_evidence"]),
            }
        )
        request = BasketRequest(
            id=uuid5(current.signal_id, "stop-exit"),
            position_id=position.id,
            action=IntentAction.EXIT,
            basket=position.basket,
            scheduled_at=frame.event.available_at,
        )
        return OptionTransition(
            state_json=updated.state().body, reasons=("MODEL4_STOP_LATCHED",), request=request
        )


MODEL4_PARTNER_POLICY_VERSION = "model4-nifty-controlled-v1-partner-2026-12-05"
MODEL4_PARTNER_SCHEMA = "stockbot.model4-nifty-state.v2"
MODEL4_PARTNER_ADAPTER = (OptionModel.MODEL4, MODEL4_CODE, "partner-2026-12-05-v1")
MODEL4_PARTNER_POLICY_HASH = canonical_hash(
    {
        "version": MODEL4_PARTNER_POLICY_VERSION,
        "decisions": {"D01": "MID_TRIGGER_BIDASK_SHADOW", "D04": "NIFTY_ENFORCED"},
        "source": "partner-review/2026-12-05-expanded-paper-decisions-D01-D06",
        "lots": 1,
        "strike_rules": STRIKE_RULES_PARTNER_2026_12_05,
        "minimum_credit": "14",
        "stop": {
            "multiple": "2",
            "trigger_basis": "MID",
            "evaluate_only_when_all_legs_two_sided": True,
            "exit_fill": "SHORTS_AT_ASK_WINGS_AT_BID",
            "shadow": STOP_SHADOW_TAG,
        },
        "profit_target": None,
        "exit": "STOP_OR_OFFICIAL_SETTLEMENT",
        "risk": {
            "scope": "PER_MODEL_PER_INDEX",
            "starting_capital": "500000",
            "maximum_loss_inr": "12500",
            "daily_loss_inr": "7500",
            "monthly_loss_inr": "20000",
            "streak": "3_LOSSES_SKIP_2_CYCLES_AUTO_RESUME",
            "zero_result_is_loss": False,
        },
        "model2_open_rule": "DROPPED_LOG_OVERLAP_M2",
        "resume_alert": "LOSS_STREAK_RESUMED",
        "late_settlement_booking": "CLAMPED_TO_EXPIRY_SESSION",
    }
)


class Model4PartnerState(Model4State):
    risk: RiskState | None = None
    risk_prepared: bool = False
    risk_result: RiskEntry | None = None
    stop_shadow: StopShadow = StopShadow()
    overlap_m2: tuple[str, ...] = ()
    pause_ended: bool = False  # the previous cycle consumed the last paused cycle
    pause_resumed: bool = False  # LOSS_STREAK_RESUMED was raised for this cycle


class Model4PartnerAdapter(Model4Adapter):
    """Partner-approved NIFTY Model 4 (D01 mid stop, D04 limits); real feed allowed."""

    adapter_identity = MODEL4_PARTNER_ADAPTER
    state_schema = MODEL4_PARTNER_SCHEMA
    state_model: ClassVar[type[Model6State]] = Model4PartnerState
    policy_version = MODEL4_PARTNER_POLICY_VERSION
    policy_hash = MODEL4_PARTNER_POLICY_HASH
    fixture_maximum_loss = Decimal(12500)
    strike_rules = STRIKE_RULES_PARTNER_2026_12_05
    current_policy = True

    def __init__(self, artifact_hash: str) -> None:
        Model6Adapter.__init__(self, artifact_hash)

    def initialize(self, binding: StrategyBinding) -> State:
        return Model6Adapter.initialize(self, binding)

    def entry_gate(
        self, current: Model6State, frame: OptionFrame
    ) -> tuple[Model6State, bool, str | None]:
        return risk_gate(current, frame)

    def prepare_state(self, current: Model6State, frame: OptionFrame) -> Model6State:
        context = frame.execution.read() if frame.execution else {}
        return record_risk_result(current, context)

    def reduce(
        self, state: State, frame: OptionFrame, position: OptionPosition | None
    ) -> OptionTransition:
        result = self._reduce_with_overlap(state, frame, position)
        return with_resume_alert(state, result, self.state_model)

    def _reduce_with_overlap(
        self, state: State, frame: OptionFrame, position: OptionPosition | None
    ) -> OptionTransition:
        result = super().reduce(state, frame, position)
        context = frame.execution.read() if frame.execution else {}
        overlap = tuple(str(item) for item in context.get("overlap_m2_session_ids") or ())
        if result.request is None or result.request.action != IntentAction.ENTRY or not overlap:
            return result
        # D04: Model 2 may be open; log the overlap instead of refusing the entry.
        marked = self.state_model.model_validate_json(result.state_json).model_copy(
            update={"overlap_m2": overlap}
        )
        return result.model_copy(
            update={
                "state_json": marked.state().body,
                "reasons": (*result.reasons, "OVERLAP_M2")[:16],
            }
        )

    def manage_position(
        self, current: Model6State, frame: OptionFrame, position: OptionPosition
    ) -> OptionTransition | None:
        if not isinstance(current, Model4PartnerState):
            raise ValueError("Invalid Model 4 state")
        if current.binding.scope.configuration == "held_to_settlement_counterfactual":
            return None
        context = frame.execution.read() if frame.execution else {}
        if current.stop_requested or context.get("pending_request_id"):
            return OptionTransition(state_json=current.state().body)
        reading = stop_reading(context, frame.event.sequence)
        if reading is None:  # no fresh two-sided mark: skip, a missing quote never fires
            return None
        shadow, first = observe_shadow(
            current.stop_shadow,
            reading,
            sequence=frame.event.sequence,
            at=frame.event.available_at,
        )
        updated = current.model_copy(update={"stop_shadow": shadow})
        reasons = (STOP_SHADOW_TAG,) if first else ()
        if not reading.fires_on_mid:
            return OptionTransition(state_json=updated.state().body, reasons=reasons)
        updated = updated.model_copy(
            update={
                "phase": "HOLDING",
                "stop_requested": True,
                "stop_triggered_at": frame.event.available_at,
                "stop_trigger_sequence": frame.event.sequence,
                "stop_mark_points": reading.mid_points,
                "stop_evidence": reading.evidence,
            }
        )
        request = BasketRequest(
            id=uuid5(current.signal_id, "stop-exit"),
            position_id=position.id,
            action=IntentAction.EXIT,
            basket=position.basket,
            scheduled_at=frame.event.available_at,
        )
        return OptionTransition(
            state_json=updated.state().body,
            reasons=(*reasons, "MODEL4_STOP_LATCHED"),
            request=request,
        )


def condor_input_deadline(state: State) -> datetime | None:
    if state.schema == MODEL4_SCHEMA:
        saved: Model6State = Model4State.model_validate(state.read())
    elif state.schema == MODEL4_PARTNER_SCHEMA:
        saved = Model4PartnerState.model_validate(state.read())
    elif state.schema == MODEL5_SCHEMA:
        saved = Model5State.model_validate(state.read())
    else:
        return None
    return (
        saved.scheduled_at + timedelta(seconds=60)
        if saved.phase in {"INPUTS", "RETRY"} and saved.scheduled_at is not None
        else None
    )
