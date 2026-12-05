"""Controlled scaled Models 5/6/hedge on the existing paper lifecycle.

Partner decisions D01-D06 (2026-12-05) add current-policy versions of those adapters and
new scaled Model 2/4 adapters (Sensex, Bank Nifty). The earlier fixture adapters keep their
exact identities and behaviour. No NIFTY binding is relabelled here.
"""

import json
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar, Literal
from uuid import uuid5

from app.domain.live.algorithm import IntentAction, State
from app.domain.live.expiry_condors import (
    CondorSelection,
    Model4PartnerAdapter,
    Model4PartnerState,
    Model5State,
    OpeningGapReference,
    preserve_opening_reference,
)
from app.domain.live.model2_expanded import (
    ExpandedModel2PartnerAdapter,
    ExpandedModel2PartnerState,
    basket_width,
)
from app.domain.live.model6 import Model6Adapter, Model6State
from app.domain.live.option_contracts import DailyOptionMaster
from app.domain.live.option_daily_history import DailyCloseHistory, DailyRatio, qualify_daily_ratio
from app.domain.live.option_inputs import OptionEntryInputs, normalized_opening_gap
from app.domain.live.option_strategy import (
    BasketRequest,
    EntryAcceptance,
    FrozenModel,
    OptionFrame,
    OptionIndex,
    OptionModel,
    OptionPosition,
    OptionTransition,
    StrategyBinding,
)
from app.domain.live.partner_risk import risk_gate
from app.domain.live.scaled_options import ScaledSelection, select_scaled_options
from app.domain.live.strike_rules import STRIKE_RULES_PARTNER_2026_12_05
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE
from app.domain.model2.risk import RiskBudget, risk_budget

STATE_SCHEMA = "stockbot.scaled-option-state.v1"
CODE_VERSION = "scaled-index-options-controlled-v1"
SCALED_MODEL2_SCHEMA = "stockbot.scaled-model2-state.v1"
SCALED_MODEL4_SCHEMA = "stockbot.scaled-model4-state.v1"
DAILY_RATIO_RULES_PARTNER = STRIKE_RULES_PARTNER_2026_12_05

# Partner policy versions (2026-12-05). The earlier ``...-draft1`` fixture policy is unchanged.
SCALED_PARTNER_POLICY_VERSION = "scaled-index-options-controlled-v1-partner-2026-12-05"
SCALED_MODEL2_PARTNER_POLICY_VERSION = "scaled-model2-controlled-v1-partner-2026-12-05"
SCALED_MODEL4_PARTNER_POLICY_VERSION = "scaled-model4-controlled-v1-partner-2026-12-05"
SCALED_PARTNER_POLICY_VERSIONS = frozenset(
    {
        SCALED_PARTNER_POLICY_VERSION,
        SCALED_MODEL2_PARTNER_POLICY_VERSION,
        SCALED_MODEL4_PARTNER_POLICY_VERSION,
    }
)
SCALED_REAL_FEED_BLOCK_CODE = "SCALED_REAL_FEED_ADMISSION_PENDING_ACCESS_AND_DATA"
SCALED_LEGACY_REAL_FEED_BLOCK_CODE = "SCALED_REAL_FEED_ADMISSION_PENDING_D02_ACCESS_AND_DATA"
# D06 / D04: percent-of-spot minimum credits, rupee-loss flag, assumed margin and its cap.
SCALED_MINIMUM_CREDIT_RATE: dict[OptionModel, Decimal] = {
    OptionModel.MODEL2: Decimal("0.00047"),
    OptionModel.MODEL4: Decimal("0.00055"),
    OptionModel.MODEL5: Decimal("0.0004"),
    OptionModel.MODEL6: Decimal("0.00002"),
}
SCALED_MAX_LOSS_FLAG = Decimal(12500)
SCALED_MARGIN_MULTIPLE = Decimal("1.5")
SCALED_MARGIN_CAP = Decimal(200000)  # 40% of the Rs 5,00,000 capital
SCALED_VIX_LIMIT = Decimal(28)
_RISK_FLAGS = {
    "LOSS_STREAK_PAUSE": "WOULD_PAUSE_STREAK",
    "DAILY_LOSS_LIMIT": "WOULD_PAUSE_DAILY",
    "MONTHLY_LOSS_LIMIT": "WOULD_PAUSE_MONTHLY",
}
_SCALED_CONFIGS = {
    OptionModel.MODEL5: (("5A-v0.2", "5A-original", "5A-alt"), ("5A-original", "5A-alt")),
    OptionModel.MODEL6: (("6A", "6B"), ("6B",)),
    OptionModel.MONTHLY_HEDGE: (("6A-H-component",), ()),
}


