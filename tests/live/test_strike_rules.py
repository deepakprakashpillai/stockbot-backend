from decimal import Decimal as D

import pytest

from app.domain.live.strike_rules import (
    STRIKE_RULES_PARTNER_2026_12_05,
    StrikeSubMixin,
    require_strike_rules,
    round_short_strike,
    round_wing_width,
    strike_sub_evidence,
    substitute_short,
    substitute_wing,
)


@pytest.mark.parametrize(
    "raw,step,side,expected",
    [
        ("24624.99", "50", "PUT", "24600"),
        ("24625", "50", "PUT", "24600"),  # exact tie: put rounds down (away from spot)
        ("24625", "50", "CALL", "24650"),  # exact tie: call rounds up
        ("24625.01", "50", "PUT", "24650"),
        ("55050", "100", "CALL", "55100"),
        ("55050", "100", "PUT", "55000"),
        ("55049.9", "100", "CALL", "55000"),
        ("55100", "100", "CALL", "55100"),
    ],
)
def test_round_short_strike(raw, step, side, expected):
    assert round_short_strike(D(raw), D(step), side=side) == D(expected)


@pytest.mark.parametrize(
    "raw,minimum,expected",
    [
        ("649", "100", "600"),
        ("650", "100", "700"),  # exact tie rounds up
        ("40", "100", "100"),  # never below one step
        ("149", "100", "100"),
        ("150", "100", "200"),
        ("1640", "100", "1600"),
        ("20", "50", "50"),
    ],
)
def test_round_wing_width(raw, minimum, expected):
    assert round_wing_width(D(raw), minimum=D(minimum)) == D(expected)


def test_rounding_rejects_bad_input():
    with pytest.raises(ValueError):
        round_short_strike(D("1"), D(0), side="PUT")
    with pytest.raises(ValueError):
        round_short_strike(D("NaN"), D(50), side="PUT")
    with pytest.raises(ValueError):
        round_wing_width(D(100), minimum=D(0))


def test_substitute_short_listed_is_not_substituted():
    choice = substitute_short([D(100), D(150)], D(150), side="PUT", step=D(50))
    assert (choice.used, choice.substituted, choice.reason) == (D(150), False, None)
    assert strike_sub_evidence("SHORT_PUT", choice) is None


def test_substitute_short_tie_goes_further_from_spot():
    listed = [D(100), D(200)]
    put = substitute_short(listed, D(150), side="PUT", step=D(50))
    call = substitute_short(listed, D(150), side="CALL", step=D(50))
    assert put.used == D(100) and put.substituted and put.reason is None
    assert call.used == D(200) and call.reason is None


def test_substitute_short_two_step_guard_boundary():
    exactly_two = substitute_short([D(300)], D(200), side="CALL", step=D(50))
    assert exactly_two.reason is None  # 100 == 2 steps
    more = substitute_short([D(301)], D(200), side="CALL", step=D(50))
    assert more.reason == "SKIP_STRIKE" and more.used == D(301)


def test_substitute_short_missing_strikes_skip():
    choice = substitute_short([], D(200), side="PUT", step=D(50))
    assert choice.reason == "SKIP_STRIKE" and choice.used is None and not choice.substituted


def test_substitute_wing_only_widens():
    put = substitute_wing([D(100), D(150), D(250)], D(200), short=D(500), side="PUT", step=D(100))
    assert put.used == D(150) and put.substituted and put.reason is None
    call = substitute_wing([D(100), D(250), D(300)], D(200), short=D(100), side="CALL", step=D(100))
    assert call.used == D(250) and call.reason is None
    exact = substitute_wing([D(200)], D(200), short=D(300), side="PUT", step=D(100))
    assert exact.used == D(200) and not exact.substituted


def test_substitute_wing_guard_boundary_and_missing():
    two = substitute_wing([D(0 + 300)], D(500), short=D(900), side="PUT", step=D(100))
    assert two.reason is None  # 200 away == 2 steps
    over = substitute_wing([D(299)], D(500), short=D(900), side="PUT", step=D(100))
    assert over.reason == "SKIP_STRIKE"
    nothing_beyond = substitute_wing([D(600)], D(500), short=D(900), side="PUT", step=D(100))
    assert nothing_beyond.reason == "SKIP_STRIKE" and nothing_beyond.used is None


def test_substitute_wing_not_beyond_short_skips():
    put = substitute_wing([D(500)], D(400), short=D(400), side="PUT", step=D(100))
    assert put.used is None  # nothing at or below 400
    put = substitute_wing([D(400), D(500)], D(450), short=D(300), side="PUT", step=D(100))
    assert put.used == D(400) and put.reason == "SKIP_STRIKE"  # 400 >= short 300
    call = substitute_wing([D(250)], D(200), short=D(250), side="CALL", step=D(100))
    assert call.used == D(250) and call.reason == "SKIP_STRIKE"


def test_evidence_and_rule_selector():
    choice = substitute_short([D(100), D(200)], D(150), side="PUT", step=D(50))
    item = strike_sub_evidence("SHORT_PUT", choice)
    assert item is not None
    assert (item.kind, item.leg, item.target, item.used) == ("STRIKE_SUB", "SHORT_PUT", 150, 100)
    assert require_strike_rules(None) is False
    assert require_strike_rules(STRIKE_RULES_PARTNER_2026_12_05) is True
    with pytest.raises(ValueError):
        require_strike_rules("OTHER")


def test_empty_strike_subs_are_not_serialized():
    class Probe(StrikeSubMixin):
        pass

    assert Probe().model_dump(mode="json") == {}
    assert Probe.model_validate({}).strike_subs == ()
