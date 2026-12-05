"""Frozen percentage rules for Sensex/Bank Nifty; ambiguous strikes fail closed."""

from datetime import date
from decimal import ROUND_FLOOR, Decimal, localcontext

from app.domain.live.option_contracts import DailyOptionMaster, ListedOption
from app.domain.live.option_strategy import OptionBasket, OptionIndex, OptionModel
from app.domain.live.strike_rules import (
    StrikeChoice,
    StrikeRules,
    StrikeSubEvidence,
    StrikeSubMixin,
    require_strike_rules,
    round_short_strike,
    round_wing_width,
    strike_sub_evidence,
    substitute_short,
    substitute_wing,
)

SCALED_STRIKE_STEP = Decimal(100)


class ScaledSelection(StrikeSubMixin):
    index: OptionIndex
    model: OptionModel
    configuration: str
    spot: Decimal
    raw_vix: Decimal
    effective_vix: Decimal
    applied_ratio: Decimal
    calendar_days: int
    expected_move: Decimal
    raw_width: Decimal
    width: Decimal | None = None
    raw_call: Decimal | None = None
    raw_put: Decimal | None = None
    raw_long: Decimal | None = None
    minimum_credit: Decimal | None = None
    flag_maximum_loss_above: Decimal | None = None
    basket: OptionBasket | None = None
    substituted_anchor: bool = False
    reason: str | None = None


def nearest_hundred(value: Decimal) -> Decimal | None:
    if not value.is_finite() or value <= 0:
        return None
    lower = (value / 100).to_integral_value(rounding=ROUND_FLOOR) * 100
    if value - lower == 50:
        return None
    return lower if value - lower < 50 else lower + 100


def nearest_contract(
    master: DailyOptionMaster, expiry: date, target: Decimal, kind: str
) -> ListedOption | None:
    rows = tuple(
        row for row in master.contracts if row.expiry == expiry and row.option_type == kind
    )
    if not rows:
        return None
    distance = min(abs(row.strike - target) for row in rows)
    choices = tuple(row for row in rows if abs(row.strike - target) == distance)
    return choices[0] if len(choices) == 1 else None


