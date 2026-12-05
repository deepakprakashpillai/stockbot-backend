"""Opt-in partner decisions D02 and D03 (2026-12-05); legacy behaviour is pinned elsewhere."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal as D

import pytest

from app.domain.live.model6 import Model6Selection, select_model6_nifty
from app.domain.live.monthly_hedge import MonthlyHedgeSelection, select_monthly_hedge_nifty
from app.domain.live.option_daily_history import DailyRatio, qualify_daily_ratio
from app.domain.live.option_strategy import OptionIndex, OptionModel
from app.domain.live.option_volatility import (
    DAILY_RATIO_RULES_PARTNER_2026_12_05,
    relative_volatility_partner,
)
from app.domain.live.scaled_options import ScaledSelection, select_scaled_options
from app.domain.live.strike_rules import STRIKE_RULES_PARTNER_2026_12_05 as PARTNER
from app.domain.model2.market import EXCHANGE_ZONE
from tests.live.test_model6_paper import NOW, master_for
from tests.live.test_monthly_hedge import MONTHLY
from tests.live.test_option_market_inputs import calendar_for
from tests.live.test_option_strategy import EXPIRY
from tests.live.test_scaled_options import history_for, master

# ---------------------------------------------------------------- D02

AS_OF = date(2026, 12, 28)


def closes(days, factor="1"):
    out, price = {}, D(100)
    for i, day in enumerate(days):
        price *= D(1) + D((i % 5) - 2) / 1000
        out[day] = D(1000) * (price / 100) ** D(factor)
    return out


def span(count, end=AS_OF - timedelta(days=1)):
    return [end - timedelta(days=n) for n in range(count - 1, -1, -1)]


def nifty_for(days):
    return closes(days)


@pytest.mark.parametrize("factor,expected", [("0.5", "0.8"), ("1.2", "1.2"), ("2", "1.6")])
def test_partner_ratio_clips_and_uses_20_returns(factor, expected):
    days = span(30)
    result = relative_volatility_partner(closes(days, factor), nifty_for(days), as_of=AS_OF)
    assert abs(result.value - D(expected)) < D("1e-25") and not result.flags
    assert result.sessions == tuple(days[-21:])


def test_partner_ratio_uses_only_dates_where_both_have_a_close():
    days = span(30)
    index = closes(days)
    del index[days[-3]]
    result = relative_volatility_partner(index, nifty_for(days), as_of=AS_OF)
    assert len(result.sessions) == 21 and days[-3] not in result.sessions
    assert result.sessions[-1] == days[-1] and result.sessions[0] == days[-22]


def test_partner_ratio_ignores_today_and_later():
    days = span(25)
    index, nifty = closes(days), nifty_for(days)
    for extra in (AS_OF, AS_OF + timedelta(days=1)):
        index[extra] = D(5000)
        nifty[extra] = D(7)
    result = relative_volatility_partner(index, nifty, as_of=AS_OF)
    assert result.sessions[-1] == days[-1] and not result.flags


def test_partner_ratio_defaults_when_fewer_than_21_aligned_closes():
    days = span(20)
    result = relative_volatility_partner(closes(days), nifty_for(days), as_of=AS_OF)
    assert (result.value, result.raw, result.flags) == (D("1.2"), None, ("R_DEFAULT",))


def test_partner_ratio_defaults_on_zero_nifty_volatility_instead_of_raising():
    days = span(25)
    flat = {day: D(100) for day in days}
    result = relative_volatility_partner(closes(days), flat, as_of=AS_OF)
    assert result.value == D("1.2") and result.flags == ("R_DEFAULT",)


def qualify(history, **kwargs):
    return qualify_daily_ratio(
        history,
        index=OptionIndex.BANKNIFTY,
        calendar=calendar_for(OptionIndex.BANKNIFTY),
        at=datetime.combine(AS_OF, time(15, 20), EXCHANGE_ZONE),
        fixture_only=True,
        **kwargs,
    )


def test_qualified_ratio_under_partner_rule_needs_no_return_count_or_unresolved_flag():
    ratio = qualify(history_for(OptionIndex.BANKNIFTY, AS_OF, "1.2"), rules=PARTNER)
    assert abs(ratio.value - D("1.2")) < D("1e-25")
    assert ratio.return_count == 20 and len(ratio.sessions) == 21
    assert ratio.flags == () and ratio.rule_version == PARTNER
    assert DAILY_RATIO_RULES_PARTNER_2026_12_05 == PARTNER
    assert ratio.model_dump(mode="json")["rule_version"] == PARTNER


def test_partner_rule_defaults_missing_history_and_zero_nifty():
    missing = qualify(None, rules=PARTNER)
    assert missing.value == D("1.2") and missing.flags == ("R_DEFAULT",)
    data = history_for(OptionIndex.BANKNIFTY, AS_OF)
    flat = data.model_copy(
        update={
            "observations": tuple(
                row.model_copy(update={"close": D(100)}) if row.index == OptionIndex.NIFTY else row
                for row in data.observations
            )
        }
    )
    zero = qualify(flat, rules=PARTNER)
    assert zero.value == D("1.2") and zero.flags == ("R_DEFAULT",)


def test_partner_rule_rejects_conflicting_arguments():
    with pytest.raises(ValueError):
        qualify(None, rules=PARTNER, return_count=19)
    with pytest.raises(ValueError):
        qualify(None, rules="OTHER")  # type: ignore[arg-type]


def test_legacy_path_is_unchanged_and_serializes_without_rule_version():
    legacy = qualify(None, return_count=None)
    assert legacy.value is None and legacy.flags == ("D02_LOOKBACK_UNRESOLVED",)
    assert "rule_version" not in legacy.model_dump(mode="json")
    legacy20 = qualify(history_for(OptionIndex.BANKNIFTY, AS_OF), return_count=20)
    assert legacy20.rule_version is None and len(legacy20.sessions) == 21
    assert DailyRatio.model_validate(legacy.model_dump(mode="json")) == legacy


# ---------------------------------------------------------------- D03 scaled


def scaled(index, spot, model, config, *, missing=(), expiry=EXPIRY, rules=PARTNER, vix="14"):
    return select_scaled_options(
        master(index, NOW.date(), expiry, missing=missing),
        expiry=expiry,
        spot=D(spot),
        vix=D(vix),
        model=model,
        configuration=config,
        bank_ratio=D("1.2") if index == OptionIndex.BANKNIFTY else None,
        rules=rules,
    )


def test_scaled_partner_selection_without_substitution_has_no_evidence():
    chosen = scaled(OptionIndex.SENSEX, "82000", OptionModel.MODEL2, "primary_200")
    assert chosen.basket is not None and chosen.reason is None and chosen.strike_subs == ()
    assert chosen.width == D(700)  # 82000 * 0.008 = 656
    legs = {(leg.option_type, leg.side): leg.strike for leg in chosen.basket.legs}
    assert legs[("PE", "BUY")] == legs[("PE", "SELL")] - 700
    assert legs[("CE", "BUY")] == legs[("CE", "SELL")] + 700


def test_scaled_wing_width_tie_rounds_up_instead_of_blocking():
    # 82500 * 0.008 = 660; 87500 * 0.008 = 700; use a 650 tie: spot 81250.
    old = select_scaled_options(
        master(OptionIndex.SENSEX, NOW.date(), EXPIRY),
        expiry=EXPIRY,
        spot=D(81250),
        vix=D(14),
        model=OptionModel.MODEL2,
        configuration="primary_200",
    )
    new = scaled(OptionIndex.SENSEX, "81250", OptionModel.MODEL2, "primary_200")
    assert old.reason == "D03_WING_ROUNDING_TIE"
    assert new.width == D(700) and new.basket is not None


def test_scaled_unlisted_short_and_wing_are_substituted_and_logged():
    reference = scaled(OptionIndex.SENSEX, "82000", OptionModel.MODEL2, "primary_200")
    put_short = next(
        leg.strike
        for leg in reference.basket.legs
        if leg.option_type == "PE" and leg.side == "SELL"
    )
    # Remove the put short and the nearest wing; the neighbour above/below is used.
    chosen = scaled(
        OptionIndex.SENSEX,
        "82000",
        OptionModel.MODEL2,
        "primary_200",
        missing=(("PE", int(put_short)), ("PE", int(put_short) - 800)),
    )
    assert chosen.basket is not None and chosen.reason is None
    legs = {leg.option_type + leg.side: leg.strike for leg in chosen.basket.legs}
    assert legs["PESELL"] == put_short - 100  # tie -> further from spot (lower)
    assert legs["PEBUY"] == legs["PESELL"] - 700 - 100  # wing target missing -> wider
    kinds = {item.leg: (item.target, item.used) for item in chosen.strike_subs}
    assert kinds["SHORT_PUT"] == (put_short, put_short - 100)
    assert kinds["WING_PUT"] == (put_short - 100 - 700, put_short - 100 - 800)
    assert chosen.substituted_anchor is True


def test_scaled_two_step_guard_returns_skip_strike_and_old_rule_keeps_its_reason():
    base = scaled(OptionIndex.SENSEX, "82000", OptionModel.MODEL2, "primary_200")
    short = next(
        int(leg.strike)
        for leg in base.basket.legs
        if leg.option_type == "PE" and leg.side == "SELL"
    )
    gap = tuple(("PE", short + offset) for offset in (-100, 0, 100))
    ok_edge = scaled(OptionIndex.SENSEX, "82000", OptionModel.MODEL2, "primary_200", missing=gap)
    assert ok_edge.reason is None and ok_edge.basket is not None  # exactly 2 steps passes
    wider = tuple(("PE", short + offset) for offset in range(-200, 201, 100))
    skipped = scaled(OptionIndex.SENSEX, "82000", OptionModel.MODEL2, "primary_200", missing=wider)
    assert skipped.reason == "SKIP_STRIKE" and skipped.basket is None
    legacy = scaled(
        OptionIndex.SENSEX, "82000", OptionModel.MODEL2, "primary_200", missing=gap, rules=None
    )
    assert legacy.reason == "MISSING_OR_AMBIGUOUS_ANCHOR"  # equal-distance tie blocks, as before


def test_scaled_without_rules_matches_legacy_and_does_not_serialize_new_field():
    legacy = scaled(
        OptionIndex.BANKNIFTY,
        "55000",
        OptionModel.MODEL4,
        "primary_150",
        rules=None,
        expiry=NOW.date(),
    )
    assert "strike_subs" not in legacy.model_dump(mode="json")
    assert ScaledSelection.model_validate(legacy.model_dump(mode="json")) == legacy


def test_scaled_partner_rule_covers_model6_and_hedge_shapes():
    m6 = scaled(OptionIndex.BANKNIFTY, "55000", OptionModel.MODEL6, "6A", expiry=date(2026, 12, 29))
    assert m6.basket is not None
    hedge = scaled(
        OptionIndex.SENSEX, "82000", OptionModel.MONTHLY_HEDGE, "6A-H-component", expiry=MONTHLY
    )
    assert hedge.basket is not None
    assert [leg.side for leg in hedge.basket.legs] == ["BUY", "SELL"]


def test_scaled_unknown_rule_version_is_rejected():
    with pytest.raises(ValueError):
        scaled(OptionIndex.SENSEX, "82000", OptionModel.MODEL2, "primary_200", rules="OTHER")


# ---------------------------------------------------------------- D03 NIFTY


def m6(missing=(), *, spot="25400", rules=PARTNER, expiry=EXPIRY, config="6A", vix="14"):
    return select_model6_nifty(
        master_for(missing=missing, expiry=expiry),
        expiry=expiry,
        spot=D(spot),
        vix=D(vix),
        configuration=config,
        rules=rules,
    )


def test_model6_partner_tie_rounds_down_for_put_instead_of_blocking():
    expiry = NOW.date() + timedelta(days=365)
    tie = m6(spot="25000", vix="1", expiry=expiry)
    assert tie.raw_short == 24625 and tie.computed_short == 24600 and tie.basket is not None
    assert m6(spot="25000", vix="1", expiry=expiry, rules=None).reason == (
        "AMBIGUOUS_SHORT_STRIKE_TIE"
    )


def test_model6_partner_substitution_widens_wing_and_logs_evidence():
    plain = m6()
    short = plain.computed_short
    chosen = m6(missing=(short, short - 550))
    assert chosen.basket is not None and chosen.substituted_short
    legs = {leg.side: leg.strike for leg in chosen.basket.legs}
    assert legs["SELL"] == short - 50 and legs["BUY"] == short - 50 - 500 - 50
    assert {item.leg for item in chosen.strike_subs} == {"SHORT_PUT", "WING_PUT"}


def test_model6_partner_guard_and_legacy_default():
    short = m6().computed_short
    gap = tuple(short + offset for offset in range(-150, 151, 50))  # nearest is 4 steps away
    assert m6(missing=gap).reason == "SKIP_STRIKE"
    wing_gap = tuple(short - 500 - offset for offset in range(0, 151, 50))
    assert m6(missing=wing_gap).reason == "SKIP_STRIKE"
    assert m6(missing=(short - 500,), rules=None).reason == "D03_MISSING_WING_SUBSTITUTION"
    assert "strike_subs" not in m6(rules=None).model_dump(mode="json")
    assert Model6Selection.model_validate(m6().model_dump(mode="json")) == m6()


def hedge(missing=(), rules=PARTNER):
    return select_monthly_hedge_nifty(
        master_for(missing=missing, expiry=MONTHLY),
        expiry=MONTHLY,
        spot=D(25400),
        vix=D(14),
        rules=rules,
    )


def test_hedge_partner_selection_substitution_and_guard():
    plain = hedge()
    assert plain.basket is not None and plain.strike_subs == ()
    long = plain.listed_long
    chosen = hedge(missing=(long, long - 550))
    assert chosen.basket is not None
    legs = {leg.side: leg.strike for leg in chosen.basket.legs}
    assert legs["BUY"] == long - 50 and legs["SELL"] == long - 50 - 500 - 50
    assert {item.leg for item in chosen.strike_subs} == {"LONG_PUT", "WING_PUT"}
    gap = tuple(long + offset for offset in range(-150, 151, 50))
    assert hedge(missing=gap).reason == "SKIP_STRIKE"
    assert hedge(missing=(long - 500,), rules=None).reason == "D03_MISSING_WING_SUBSTITUTION"
    assert "strike_subs" not in hedge(rules=None).model_dump(mode="json")
    assert MonthlyHedgeSelection.model_validate(chosen.model_dump(mode="json")) == chosen