class ScaledState(Model5State):
    daily_ratio: DailyRatio | None = None
    scaled_selection: ScaledSelection | None = None


def entry_window_open(current: Model6State, frame: OptionFrame, model: OptionModel) -> bool:
    """True once the sourced ENTRY action for this model/expiry has begun and nothing is held."""
    if (
        current.phase in {"HOLDING", "AWAITING_SETTLEMENT", "SKIPPED", "CLOSED"}
        or frame.calendar is None
        or frame.market is None
    ):
        return False
    day = frame.event.available_at.astimezone(EXCHANGE_ZONE).date()
    scope = current.binding.scope
    actions = tuple(
        action
        for action in frame.calendar.events_on(day)
        if action.model == model and action.expiry == scope.expiry and action.kind == "ENTRY"
    )
    return bool(actions) and frame.event.available_at >= min(action.at for action in actions)


def with_daily_ratio[S: Model6State](
    current: S,
    frame: OptionFrame,
    *,
    index: OptionIndex,
    return_count: Literal[19, 20] | None,
    rules: Literal["PARTNER_2026_12_05"] | None,
) -> S:
    """Qualify today's relative-volatility ratio once per session into ``daily_ratio``."""
    assert frame.calendar is not None and frame.market is not None
    day = frame.event.available_at.astimezone(EXCHANGE_ZONE).date()
    saved: DailyRatio | None = getattr(current, "daily_ratio")  # noqa: B009
    if saved is not None and saved.session_date == day:
        return current
    raw = frame.market.read().get("daily_close_history")
    try:
        history = DailyCloseHistory.model_validate(raw) if raw is not None else None
        ratio = qualify_daily_ratio(
            history,
            index=index,
            calendar=frame.calendar,
            at=frame.event.available_at,
            return_count=return_count,
            fixture_only=current.binding.fixture_only,
            rules=rules,
        )
    except ValueError:
        if index != OptionIndex.SENSEX:
            raise
        ratio = DailyRatio(
            index=index,
            session_date=day,
            return_count=20 if rules is not None else return_count,
            flags=("SENSEX_RATIO_DIAGNOSTIC_UNAVAILABLE",),
            history_hash=canonical_hash(raw),
            rule_version=rules,
        )
    return current.model_copy(update={"daily_ratio": ratio})


class ScaledStrategyAdapter(Model6Adapter):
    state_schema = STATE_SCHEMA
    state_model: ClassVar[type[Model6State]] = ScaledState
    policy_version = "scaled-index-options-controlled-v1-draft1"
    signal_namespace = "stockbot:scaled-index-options:"
    # Partner opt-ins; the earlier adapters keep None so their behaviour is unchanged.
    ratio_rules: Literal["PARTNER_2026_12_05"] | None = None
    real_feed_block_code = SCALED_LEGACY_REAL_FEED_BLOCK_CODE

    def __init__(
        self,
        artifact_hash: str,
        *,
        model: OptionModel,
        index: OptionIndex,
        return_count: Literal[19, 20] | None,
    ) -> None:
        super().__init__(artifact_hash)
        configs = _SCALED_CONFIGS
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
            raise ValueError(self.real_feed_block_code)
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
        if not entry_window_open(current, frame, self.model):
            return current
        scope = current.binding.scope
        current = with_daily_ratio(
            current,
            frame,
            index=self.index,
            return_count=self.return_count,
            rules=self.ratio_rules,
        )
        assert frame.calendar is not None and frame.market is not None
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
            rules=self.strike_rules,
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