def select_scaled_options(
    master: DailyOptionMaster,
    *,
    expiry: date,
    spot: Decimal,
    vix: Decimal,
    model: OptionModel,
    configuration: str,
    bank_ratio: Decimal | None = None,
    rules: StrikeRules | None = None,
) -> ScaledSelection:
    """``rules=STRIKE_RULES_PARTNER_2026_12_05`` opts into partner decision D03.

    Without it the earlier fail-closed D03_* reasons apply unchanged.
    """
    partner = require_strike_rules(rules)
    shapes = {
        OptionModel.MODEL2: {
            "primary_200": ("0.008", "1", "1"),
            "alternative_150": ("0.006", "1", "1"),
        },
        OptionModel.MODEL4: {
            "primary_150": ("0.006", "0.5", "0.5"),
            "wing_200": ("0.008", "0.5", "0.5"),
            "held_to_settlement_counterfactual": ("0.006", "0.5", "0.5"),
        },
        OptionModel.MODEL5: {
            "5A-v0.2": ("0.02", "1", "1"),
            "5A-original": ("0.02", "1", "1"),
            "5A-alt": ("0.02", "1.25", "1"),
        },
        OptionModel.MODEL6: {"6A": ("0.02", "0", "1.5"), "6B": ("0.02", "0", "2")},
        OptionModel.MONTHLY_HEDGE: {"6A-H-component": ("0.02", "0", "1.5")},
    }
    days = (expiry - master.session_date).days
    if (
        master.index not in {OptionIndex.SENSEX, OptionIndex.BANKNIFTY}
        or model not in shapes
        or configuration not in shapes[model]
        or any(not value.is_finite() or value <= 0 for value in (spot, vix))
    ):
        raise ValueError(
            "Scaled selection requires an explicit supported index/model/configuration"
        )
    if (
        (model in {OptionModel.MODEL4, OptionModel.MODEL5} and days != 0)
        or (model in {OptionModel.MODEL2, OptionModel.MODEL6} and days < 1)
        or (model == OptionModel.MONTHLY_HEDGE and not 0 <= days <= 30)
    ):
        raise ValueError("Scaled selection date does not match its expiry schedule")
    if master.index == OptionIndex.BANKNIFTY:
        if (
            bank_ratio is None
            or not bank_ratio.is_finite()
            or not Decimal("0.8") <= bank_ratio <= Decimal("1.6")
        ):
            raise ValueError("Bank Nifty requires a qualified bounded daily ratio")
        ratio = bank_ratio
    else:
        ratio = Decimal(1)  # Sensex diagnostics never adjust the actual VIX.
    width_factor, call_factor, put_factor = shapes[model][configuration]
    with localcontext() as ctx:
        ctx.prec = 34
        effective = vix * ratio
        move = (
            spot
            * effective
            / 100
            * (
                (Decimal(days) / 365).sqrt()
                if model in {OptionModel.MODEL6, OptionModel.MONTHLY_HEDGE}
                else 1 / Decimal(252).sqrt()
            )
        )
        raw_width = spot * Decimal(width_factor)
        width = Decimal(100) if raw_width <= 100 else nearest_hundred(raw_width)
        if width is not None:
            width = max(Decimal(100), width)
        if partner:
            width = round_wing_width(raw_width, step=SCALED_STRIKE_STEP, minimum=SCALED_STRIKE_STEP)
        minimum = (
            spot
            * {
                OptionModel.MODEL4: Decimal("0.00055"),
                OptionModel.MODEL5: Decimal("0.0004"),
                OptionModel.MODEL6: Decimal("0.00002"),
            }[model]
            if model in {OptionModel.MODEL4, OptionModel.MODEL5, OptionModel.MODEL6}
            else None
        )
        raw_put = spot - Decimal(put_factor) * move
        raw_call = spot + Decimal(call_factor) * move if call_factor != "0" else None
    result = ScaledSelection(
        index=master.index,
        model=model,
        configuration=configuration,
        spot=spot,
        raw_vix=vix,
        effective_vix=effective,
        applied_ratio=ratio,
        calendar_days=days,
        expected_move=move,
        raw_width=raw_width,
        width=width,
        raw_call=raw_call,
        raw_put=raw_put if model != OptionModel.MONTHLY_HEDGE else None,
        raw_long=raw_put if model == OptionModel.MONTHLY_HEDGE else None,
        minimum_credit=minimum,
        flag_maximum_loss_above=Decimal(12500) if model == OptionModel.MODEL2 else None,
    )
    if partner:
        assert width is not None
        return _select_partner(master, expiry, result, width, raw_put, raw_call)
    if width is None:
        return result.model_copy(update={"reason": "D03_WING_ROUNDING_TIE"})
    if raw_put <= 0:
        return result.model_copy(update={"reason": "SKIP_STRIKE"})
    put_target = raw_put if model == OptionModel.MONTHLY_HEDGE else nearest_hundred(raw_put)
    call_target = nearest_hundred(raw_call) if raw_call is not None else None
    if put_target is None or (raw_call is not None and call_target is None):
        return result.model_copy(update={"reason": "D03_SHORT_ROUNDING_TIE"})
    put = nearest_contract(master, expiry, put_target, "PE")
    if put is None:
        return result.model_copy(update={"reason": "MISSING_OR_AMBIGUOUS_ANCHOR"})
    wing = master.exact(expiry, put.strike - width, "PE")
    if wing is None:
        return result.model_copy(update={"reason": "D03_MISSING_WING_SUBSTITUTION"})
    if model in {OptionModel.MODEL6, OptionModel.MONTHLY_HEDGE}:
        legs = (
            (put.leg("BUY"), wing.leg("SELL"))
            if model == OptionModel.MONTHLY_HEDGE
            else (put.leg("SELL"), wing.leg("BUY"))
        )
        return result.model_copy(
            update={
                "basket": OptionBasket(legs=legs),
                "substituted_anchor": put.strike != put_target,
            }
        )
    assert call_target is not None
    call = nearest_contract(master, expiry, call_target, "CE")
    if call is None:
        return result.model_copy(update={"reason": "MISSING_OR_AMBIGUOUS_ANCHOR"})
    call_wing = master.exact(expiry, call.strike + width, "CE")
    if call_wing is None:
        return result.model_copy(update={"reason": "D03_MISSING_WING_SUBSTITUTION"})
    if put.strike > call.strike:
        return result.model_copy(update={"reason": "INVALID_PROTECTIVE_STRUCTURE"})
    return result.model_copy(
        update={
            "basket": OptionBasket(
                legs=(call.leg("SELL"), call_wing.leg("BUY"), put.leg("SELL"), wing.leg("BUY"))
            ),
            "substituted_anchor": put.strike != put_target or call.strike != call_target,
        }
    )


