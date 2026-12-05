"""Controlled scaled Models 5/6/hedge on the existing paper lifecycle.

Models 2/4 have pure scaled selections but require D04–D06 before an adapter
can authorize their new-index entries. No NIFTY binding is relabelled here.
"""

from datetime import datetime, timedelta
from decimal import Decimal
from typing import ClassVar, Literal
from uuid import uuid5

from app.domain.live.algorithm import IntentAction, State
from app.domain.live.expiry_condors import (
    Model5State,
    OpeningGapReference,
    preserve_opening_reference,
)
from app.domain.live.model6 import Model6Adapter, Model6State
from app.domain.live.option_contracts import DailyOptionMaster
from app.domain.live.option_daily_history import DailyCloseHistory, DailyRatio, qualify_daily_ratio
from app.domain.live.option_inputs import OptionEntryInputs, normalized_opening_gap
from app.domain.live.option_strategy import (
    BasketRequest,
    EntryAcceptance,
    OptionFrame,
    OptionIndex,
    OptionModel,
    OptionPosition,
    OptionTransition,
    StrategyBinding,
)
from app.domain.live.scaled_options import ScaledSelection, select_scaled_options
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE

STATE_SCHEMA = "stockbot.scaled-option-state.v1"
CODE_VERSION = "scaled-index-options-controlled-v1"


class ScaledState(Model5State):
    daily_ratio: DailyRatio | None = None
    scaled_selection: ScaledSelection | None = None