class ScaledPartnerAdapter(ScaledStrategyAdapter):
    """Scaled Models 5/6/hedge under partner D02 (ratio) and D03 (strikes), 2026-12-05.

    Sensex keeps the ratio logged but not applied; Bank Nifty applies it, defaulting to 1.2
    (R_DEFAULT) when it cannot be computed. Real feeds stay blocked pending access and data.
    """

    policy_version = SCALED_PARTNER_POLICY_VERSION
    strike_rules = STRIKE_RULES_PARTNER_2026_12_05
    ratio_rules = DAILY_RATIO_RULES_PARTNER
    real_feed_block_code = SCALED_REAL_FEED_BLOCK_CODE
    current_policy = True

    def __init__(self, artifact_hash: str, *, model: OptionModel, index: OptionIndex) -> None:
        Model6Adapter.__init__(self, artifact_hash)
        if index not in {OptionIndex.SENSEX, OptionIndex.BANKNIFTY} or model not in _SCALED_CONFIGS:
            raise ValueError("Partner scaled adapter needs Model 5/6/hedge on Sensex or Bank Nifty")
        self.model, self.index, self.return_count = model, index, None
        self.indices = (index,)
        self.configurations, self.shadow_configurations = _SCALED_CONFIGS[model]
        self.policy_hash = canonical_hash(
            {
                "version": self.policy_version,
                "model": model,
                "index": index,
                "decisions": {"D02": "20_RETURNS_21_CLOSES", "D03": "PARTNER_STRIKE_RULES"},
                "strike_rules": STRIKE_RULES_PARTNER_2026_12_05,
                "ratio_rules": DAILY_RATIO_RULES_PARTNER,
                "ratio": "BANK_APPLY_SENSEX_LOG_ONLY",
                "ratio_default": "1.2_R_DEFAULT",
                "ratio_clip": ["0.8", "1.6"],
                "width": "2_PERCENT_SPOT_NEAREST_100_TIE_UP_MIN_ONE_STEP",
                "unlisted_strike": "NEAREST_LISTED_WING_WIDENS_GUARD_2_STEPS_SKIP_STRIKE",
                "rupee_loss_limit": None,
                "exit": "VERIFIED_SETTLEMENT_ONLY",
                "real_feed": SCALED_REAL_FEED_BLOCK_CODE,
            }
        )
        self.adapter_identity = (
            model,
            CODE_VERSION,
            f"{index.value.lower()}-partner-2026-12-05-{self.policy_hash[:12]}",
        )


class ScaledFilterLog(FrozenModel):
    """D06 Model 2 filters: plain India VIX decides; 4B/4D stay OFF and are only logged."""

    plain_vix: Decimal
    vix_limit: Decimal
    vix_filter: Literal["PASS", "SKIP"]
    filter_4b: Literal["OFF"] = "OFF"
    filter_4d: Literal["OFF"] = "OFF"
    filter_4b_value: Decimal | None = None
    filter_4d_value: Decimal | None = None
    note: str = "FILTERS_4B_4D_OFF_VALUES_NOT_COMPUTED_NO_PRIOR_VIX_OR_REALIZED_VOL_INPUT"


class ScaledCondorLog(FrozenModel):
    """Evidence shared by the scaled Model 2/4 states; risk flags are logged, never enforced."""

    daily_ratio: DailyRatio | None = None
    scaled_selection: ScaledSelection | None = None
    risk_flags: tuple[str, ...] = ()
    filters: ScaledFilterLog | None = None
    scaled_budget: RiskBudget | None = None
    margin_basis: Literal["ASSUMED"] | None = None


class ScaledModel2State(ExpandedModel2PartnerState, ScaledCondorLog):
    pass


class ScaledModel4State(Model4PartnerState, ScaledCondorLog):
    pass


