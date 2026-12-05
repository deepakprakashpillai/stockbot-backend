"""NIFTY Model 6 paper rules and reducer; no provider, database or order calls."""

from datetime import date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal, localcontext
from typing import ClassVar, Literal, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import Field

from app.domain.live.algorithm import IntentAction, State
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.option_contracts import DailyOptionMaster
from app.domain.live.option_inputs import OptionEntryInputs, select_option_entry_inputs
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
from app.domain.live.strike_rules import (
    STRIKE_RULES_PARTNER_2026_12_05,
    StrikeRules,
    StrikeSubMixin,
    require_strike_rules,
    round_short_strike,
    strike_sub_evidence,
    substitute_short,
    substitute_wing,
)
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE

CODE_VERSION = "model6-nifty-paper-v1"
ADAPTER_VERSION = "1"
STATE_SCHEMA = "stockbot.model6-nifty-state.v1"
POLICY_VERSION = "model6-nifty-paper-v1-draft1"
RULES = {
    "version": POLICY_VERSION,
    "requirements": "index-options-paper-v1-draft1",
    "expected_move": "spot*vix/100*sqrt(calendar_days/365)",
    "6A_moves": "1.5",
    "6B_moves": "2.0",
    "wing_points": "500",
    "minimum_credit_points": "0.5",
    "rupee_loss_cap": None,
    "exit": "VERIFIED_OFFICIAL_SETTLEMENT_ONLY",
    "paper_only": True,
    "ambiguous_strike_tie": "BLOCK",
    "missing_wing": "BLOCK_PENDING_D03",
}
POLICY_HASH = canonical_hash(RULES)
NIFTY_STRIKE_STEP = Decimal(50)
MODEL6_WING_POINTS = Decimal(500)


class Model6Selection(StrikeSubMixin):
    expected_move: Decimal
    calendar_days: int
    raw_short: Decimal
    computed_short: Decimal | None = None
    basket: OptionBasket | None = None
    reason: str | None = None
    substituted_short: bool = False


def select_model6_nifty(
    master: DailyOptionMaster,
    *,
    expiry: date,
    spot: Decimal,
    vix: Decimal,
    configuration: Literal["6A", "6B"],
    rules: StrikeRules | None = None,
) -> Model6Selection:
    """``rules=STRIKE_RULES_PARTNER_2026_12_05`` opts into partner decision D03."""
    partner = require_strike_rules(rules)
    if master.index != OptionIndex.NIFTY or configuration not in {"6A", "6B"}:
        raise ValueError("Model 6 selection requires an explicit NIFTY configuration")
    days = (expiry - master.session_date).days
    if days < 1 or any(not value.is_finite() or value <= 0 for value in (spot, vix)):
        raise ValueError("Model 6 requires positive causal spot/VIX and future expiry")
    with localcontext() as context:
        context.prec = 34
        move = spot * vix / 100 * (Decimal(days) / 365).sqrt()
        raw = spot - (Decimal("1.5") if configuration == "6A" else Decimal(2)) * move
        lower = (raw / 50).to_integral_value(rounding=ROUND_FLOOR) * 50
        if partner:
            lower = round_short_strike(raw, NIFTY_STRIKE_STEP, side="PUT") if raw > 0 else lower
        if not partner and raw - lower == Decimal(25):
            return Model6Selection(
                expected_move=move,
                calendar_days=days,
                raw_short=raw,
                reason="AMBIGUOUS_SHORT_STRIKE_TIE",
            )
        target = lower if partner else (lower if raw - lower < 25 else lower + 50)
    base = Model6Selection(
        expected_move=move, calendar_days=days, raw_short=raw, computed_short=target
    )
    if target <= 0:
        return base.model_copy(update={"reason": "SKIP_STRIKE"})
    puts = tuple(
        row for row in master.contracts if row.expiry == expiry and row.option_type == "PE"
    )
    if partner:
        strikes = tuple(row.strike for row in puts)
        choice = substitute_short(strikes, target, side="PUT", step=NIFTY_STRIKE_STEP)
        found = [item for item in (strike_sub_evidence("SHORT_PUT", choice),) if item]
        if choice.reason is not None or choice.used is None:
            return base.model_copy(update={"reason": choice.reason, "strike_subs": tuple(found)})
        wing_choice = substitute_wing(
            strikes,
            choice.used - MODEL6_WING_POINTS,
            short=choice.used,
            side="PUT",
            step=NIFTY_STRIKE_STEP,
        )
        found += [item for item in (strike_sub_evidence("WING_PUT", wing_choice),) if item]
        if wing_choice.reason is not None or wing_choice.used is None:
            return base.model_copy(
                update={"reason": wing_choice.reason, "strike_subs": tuple(found)}
            )
        short_row = master.exact(expiry, choice.used, "PE")
        wing_row = master.exact(expiry, wing_choice.used, "PE")
        assert short_row is not None and wing_row is not None
        return base.model_copy(
            update={
                "basket": OptionBasket(legs=(short_row.leg("SELL"), wing_row.leg("BUY"))),
                "substituted_short": choice.substituted,
                "strike_subs": tuple(found),
            }
        )
    if not puts:
        return base.model_copy(update={"reason": "SKIP_LEGS"})
    distance = min(abs(row.strike - target) for row in puts)
    nearest = tuple(row for row in puts if abs(row.strike - target) == distance)
    if len(nearest) != 1:
        return base.model_copy(update={"reason": "AMBIGUOUS_SHORT_STRIKE_TIE"})
    short = nearest[0]
    wing = master.exact(expiry, short.strike - 500, "PE")
    if wing is None:
        return base.model_copy(update={"reason": "D03_MISSING_WING_SUBSTITUTION"})
    return base.model_copy(
        update={
            "basket": OptionBasket(legs=(short.leg("SELL"), wing.leg("BUY"))),
            "substituted_short": short.strike != target,
        }
    )