class ScaledStrategyAdapter(Model6Adapter):
    state_schema = STATE_SCHEMA
    state_model: ClassVar[type[Model6State]] = ScaledState
    policy_version = "scaled-index-options-controlled-v1-draft1"
    signal_namespace = "stockbot:scaled-index-options:"

    def __init__(
        self,
        artifact_hash: str,
        *,
        model: OptionModel,
        index: OptionIndex,
        return_count: Literal[19, 20] | None,
    ) -> None:
        super().__init__(artifact_hash)
        configs = {
            OptionModel.MODEL5: (("5A-v0.2", "5A-original", "5A-alt"), ("5A-original", "5A-alt")),
            OptionModel.MODEL6: (("6A", "6B"), ("6B",)),
            OptionModel.MONTHLY_HEDGE: (("6A-H-component",), ()),
        }
        if index not in {OptionIndex.SENSEX, OptionIndex.BANKNIFTY} or model not in configs:
            raise ValueError("Scaled Model 2/4 activation remains blocked by D04–D06")
        if return_count not in (None, 19, 20) or (
            index == OptionIndex.BANKNIFTY and return_count is None
        ):
            raise ValueError("D02 requires an explicit controlled 19/20-return hypothesis")
        self.model, self.index, self.return_count = model, index, return_count
        self.indices = (index,)
        self.configurations, self.shadow_configurations = configs[model]
        self.policy_hash = canonical_hash(
            {
                "version": self.policy_version,
                "model": model,
                "index": index,
                "fixture_only": True,
                "D02": "UNRESOLVED",
                "return_count_hypothesis": return_count,
                "width": "2_PERCENT_SPOT_NEAREST_100_MIN_100",
                "tie_and_missing_wing": "BLOCK_D03",
                "ratio": "BANK_APPLY_SENSEX_LOG_ONLY",
                "bank_missing_closes_fallback": "1.2",
                "ratio_clip": ["0.8", "1.6"],
                "zero_denominator": "BLOCK_D02",
                "rupee_loss_limit": None,
                "exit": "VERIFIED_SETTLEMENT_ONLY",
            }
        )
        self.adapter_identity = (
            model,
            CODE_VERSION,
            f"{index.value.lower()}-{self.policy_hash[:12]}",
        )

    def initialize(self, binding: StrategyBinding) -> State:
        if not binding.fixture_only:
            raise ValueError("SCALED_REAL_FEED_ADMISSION_PENDING_D02_ACCESS_AND_DATA")
        return super().initialize(binding)

    def reduce(
        self, state: State, frame: OptionFrame, position: OptionPosition | None
    ) -> OptionTransition:
        saved = ScaledState.model_validate(state.read())
        if (
            self.model == OptionModel.MONTHLY_HEDGE
            and position is None
            and saved.phase in {"WAITING", "INPUTS", "RETRY"}
            and frame.calendar is not None
            and saved.binding.scope.expiry not in frame.calendar.monthly_expiries
        ):
            raise ValueError("Scaled hedge must bind a sourced monthly expiry")
        return super().reduce(state, frame, position)

    def prepare_state(self, current: Model6State, frame: OptionFrame) -> Model6State:
        if not isinstance(current, ScaledState):
            raise ValueError("Scaled adapter requires its own versioned state")
        if (
            current.phase in {"HOLDING", "AWAITING_SETTLEMENT", "SKIPPED", "CLOSED"}
            or frame.calendar is None
            or frame.market is None
        ):
            return current
        day = frame.event.available_at.astimezone(EXCHANGE_ZONE).date()
        scope = current.binding.scope
        actions = tuple(
            action
            for action in frame.calendar.events_on(day)
            if action.model == self.model
            and action.expiry == scope.expiry
            and action.kind == "ENTRY"
        )
        if not actions or frame.event.available_at < min(action.at for action in actions):
            return current
        if current.daily_ratio is None or current.daily_ratio.session_date != day:
            raw = frame.market.read().get("daily_close_history")
            try:
                history = DailyCloseHistory.model_validate(raw) if raw is not None else None
                ratio = qualify_daily_ratio(
                    history,
                    index=self.index,
                    calendar=frame.calendar,
                    at=frame.event.available_at,
                    return_count=self.return_count,
                    fixture_only=current.binding.fixture_only,
                )
            except ValueError:
                if self.index != OptionIndex.SENSEX:
                    raise
                ratio = DailyRatio(
                    index=self.index,
                    session_date=day,
                    return_count=self.return_count,
                    flags=("SENSEX_RATIO_DIAGNOSTIC_UNAVAILABLE",),
                    history_hash=canonical_hash(raw),
                )
            current = current.model_copy(update={"daily_ratio": ratio})
        if self.model != OptionModel.MODEL5 or scope.configuration != "5A-v0.2":
            return current
        raw_opening = frame.market.read().get("opening_reference")
        if raw_opening is None:
            return current
        reference = OpeningGapReference.model_validate(raw_opening)
        if (
            reference.index != self.index
            or reference.session_date != scope.expiry
            or reference.available_at > frame.event.available_at
            or reference.fixture_only != current.binding.fixture_only
            or frame.calendar.calendar.previous_session(scope.expiry).session_date
            != reference.previous_session
        ):
            raise ValueError(
                "Scaled opening reference is future or belongs to another index/session"
            )
        reference = preserve_opening_reference(current.opening_reference, reference)
        factor = (
            current.daily_ratio.value
            if self.index == OptionIndex.BANKNIFTY and current.daily_ratio
            else Decimal(1)
        )
        if factor is None:
            return current
        gap = normalized_opening_gap(
            reference.opening_spot,
            reference.previous_close,
            reference.opening_vix,
            volatility_ratio=factor,
        )
        return current.model_copy(update={"opening_reference": reference, "opening_gap": gap})

    def entry_gate(
        self, current: Model6State, frame: OptionFrame
    ) -> tuple[Model6State, bool, str | None]:
        if not isinstance(current, ScaledState):
            raise ValueError("Scaled adapter requires its own state")
        if self.index == OptionIndex.BANKNIFTY and (
            current.daily_ratio is None or current.daily_ratio.value is None
        ):
            return current, False, "D02_BANK_RATIO_UNAVAILABLE"
        if self.model == OptionModel.MODEL5 and current.binding.scope.configuration == "5A-v0.2":
            if current.opening_gap is None:
                return current, False, "WAITING_FOR_VERIFIED_OPENING_REFERENCE"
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
        if not isinstance(current, ScaledState):
            raise ValueError("Scaled adapter requires its own state")
        ratio = current.daily_ratio.value if current.daily_ratio else None
        selected = select_scaled_options(
            master,
            expiry=current.binding.scope.expiry,
            spot=inputs.spot.value,
            vix=inputs.vix.value,
            model=self.model,
            configuration=current.binding.scope.configuration,
            bank_ratio=ratio,
        )
        updated = current.model_copy(update={"scaled_selection": selected})
        if selected.basket is None:
            return (
                updated.model_copy(update={"phase": "SKIPPED", "reason": selected.reason}),
                selected.reason,
                None,
            )
        limits = (
            EntryAcceptance(kind="DEBIT")
            if self.model == OptionModel.MONTHLY_HEDGE
            else EntryAcceptance(kind="CREDIT", minimum_credit_points=selected.minimum_credit)
        )
        request = BasketRequest(
            id=uuid5(current.signal_id, f"entry:{current.attempt}"),
            position_id=current.signal_id,
            action=IntentAction.ENTRY,
            basket=selected.basket,
            scheduled_at=current.scheduled_at,
            attempt_number=current.attempt,
            entry_acceptance=limits,
        )
        return updated.model_copy(update={"phase": "REQUESTED"}), "SCALED_ENTRY_SELECTED", request


def scaled_input_deadline(state: State) -> datetime | None:
    if state.schema != STATE_SCHEMA:
        return None
    saved = ScaledState.model_validate(state.read())
    return (
        saved.scheduled_at + timedelta(seconds=60)
        if saved.phase in {"INPUTS", "RETRY"} and saved.scheduled_at is not None
        else None
    )


def scaled_diagnostics(state: State) -> dict[str, object]:
    if state.schema != STATE_SCHEMA:
        return {}
    saved = ScaledState.model_validate(state.read())
    return {
        "relative_volatility": saved.daily_ratio.model_dump(mode="json")
        if saved.daily_ratio
        else None,
        "scaled_selection": saved.scaled_selection.model_dump(mode="json")
        if saved.scaled_selection
        else None,
    }
