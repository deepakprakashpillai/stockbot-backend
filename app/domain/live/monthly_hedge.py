"""Independent NIFTY monthly crash hedge, using the common put-spread lifecycle."""

from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from typing import ClassVar
from uuid import uuid5

from app.domain.live.algorithm import IntentAction, State
from app.domain.live.model6 import Model6Adapter, Model6State
from app.domain.live.option_contracts import DailyOptionMaster
from app.domain.live.option_inputs import OptionEntryInputs
from app.domain.live.option_strategy import (
    BasketRequest,
    EntryAcceptance,
    OptionBasket,
    OptionFrame,
    OptionIndex,
    OptionModel,
    OptionPosition,
    OptionTransition,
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

CODE_VERSION = "monthly-hedge-nifty-paper-v1"
ADAPTER_VERSION = "1"
STATE_SCHEMA = "stockbot.monthly-hedge-nifty-state.v1"
POLICY_VERSION = "monthly-hedge-nifty-paper-v1-draft1"
POLICY_HASH = canonical_hash(
    {
        "version": POLICY_VERSION,
        "requirements": "index-options-paper-v1-draft1",
        "schedule": "FIRST_TRADING_DAY_WITHIN_30_CALENDAR_DAYS_TO_ACTUAL_MONTHLY_EXPIRY",
        "expected_move": "spot*vix/100*sqrt(calendar_days/365)",
        "long_put_moves": "1.5",
        "short_put_points_below_long": "500",
        "strike": "NEAREST_LISTED",
        "tie": "BLOCK",
        "missing_wing": "BLOCK_PENDING_D03",
        "entry_direction": "DEBIT",
        "minimum_credit": None,
        "debit_cap": None,
        "rupee_loss_cap": None,
        "exit": "VERIFIED_OFFICIAL_MONTHLY_SETTLEMENT_ONLY",
        "paper_only": True,
    }
)


class MonthlyHedgeSelection(StrikeSubMixin):
    expected_move: Decimal
    calendar_days: int
    raw_long: Decimal
    listed_long: Decimal | None = None
    basket: OptionBasket | None = None
    reason: str | None = None


def select_monthly_hedge_nifty(
    master: DailyOptionMaster,
    *,
    expiry: date,
    spot: Decimal,
    vix: Decimal,
    rules: StrikeRules | None = None,
) -> MonthlyHedgeSelection:
    """``rules=STRIKE_RULES_PARTNER_2026_12_05`` opts into partner decision D03."""
    partner = require_strike_rules(rules)
    days = (expiry - master.session_date).days
    if (
        master.index != OptionIndex.NIFTY
        or not 0 <= days <= 30
        or any(not value.is_finite() or value <= 0 for value in (spot, vix))
    ):
        raise ValueError("Monthly hedge requires current NIFTY inputs within 30 calendar days")
    with localcontext() as context:
        context.prec = 34
        move = spot * vix / 100 * (Decimal(days) / 365).sqrt()
        raw = spot - Decimal("1.5") * move
    result = MonthlyHedgeSelection(expected_move=move, calendar_days=days, raw_long=raw)
    if raw <= 0:
        return result.model_copy(update={"reason": "SKIP_STRIKE"})
    puts = tuple(
        row for row in master.contracts if row.expiry == expiry and row.option_type == "PE"
    )
    if partner:
        step = Decimal(50)
        strikes = tuple(row.strike for row in puts)
        target = round_short_strike(raw, step, side="PUT")
        choice = substitute_short(strikes, target, side="PUT", step=step)
        found = [item for item in (strike_sub_evidence("LONG_PUT", choice),) if item]
        if target <= 0 or choice.reason is not None or choice.used is None:
            return result.model_copy(
                update={"reason": choice.reason or "SKIP_STRIKE", "strike_subs": tuple(found)}
            )
        result = result.model_copy(update={"listed_long": choice.used})
        wing = substitute_wing(
            strikes, choice.used - Decimal(500), short=choice.used, side="PUT", step=step
        )
        found += [item for item in (strike_sub_evidence("WING_PUT", wing),) if item]
        if wing.reason is not None or wing.used is None:
            return result.model_copy(update={"reason": wing.reason, "strike_subs": tuple(found)})
        long_row = master.exact(expiry, choice.used, "PE")
        short_row = master.exact(expiry, wing.used, "PE")
        assert long_row is not None and short_row is not None
        return result.model_copy(
            update={
                "basket": OptionBasket(legs=(long_row.leg("BUY"), short_row.leg("SELL"))),
                "strike_subs": tuple(found),
            }
        )
    if not puts:
        return result.model_copy(update={"reason": "SKIP_LEGS"})
    distance = min(abs(row.strike - raw) for row in puts)
    nearest = tuple(row for row in puts if abs(row.strike - raw) == distance)
    if len(nearest) != 1:
        return result.model_copy(update={"reason": "AMBIGUOUS_LONG_STRIKE_TIE"})
    long = nearest[0]
    result = result.model_copy(update={"listed_long": long.strike})
    short = master.exact(expiry, long.strike - 500, "PE")
    if short is None:
        return result.model_copy(update={"reason": "D03_MISSING_WING_SUBSTITUTION"})
    return result.model_copy(
        update={"basket": OptionBasket(legs=(long.leg("BUY"), short.leg("SELL")))}
    )


class MonthlyHedgeState(Model6State):
    hedge_selection: MonthlyHedgeSelection | None = None


class MonthlyHedgeAdapter(Model6Adapter):
    adapter_identity = (OptionModel.MONTHLY_HEDGE, CODE_VERSION, ADAPTER_VERSION)
    state_schema = STATE_SCHEMA
    state_model: ClassVar[type[Model6State]] = MonthlyHedgeState
    policy_version = POLICY_VERSION
    policy_hash = POLICY_HASH
    configurations = ("6A-H-component",)
    shadow_configurations: tuple[str, ...] = ()
    signal_namespace = "stockbot:monthly-hedge:"

    def reduce(
        self, state: State, frame: OptionFrame, position: OptionPosition | None
    ) -> OptionTransition:
        saved = MonthlyHedgeState.model_validate(state.read())
        if (
            frame.calendar is not None
            and position is None
            and saved.phase in {"WAITING", "INPUTS", "RETRY"}
            and saved.binding.scope.expiry not in frame.calendar.monthly_expiries
        ):
            raise ValueError(
                "Monthly hedge expiry is not classified monthly by the sourced calendar"
            )
        return super().reduce(state, frame, position)

    def make_entry(
        self,
        current: Model6State,
        inputs: OptionEntryInputs,
        master: DailyOptionMaster,
    ) -> tuple[Model6State, str | None, BasketRequest | None]:
        if not isinstance(current, MonthlyHedgeState):
            raise ValueError("Monthly hedge cannot reuse a weekly position state")
        selected = select_monthly_hedge_nifty(
            master,
            expiry=current.binding.scope.expiry,
            spot=inputs.spot.value,
            vix=inputs.vix.value,
            rules=self.strike_rules,
        )
        updated = current.model_copy(update={"hedge_selection": selected})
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
            entry_acceptance=EntryAcceptance(kind="DEBIT"),
        )
        return (
            updated.model_copy(update={"phase": "REQUESTED"}),
            "MONTHLY_HEDGE_ENTRY_SELECTED",
            request,
        )