def scaled_condor_gate[S: Model6State](
    current: S, frame: OptionFrame, index: OptionIndex
) -> tuple[S, bool, str | None]:
    """Partner risk gate for Sensex/Bank Nifty: the limits are computed, flagged, not enforced."""
    ratio: DailyRatio | None = getattr(current, "daily_ratio")  # noqa: B009
    if index == OptionIndex.BANKNIFTY and (ratio is None or ratio.value is None):
        return current, False, "WAITING_FOR_DAILY_RATIO"
    result, allowed, reason = risk_gate(current, frame)
    flag = _RISK_FLAGS.get(reason or "")
    if allowed or flag is None:
        return result, allowed, reason
    flags: tuple[str, ...] = getattr(result, "risk_flags")  # noqa: B009
    kept = result.model_copy(
        update={"phase": current.phase, "reason": current.reason, "risk_flags": (*flags, flag)}
    )
    return kept, True, None


def scaled_condor_entry[S: Model6State](
    current: S,
    inputs: OptionEntryInputs,
    master: DailyOptionMaster,
    *,
    model: OptionModel,
    index: OptionIndex,
) -> tuple[S, str | None, BasketRequest | None]:
    """Scaled Model 2/4 entry: D06 VIX/credit/margin rules on partner D03 strikes."""
    ratio_state: DailyRatio | None = getattr(current, "daily_ratio")  # noqa: B009
    if model == OptionModel.MODEL2:
        skip = inputs.vix.value > SCALED_VIX_LIMIT
        current = current.model_copy(
            update={
                "filters": ScaledFilterLog(
                    plain_vix=inputs.vix.value,
                    vix_limit=SCALED_VIX_LIMIT,
                    vix_filter="SKIP" if skip else "PASS",
                )
            }
        )
        if skip:
            return (
                current.model_copy(update={"phase": "SKIPPED", "reason": "VIX_LIMIT"}),
                "VIX_LIMIT",
                None,
            )
    selected = select_scaled_options(
        master,
        expiry=current.binding.scope.expiry,
        spot=inputs.spot.value,
        vix=inputs.vix.value,  # plain India VIX; the selector multiplies by R for strikes only
        model=model,
        configuration=current.binding.scope.configuration,
        bank_ratio=ratio_state.value if ratio_state else None,
        rules=STRIKE_RULES_PARTNER_2026_12_05,
    )
    minimum = inputs.spot.value * SCALED_MINIMUM_CREDIT_RATE[model]
    selected = selected.model_copy(update={"minimum_credit": minimum})
    condor = (
        CondorSelection(
            one_day_move=selected.expected_move,
            raw_call=selected.raw_call,
            raw_put=selected.raw_put,
            basket=selected.basket,
            reason=selected.reason,
            substituted_shorts=selected.substituted_anchor,
            strike_subs=selected.strike_subs,
        )
        if selected.raw_call is not None and selected.raw_put is not None
        else None
    )
    updated = current.model_copy(update={"scaled_selection": selected, "condor_selection": condor})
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
        entry_acceptance=(
            EntryAcceptance(
                kind="CREDIT",
                minimum_credit_points=minimum,
                flag_maximum_loss_above_inr=SCALED_MAX_LOSS_FLAG,
                margin_multiple=SCALED_MARGIN_MULTIPLE,
                maximum_margin_inr=SCALED_MARGIN_CAP,
            )
            if model == OptionModel.MODEL2
            # Model 4 carries no margin skip (D06); assumed margin is only logged afterwards.
            else EntryAcceptance(
                kind="CREDIT",
                minimum_credit_points=minimum,
                flag_maximum_loss_above_inr=SCALED_MAX_LOSS_FLAG,
            )
        ),
    )
    return (
        updated.model_copy(update={"phase": "REQUESTED"}),
        f"SCALED_{model.value}_ENTRY_SELECTED",
        request,
    )


def log_scaled_budget[S: Model6State](current: S, frame: OptionFrame) -> S:
    """After the fill, log maximum loss, assumed margin (loss x 1.5) and MAXLOSS_OVER."""
    context = frame.execution.read() if frame.execution else {}
    held = getattr(current, "scaled_budget") is None  # noqa: B009
    selection: CondorSelection | None = getattr(current, "condor_selection")  # noqa: B009
    if (
        not held
        or context.get("open_position_id") != str(current.signal_id)
        or selection is None
        or selection.basket is None
        or context.get("entry_credit_points") is None
    ):
        return current
    basket = selection.basket
    budget = risk_budget(
        basket_width(basket) - Decimal(str(context["entry_credit_points"])),
        basket.legs[0].lot_size,
        Decimal(500000),
    )
    flags: tuple[str, ...] = getattr(current, "risk_flags")  # noqa: B009
    if (
        budget.maximum_loss is not None
        and budget.maximum_loss > SCALED_MAX_LOSS_FLAG
        and "MAXLOSS_OVER" not in flags
    ):
        flags = (*flags, "MAXLOSS_OVER")
    return current.model_copy(
        update={"scaled_budget": budget, "risk_flags": flags, "margin_basis": "ASSUMED"}
    )