def _strikes(master: DailyOptionMaster, expiry: date, kind: str) -> tuple[Decimal, ...]:
    return tuple(
        row.strike for row in master.contracts if row.expiry == expiry and row.option_type == kind
    )


def _row(
    master: DailyOptionMaster, expiry: date, strike: Decimal | None, kind: str
) -> ListedOption:
    row = None if strike is None else master.exact(expiry, strike, kind)
    if row is None:
        raise ValueError("Substituted strike is not listed")
    return row


def _select_partner(
    master: DailyOptionMaster,
    expiry: date,
    result: ScaledSelection,
    width: Decimal,
    raw_put: Decimal,
    raw_call: Decimal | None,
) -> ScaledSelection:
    """Partner D03: ties away from spot, nearest-listed substitution, 2-step guard."""
    step = SCALED_STRIKE_STEP
    hedge = result.model == OptionModel.MONTHLY_HEDGE
    result = result.model_copy(update={"width": width})
    if raw_put <= 0:
        return result.model_copy(update={"reason": "SKIP_STRIKE"})
    evidence: list[StrikeSubEvidence] = []

    def note(leg: str, choice: StrikeChoice) -> None:
        item = strike_sub_evidence(leg, choice)
        if item is not None:
            evidence.append(item)

    def fail(reason: str) -> ScaledSelection:
        return result.model_copy(update={"reason": reason, "strike_subs": tuple(evidence)})

    put_target = round_short_strike(raw_put, step, side="PUT")
    if put_target <= 0:
        return fail("SKIP_STRIKE")
    puts = _strikes(master, expiry, "PE")
    put_choice = substitute_short(puts, put_target, side="PUT", step=step)
    note("LONG_PUT" if hedge else "SHORT_PUT", put_choice)
    if put_choice.reason is not None:
        return fail(put_choice.reason)
    put_wing_choice = substitute_wing(
        puts,
        (put_choice.used or Decimal(0)) - width,
        short=put_choice.used or Decimal(0),
        side="PUT",
        step=step,
    )
    note("WING_PUT", put_wing_choice)
    if put_wing_choice.reason is not None:
        return fail(put_wing_choice.reason)
    put = _row(master, expiry, put_choice.used, "PE")
    wing = _row(master, expiry, put_wing_choice.used, "PE")
    if result.model in {OptionModel.MODEL6, OptionModel.MONTHLY_HEDGE}:
        legs = (put.leg("BUY"), wing.leg("SELL")) if hedge else (put.leg("SELL"), wing.leg("BUY"))
        return result.model_copy(
            update={
                "basket": OptionBasket(legs=legs),
                "substituted_anchor": put_choice.substituted,
                "strike_subs": tuple(evidence),
            }
        )
    assert raw_call is not None
    call_target = round_short_strike(raw_call, step, side="CALL")
    calls = _strikes(master, expiry, "CE")
    call_choice = substitute_short(calls, call_target, side="CALL", step=step)
    note("SHORT_CALL", call_choice)
    if call_choice.reason is not None:
        return fail(call_choice.reason)
    call_wing_choice = substitute_wing(
        calls,
        (call_choice.used or Decimal(0)) + width,
        short=call_choice.used or Decimal(0),
        side="CALL",
        step=step,
    )
    note("WING_CALL", call_wing_choice)
    if call_wing_choice.reason is not None:
        return fail(call_wing_choice.reason)
    call = _row(master, expiry, call_choice.used, "CE")
    call_wing = _row(master, expiry, call_wing_choice.used, "CE")
    if put.strike > call.strike:
        return fail("INVALID_PROTECTIVE_STRUCTURE")
    return result.model_copy(
        update={
            "basket": OptionBasket(
                legs=(call.leg("SELL"), call_wing.leg("BUY"), put.leg("SELL"), wing.leg("BUY"))
            ),
            "substituted_anchor": put_choice.substituted or call_choice.substituted,
            "strike_subs": tuple(evidence),
        }
    )