def monthly_hedge_input_deadline(state: State) -> datetime | None:
    if state.schema != STATE_SCHEMA:
        return None
    saved = MonthlyHedgeState.model_validate(state.read())
    if saved.phase in {"INPUTS", "RETRY"} and saved.scheduled_at is not None:
        return saved.scheduled_at + timedelta(seconds=60)
    return None


HEDGE_PARTNER_POLICY_VERSION = "monthly-hedge-nifty-paper-v1-partner-2026-12-05"
HEDGE_PARTNER_ADAPTER = (OptionModel.MONTHLY_HEDGE, CODE_VERSION, "partner-2026-12-05-v1")
HEDGE_PARTNER_POLICY_HASH = canonical_hash(
    {
        "base": POLICY_HASH,
        "version": HEDGE_PARTNER_POLICY_VERSION,
        "decisions": {"D03": "ROUND_AWAY_FROM_SPOT_AND_SUBSTITUTE_UNLISTED"},
        "strike_rules": STRIKE_RULES_PARTNER_2026_12_05,
        "tie": "ROUND_AWAY_FROM_SPOT",
        "missing_wing": "NEAREST_LISTED_FURTHER_FROM_SPOT_GUARD_2_STEPS_SKIP_STRIKE",
        "strike_substitution_log": "STRIKE_SUB",
    }
)


class MonthlyHedgePartnerAdapter(MonthlyHedgeAdapter):
    """NIFTY monthly hedge under partner decision D03; the earlier adapter stays registered."""

    adapter_identity = HEDGE_PARTNER_ADAPTER
    policy_version = HEDGE_PARTNER_POLICY_VERSION
    policy_hash = HEDGE_PARTNER_POLICY_HASH
    strike_rules = STRIKE_RULES_PARTNER_2026_12_05
    current_policy = True
