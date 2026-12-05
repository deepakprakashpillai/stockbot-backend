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
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE


class CondorSelection(FrozenModel):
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


def select_expiry_condor(
    master: DailyOptionMaster,
    *,
    expiry: date,
    spot: Decimal,
    vix: Decimal,
    model: OptionModel,
    configuration: str,
) -> CondorSelection:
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
    result = CondorSelection(
        one_day_move=move,
        raw_call=raw_call,
        raw_put=raw_put,
        computed_call=call_target,
        computed_put=put_target,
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


def condor_input_deadline(state: State) -> datetime | None:
    if state.schema == MODEL4_SCHEMA:
        saved: Model6State = Model4State.model_validate(state.read())
    elif state.schema == MODEL5_SCHEMA:
        saved = Model5State.model_validate(state.read())
    else:
        return None
    return (
        saved.scheduled_at + timedelta(seconds=60)
        if saved.phase in {"INPUTS", "RETRY"} and saved.scheduled_at is not None
        else None
    )