class Model6State(FrozenModel):
    binding: StrategyBinding
    signal_id: UUID
    phase: Literal[
        "WAITING",
        "INPUTS",
        "REQUESTED",
        "RETRY",
        "HOLDING",
        "AWAITING_SETTLEMENT",
        "SKIPPED",
        "CLOSED",
    ] = "WAITING"
    scheduled_at: datetime | None = None
    attempt: int = Field(default=0, ge=0, le=2)
    selection: Model6Selection | None = None
    spot: Decimal | None = None
    vix: Decimal | None = None
    spot_sequence: int | None = None
    vix_sequence: int | None = None
    spot_source: str | None = None
    vix_source: str | None = None
    reason: str | None = None

    def state(self) -> State:
        return State.freeze(self.binding.state_schema, self.model_dump(mode="json"))


class Model6Adapter:
    indices: tuple[OptionIndex, ...] = (OptionIndex.NIFTY,)
    adapter_identity = (OptionModel.MODEL6, CODE_VERSION, ADAPTER_VERSION)
    state_schema = STATE_SCHEMA
    state_model: ClassVar[type[Model6State]] = Model6State
    policy_version = POLICY_VERSION
    policy_hash = POLICY_HASH
    configurations: tuple[str, ...] = ("6A", "6B")
    shadow_configurations: tuple[str, ...] = ("6B",)
    signal_namespace = "stockbot:model6:"
    # Opt-in strike rule version (None keeps the historical fail-closed rules).
    strike_rules: StrikeRules | None = None

    def __init__(self, artifact_hash: str) -> None:
        self.artifact_hash = artifact_hash

    def initialize(self, binding: StrategyBinding) -> State:
        scope = binding.scope
        if (
            binding.adapter_identity != self.adapter_identity
            or binding.state_schema != self.state_schema
            or binding.policy_version != self.policy_version
            or binding.policy_hash != self.policy_hash
            or binding.artifact_hash != self.artifact_hash
            or scope.index not in self.indices
            or scope.configuration not in self.configurations
            or (scope.configuration in self.shadow_configurations and not scope.shadow)
        ):
            raise ValueError("Model 6 binding differs from its versioned NIFTY paper rules")
        return self.state_model(
            binding=binding, signal_id=uuid5(NAMESPACE_URL, self.signal_namespace + binding.digest)
        ).state()

    def reduce(
        self, state: State, frame: OptionFrame, position: OptionPosition | None
    ) -> OptionTransition:
        current = self.state_model.model_validate(state.read())
        initial = self.state_model.model_validate(self.initialize(current.binding).read())
        if current.signal_id != initial.signal_id:
            raise ValueError("Model 6 signal identity differs from its binding")
        current = self.prepare_state(current, frame)
        event, scope = frame.event, current.binding.scope
        if state.schema != self.state_schema:
            raise ValueError("Unexpected Model 6 state schema")

        def output(
            updated: Model6State, reason: str | None = None, request: BasketRequest | None = None
        ) -> OptionTransition:
            return OptionTransition(
                state_json=updated.state().body,
                reasons=(reason,) if reason else (),
                request=request,
            )

        if position is not None:
            if position.id != current.signal_id:
                raise ValueError("Model 6 cannot manage another signal's position")
            if position.status.value in {"AWAITING_SETTLEMENT", "UNRESOLVED"}:
                return output(
                    current.model_copy(update={"phase": "AWAITING_SETTLEMENT"}),
                    "UNRESOLVED_SETTLEMENT"
                    if position.status.value == "UNRESOLVED"
                    else "AWAITING_OFFICIAL_SETTLEMENT",
                )
            management = self.manage_position(current, frame, position)
            if management is not None:
                return management
            settle = current.phase == "AWAITING_SETTLEMENT"
            if (
                not settle
                and event.available_at.astimezone(EXCHANGE_ZONE).date() >= scope.expiry
                and frame.calendar is not None
            ):
                expiry_session = frame.calendar.calendar.session(scope.expiry)
                settle = (
                    expiry_session is not None
                    and expiry_session.closes_at is not None
                    and event.available_at
                    >= datetime.combine(scope.expiry, expiry_session.closes_at, EXCHANGE_ZONE)
                )
            phase = "AWAITING_SETTLEMENT" if settle else "HOLDING"
            if current.phase != phase:
                return output(
                    current.model_copy(update={"phase": phase}),
                    "AWAITING_OFFICIAL_SETTLEMENT" if settle else "HOLD_TO_SETTLEMENT",
                )
            return output(current)
        if current.phase in {"SKIPPED", "CLOSED"}:
            return output(current)
        execution = frame.execution.read() if frame.execution is not None else {}
        if execution.get("signal_complete"):
            reason = execution.get("outcome") or "SIGNAL_FINALIZED"
            phase = "CLOSED" if current.phase in {"HOLDING", "AWAITING_SETTLEMENT"} else "SKIPPED"
            return output(current.model_copy(update={"phase": phase, "reason": reason}), reason)
        if execution.get("pending_request_id") is not None:
            return output(current)
        if execution.get("retry_at") is not None:
            if execution.get("retry_position_id") != str(current.signal_id):
                raise ValueError("Model 6 retry belongs to another signal")
            retry_at = datetime.fromisoformat(execution["retry_at"])
            if current.attempt < 2:
                current = current.model_copy(
                    update={"phase": "RETRY", "scheduled_at": retry_at, "attempt": 2}
                )
        elif current.phase == "REQUESTED":
            return output(current)  # Only execution feedback can finish/retry a request.
        if (
            current.phase in {"INPUTS", "RETRY"}
            and current.scheduled_at is not None
            and event.available_at >= current.scheduled_at + timedelta(seconds=60)
        ):
            return output(
                current.model_copy(update={"phase": "SKIPPED", "reason": "SKIP_DATA"}), "SKIP_DATA"
            )
        if frame.calendar is None:
            return output(current)
        calendar, master = frame.calendar, frame.contracts
        day = event.available_at.astimezone(EXCHANGE_ZONE).date()
        if calendar.index != scope.index or (
            master is not None and (master.index != scope.index or master.session_date != day)
        ):
            raise ValueError("Model 6 inputs belong to another index/session")
        actions = tuple(
            action
            for action in calendar.events_on(day)
            if action.model == self.adapter_identity[0]
            and action.expiry == scope.expiry
            and action.kind == "ENTRY"
        )
        if current.phase == "WAITING":
            first = next((action for action in actions if action.attempt == 1), None)
            if first is None or event.available_at < first.at:
                return output(current)
            if first.skip_reason:
                return output(
                    current.model_copy(update={"phase": "SKIPPED", "reason": first.skip_reason}),
                    first.skip_reason,
                )
            current = current.model_copy(
                update={"phase": "INPUTS", "scheduled_at": first.at, "attempt": 1}
            )
        if (
            current.phase == "RETRY"
            and current.scheduled_at is not None
            and event.available_at < current.scheduled_at
        ):
            return output(current)
        scheduled = current.scheduled_at
        if scheduled is None or not any(
            action.at == scheduled
            and action.attempt == current.attempt
            and action.skip_reason is None
            for action in actions
        ):
            raise ValueError("Model 6 attempt is not on the sourced calendar")
        if event.available_at >= scheduled + timedelta(seconds=60):
            return output(
                current.model_copy(update={"phase": "SKIPPED", "reason": "SKIP_DATA"}), "SKIP_DATA"
            )
        current, proceed, gate_reason = self.entry_gate(current, frame)
        if not proceed:
            return output(current, gate_reason)
        if master is None or frame.market is None:
            return output(current)
        if frame.market.schema != "stockbot.option-market-context.v1":
            raise ValueError("Model 6 requires versioned market context")
        context = frame.market.read()
        if context.get("current") is not True or context.get("blockers"):
            return output(current)
        profile = context["profile"]
        bars = tuple(row for row in frame.observations if row.kind == InputKind.BAR_FINAL)
        live = {
            key: max(
                (
                    row
                    for row in frame.observations
                    if row.instrument_key == key
                    and row.kind == InputKind.QUOTE_PATCH
                    and row.origin == InputOrigin.WS_UPDATE
                ),
                key=lambda row: row.sequence,
            )
            for key in (profile["spot_key"], profile["vix_key"])
            if any(
                row.instrument_key == key
                and row.kind == InputKind.QUOTE_PATCH
                and row.origin == InputOrigin.WS_UPDATE
                for row in frame.observations
            )
        }
        inputs = select_option_entry_inputs(
            cut=event,
            decision_at=scheduled,
            spot_key=profile["spot_key"],
            vix_key=profile["vix_key"],
            bars=bars,
            live=live,
        )
        if inputs is None:
            return output(
                current.model_copy(update={"phase": "INPUTS"}),
                "WAITING_FOR_ENTRY_INPUTS" if current.phase != "INPUTS" else None,
            )
        current = current.model_copy(
            update={
                "spot": inputs.spot.value,
                "vix": inputs.vix.value,
                "spot_sequence": inputs.spot.input_sequence,
                "vix_sequence": inputs.vix.input_sequence,
                "spot_source": inputs.spot.source,
                "vix_source": inputs.vix.source,
            }
        )
        updated, reason, request = self.make_entry(current, inputs, master)
        return output(updated, reason, request)

    def make_entry(
        self,
        current: Model6State,
        inputs: OptionEntryInputs,
        master: DailyOptionMaster,
    ) -> tuple[Model6State, str | None, BasketRequest | None]:
        scope = current.binding.scope
        selection = select_model6_nifty(
            master,
            expiry=scope.expiry,
            spot=inputs.spot.value,
            vix=inputs.vix.value,
            configuration=cast(Literal["6A", "6B"], scope.configuration),
            rules=self.strike_rules,
        )
        current = current.model_copy(update={"selection": selection})
        if selection.basket is None:
            return (
                current.model_copy(update={"phase": "SKIPPED", "reason": selection.reason}),
                selection.reason,
                None,
            )
        request = BasketRequest(
            id=uuid5(current.signal_id, f"entry:{current.attempt}"),
            position_id=current.signal_id,
            action=IntentAction.ENTRY,
            basket=selection.basket,
            scheduled_at=current.scheduled_at,
            attempt_number=current.attempt,
            entry_acceptance=EntryAcceptance(kind="CREDIT", minimum_credit_points=Decimal("0.5")),
        )
        return (
            current.model_copy(update={"phase": "REQUESTED"}),
            "MODEL6_ENTRY_SELECTED_SUBSTITUTED"
            if selection.substituted_short
            else "MODEL6_ENTRY_SELECTED",
            request,
        )

    def prepare_state(self, current: Model6State, frame: OptionFrame) -> Model6State:
        return current

    def entry_gate(
        self, current: Model6State, frame: OptionFrame
    ) -> tuple[Model6State, bool, str | None]:
        return current, True, None

    def manage_position(
        self, current: Model6State, frame: OptionFrame, position: OptionPosition
    ) -> OptionTransition | None:
        return None