def saved_visibility(model: type[Model6State], body: Any) -> tuple[str, ...]:
    """R_DEFAULT (daily ratio defaulted) and STRIKE_SUB (strike substituted) evidence."""
    saved = model.model_validate(body)
    ratio: DailyRatio | None = getattr(saved, "daily_ratio")  # noqa: B009
    selection: ScaledSelection | None = getattr(saved, "scaled_selection")  # noqa: B009
    found: list[str] = []
    if ratio is not None and "R_DEFAULT" in ratio.flags:
        found.append("R_DEFAULT")
    if selection is not None and selection.strike_subs:
        found.append("STRIKE_SUB")
    return tuple(found)


def saved_flags(model: type[Model6State], body: Any) -> tuple[str, ...]:
    flags: tuple[str, ...] = getattr(model.model_validate(body), "risk_flags")  # noqa: B009
    return flags


def with_new_flag_reasons(
    result: OptionTransition,
    before: tuple[str, ...],
    model: type[Model6State],
    visible_before: tuple[str, ...] = (),
) -> OptionTransition:
    """Emit each newly recorded risk flag once as a transition reason."""
    body = json.loads(result.state_json)
    after = saved_flags(model, body)
    new = tuple(flag for flag in after if flag not in before)
    seen = set(result.reasons) | set(new)
    new = (
        *new,
        *(
            reason
            for reason in saved_visibility(model, body)
            if reason not in visible_before and reason not in seen
        ),
    )
    if not new:
        return result
    return result.model_copy(update={"reasons": (*result.reasons, *new)[:16]})


def _scaled_identity(
    adapter: Model6Adapter, model: OptionModel, index: OptionIndex, policy_hash_body: dict[str, Any]
) -> None:
    adapter.policy_hash = canonical_hash(policy_hash_body)
    adapter.adapter_identity = (
        model,
        CODE_VERSION,
        f"{index.value.lower()}-partner-2026-12-05-{adapter.policy_hash[:12]}",
    )


class ScaledModel2PartnerAdapter(ExpandedModel2PartnerAdapter):
    """Sensex/Bank Nifty Model 2 (D01, D03, D05, D06); NIFTY partner exits, limits logged only."""

    state_schema = SCALED_MODEL2_SCHEMA
    state_model: ClassVar[type[Model6State]] = ScaledModel2State
    policy_version = SCALED_MODEL2_PARTNER_POLICY_VERSION
    signal_namespace = "stockbot:scaled-model2:"
    strike_rules = STRIKE_RULES_PARTNER_2026_12_05
    ratio_rules = DAILY_RATIO_RULES_PARTNER
    enforce_entry_budget = False
    current_policy = True
    model = OptionModel.MODEL2

    def __init__(self, artifact_hash: str, *, index: OptionIndex) -> None:
        if index not in {OptionIndex.SENSEX, OptionIndex.BANKNIFTY}:
            raise ValueError("Scaled Model 2 runs on Sensex or Bank Nifty only")
        super().__init__(artifact_hash)
        self.index = index
        self.indices = (index,)
        self.fo_segment = "BSE_FO" if index == OptionIndex.SENSEX else "NSE_FO"
        _scaled_identity(self, OptionModel.MODEL2, index, _condor_policy_body(self, index))

    def initialize(self, binding: StrategyBinding) -> State:
        if not binding.fixture_only:
            raise ValueError(SCALED_REAL_FEED_BLOCK_CODE)
        return Model6Adapter.initialize(self, binding)

    def reduce(
        self, state: State, frame: OptionFrame, position: OptionPosition | None
    ) -> OptionTransition:
        before = saved_flags(self.state_model, state.read())
        visible = saved_visibility(self.state_model, state.read())
        result = super().reduce(state, frame, position)
        return with_new_flag_reasons(result, before, self.state_model, visible)

    def prepare_state(self, current: Model6State, frame: OptionFrame) -> Model6State:
        if entry_window_open(current, frame, OptionModel.MODEL2):
            current = with_daily_ratio(
                current,
                frame,
                index=self.index,
                return_count=None,
                rules=self.ratio_rules,
            )
        return log_scaled_budget(super().prepare_state(current, frame), frame)

    def entry_gate(
        self, current: Model6State, frame: OptionFrame
    ) -> tuple[Model6State, bool, str | None]:
        return scaled_condor_gate(current, frame, self.index)

    def make_entry(
        self, current: Model6State, inputs: OptionEntryInputs, master: DailyOptionMaster
    ) -> tuple[Model6State, str | None, BasketRequest | None]:
        return scaled_condor_entry(
            current, inputs, master, model=OptionModel.MODEL2, index=self.index
        )


class ScaledModel4PartnerAdapter(Model4PartnerAdapter):
    """Sensex/Bank Nifty Model 4 (D01, D03, D04, D06 margin); limits logged only."""

    state_schema = SCALED_MODEL4_SCHEMA
    state_model: ClassVar[type[Model6State]] = ScaledModel4State
    policy_version = SCALED_MODEL4_PARTNER_POLICY_VERSION
    signal_namespace = "stockbot:scaled-model4:"
    strike_rules = STRIKE_RULES_PARTNER_2026_12_05
    ratio_rules = DAILY_RATIO_RULES_PARTNER
    current_policy = True
    model = OptionModel.MODEL4

    def __init__(self, artifact_hash: str, *, index: OptionIndex) -> None:
        if index not in {OptionIndex.SENSEX, OptionIndex.BANKNIFTY}:
            raise ValueError("Scaled Model 4 runs on Sensex or Bank Nifty only")
        super().__init__(artifact_hash)
        self.index = index
        self.indices = (index,)
        _scaled_identity(self, OptionModel.MODEL4, index, _condor_policy_body(self, index))

    def initialize(self, binding: StrategyBinding) -> State:
        if not binding.fixture_only:
            raise ValueError(SCALED_REAL_FEED_BLOCK_CODE)
        return Model6Adapter.initialize(self, binding)

    def reduce(
        self, state: State, frame: OptionFrame, position: OptionPosition | None
    ) -> OptionTransition:
        before = saved_flags(self.state_model, state.read())
        visible = saved_visibility(self.state_model, state.read())
        result = super().reduce(state, frame, position)
        return with_new_flag_reasons(result, before, self.state_model, visible)

    def prepare_state(self, current: Model6State, frame: OptionFrame) -> Model6State:
        if entry_window_open(current, frame, OptionModel.MODEL4):
            current = with_daily_ratio(
                current,
                frame,
                index=self.index,
                return_count=None,
                rules=self.ratio_rules,
            )
        return log_scaled_budget(super().prepare_state(current, frame), frame)

    def entry_gate(
        self, current: Model6State, frame: OptionFrame
    ) -> tuple[Model6State, bool, str | None]:
        return scaled_condor_gate(current, frame, self.index)

    def make_entry(
        self, current: Model6State, inputs: OptionEntryInputs, master: DailyOptionMaster
    ) -> tuple[Model6State, str | None, BasketRequest | None]:
        return scaled_condor_entry(
            current, inputs, master, model=OptionModel.MODEL4, index=self.index
        )