def model6_input_deadline(state: State) -> datetime | None:
    if state.schema != STATE_SCHEMA:
        return None
    current = Model6State.model_validate(state.read())
    if current.phase in {"INPUTS", "RETRY"} and current.scheduled_at is not None:
        return current.scheduled_at + timedelta(seconds=60)
    return None


MODEL6_PARTNER_POLICY_VERSION = "model6-nifty-paper-v1-partner-2026-12-05"
MODEL6_PARTNER_ADAPTER = (OptionModel.MODEL6, CODE_VERSION, "partner-2026-12-05-v1")
MODEL6_PARTNER_POLICY_HASH = canonical_hash(
    {
        **RULES,
        "version": MODEL6_PARTNER_POLICY_VERSION,
        "decisions": {"D03": "ROUND_AWAY_FROM_SPOT_AND_SUBSTITUTE_UNLISTED"},
        "strike_rules": STRIKE_RULES_PARTNER_2026_12_05,
        "ambiguous_strike_tie": "ROUND_AWAY_FROM_SPOT",
        "missing_wing": "NEAREST_LISTED_FURTHER_FROM_SPOT_GUARD_2_STEPS_SKIP_STRIKE",
        "strike_substitution_log": "STRIKE_SUB",
    }
)


class Model6PartnerAdapter(Model6Adapter):
    """NIFTY Model 6 under partner decision D03 (2026-12-05); the earlier adapter stays registered."""

    adapter_identity = MODEL6_PARTNER_ADAPTER
    policy_version = MODEL6_PARTNER_POLICY_VERSION
    policy_hash = MODEL6_PARTNER_POLICY_HASH
    strike_rules = STRIKE_RULES_PARTNER_2026_12_05
    current_policy = True