def _condor_policy_body(adapter: Model6Adapter, index: OptionIndex) -> dict[str, Any]:
    model2 = adapter.policy_version == SCALED_MODEL2_PARTNER_POLICY_VERSION
    return {
        "version": adapter.policy_version,
        "index": index,
        "decisions": {
            "D01": "MID_TRIGGER_BIDASK_SHADOW",
            "D02": "20_RETURNS_21_CLOSES",
            "D03": "PARTNER_STRIKE_RULES",
            "D04" if not model2 else "D05": "LOGGED_ONLY_ON_SCALED_INDICES",
            "D06": "MODEL2_FILTERS_MARGIN" if model2 else "MARGIN",
        },
        "source": "partner-review/2026-12-05-expanded-paper-decisions-D01-D06",
        "strike_rules": STRIKE_RULES_PARTNER_2026_12_05,
        "ratio_rules": DAILY_RATIO_RULES_PARTNER,
        "ratio": "BANK_APPLY_SENSEX_LOG_ONLY_VIX_TIMES_R_FOR_STRIKES_ONLY",
        "lots": 1,
        "minimum_credit_percent_of_spot": str(
            SCALED_MINIMUM_CREDIT_RATE[OptionModel.MODEL2 if model2 else OptionModel.MODEL4] * 100
        ),
        "vix_filter": {"plain_india_vix_above": "28", "reason": "VIX_LIMIT"} if model2 else None,
        "filters_4b_4d": "OFF_LOGGED" if model2 else None,
        "stop": {"multiple": "2", "trigger_basis": "MID", "shadow": "STOP_SHADOW_BIDASK"},
        "profit_target": None if not model2 else "HALF_CREDIT",
        "exits": "STOP_TARGET_VIX_EMERGENCY_FEED_GAP_HALT_TIME" if model2 else "STOP_OR_SETTLEMENT",
        "rupee_limits": {
            "enforced": False,
            "flags": [
                "MAXLOSS_OVER",
                "WOULD_PAUSE_DAILY",
                "WOULD_PAUSE_MONTHLY",
                "WOULD_PAUSE_STREAK",
            ],
            "maximum_loss_inr": str(SCALED_MAX_LOSS_FLAG),
            "scope": "PER_OWNER_MODEL_INDEX",
        },
        "margin": {
            "multiple": str(SCALED_MARGIN_MULTIPLE),
            "basis": "ASSUMED",
            "skip_above_inr": str(SCALED_MARGIN_CAP),
            "reason": "SKIP_MARGIN",
        }
        if model2
        else {"multiple": str(SCALED_MARGIN_MULTIPLE), "basis": "ASSUMED", "skip": None},
        "overlap_m2": None if model2 else "LOG_ONLY",
        "real_feed": SCALED_REAL_FEED_BLOCK_CODE,
    }


_SCALED_DEADLINE_MODELS: dict[str, type[Model6State]] = {
    STATE_SCHEMA: ScaledState,
    SCALED_MODEL2_SCHEMA: ScaledModel2State,
    SCALED_MODEL4_SCHEMA: ScaledModel4State,
}


def scaled_input_deadline(state: State) -> datetime | None:
    model = _SCALED_DEADLINE_MODELS.get(state.schema)
    if model is None:
        return None
    saved = model.model_validate(state.read())
    return (
        saved.scheduled_at + timedelta(seconds=60)
        if saved.phase in {"INPUTS", "RETRY"} and saved.scheduled_at is not None
        else None
    )


def scaled_diagnostics(state: State) -> dict[str, object]:
    model = _SCALED_DEADLINE_MODELS.get(state.schema)
    if model is None:
        return {}
    saved = model.model_validate(state.read())
    ratio: DailyRatio | None = getattr(saved, "daily_ratio")  # noqa: B009
    selection: ScaledSelection | None = getattr(saved, "scaled_selection")  # noqa: B009
    result: dict[str, object] = {
        "relative_volatility": ratio.model_dump(mode="json") if ratio else None,
        "scaled_selection": selection.model_dump(mode="json") if selection else None,
    }
    if state.schema != STATE_SCHEMA:
        filters: ScaledFilterLog | None = getattr(saved, "filters")  # noqa: B009
        budget: RiskBudget | None = getattr(saved, "scaled_budget")  # noqa: B009
        result.update(
            risk_flags=list(getattr(saved, "risk_flags")),  # noqa: B009
            filters=filters.model_dump(mode="json") if filters else None,
            assumed_margin=str(budget.assumed_margin) if budget and budget.assumed_margin else None,
            margin_basis=getattr(saved, "margin_basis"),  # noqa: B009
        )
    return result
