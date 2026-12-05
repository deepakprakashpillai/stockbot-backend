from datetime import date
from uuid import uuid4

import pytest

from app.application.live.option_comparison import ComparisonAccount, compare_accounts
from app.domain.live.option_execution import OptionAccount
from app.domain.live.option_strategy import OptionIndex, OptionModel
from tests.live.test_option_execution import attempt, filled
from tests.live.test_option_period_reporting import overnight
from tests.live.test_option_strategy import binding_for

FIRST, LAST = date(2026, 11, 30), date(2026, 12, 1)


def member(account=None, *, model=OptionModel.MODEL6, shadow=False, owner="test-owner"):
    return ComparisonAccount(
        uuid4(), binding_for(model, shadow=shadow, owner=owner).scope, account or overnight()
    )


def test_primary_and_shadow_results_stay_separate():
    primary, shadow = member(), member(shadow=True)
    result = compare_accounts([primary, shadow], FIRST, LAST, grouping="DAY")
    assert result["primary_totals"]["realized_net"] == 125
    assert result["reports"][shadow.trial_id]["totals"]["realized_net"] == 125
    assert result["model6_without_hedge"]["realized_net"] == 125
    assert result["model6_with_hedge"] is None


def test_multiple_model6_cycles_count_selected_hedge_cash_once():
    hedge = member(
        OptionAccount().apply(filled(attempt(hedge=True))), model=OptionModel.MONTHLY_HEDGE
    )
    result = compare_accounts([member(), member(), hedge], FIRST, LAST, grouping="ISO_WEEK")
    assert result["selected_primary_hedge_count"] == 1
    assert result["model6_without_hedge"]["cash_flow"] == 250
    assert result["model6_with_hedge"]["cash_flow"] == 250 - 780
    assert result["model6_with_hedge"]["realized_net"] == 250
    assert result["primary_totals"] == result["model6_with_hedge"]


def test_shadow_hedge_is_not_added_to_primary_model6():
    hedge = member(
        OptionAccount().apply(filled(attempt(hedge=True))),
        model=OptionModel.MONTHLY_HEDGE,
        shadow=True,
    )
    result = compare_accounts([member(), hedge], FIRST, LAST, grouping="DAY")
    assert result["selected_primary_hedge_count"] == 0
    assert result["model6_with_hedge"] is None
    assert not result["primary_open_exposure"]


def test_gross_contract_units_and_contributing_trials_remain_visible_after_netting():
    credit = member(OptionAccount().apply(filled(attempt())))
    debit = member(
        OptionAccount().apply(filled(attempt(hedge=True))), model=OptionModel.MONTHLY_HEDGE
    )
    shadow = member(OptionAccount().apply(filled(attempt())), shadow=True)
    result = compare_accounts([credit, debit, shadow], FIRST, LAST, grouping="DAY")
    assert len(result["primary_open_exposure"]) == 2
    for leg in result["primary_open_exposure"]:
        assert leg["buy_units"] == leg["sell_units"] == 65 and leg["net_units"] == 0
        assert set(leg["trial_ids"]) == {credit.trial_id, debit.trial_id}


def test_all_shadow_selection_has_no_primary_exposure_or_money():
    result = compare_accounts(
        [member(shadow=True), member(shadow=True)], FIRST, LAST, grouping="DAY"
    )
    assert all(value == 0 for value in result["primary_totals"].values())
    assert result["model6_without_hedge"] is None and not result["primary_open_exposure"]


def test_different_indices_cannot_infer_a_cross_index_hedge():
    first, second = member(), member()
    second = ComparisonAccount(
        second.trial_id,
        second.scope.model_copy(update={"index": OptionIndex.SENSEX}),
        second.account,
    )
    with pytest.raises(ValueError):
        compare_accounts([first, second], FIRST, LAST, grouping="DAY")


@pytest.mark.parametrize("cause", ["duplicate", "owner", "size"])
def test_invalid_selections_fail_instead_of_silently_deduplicating(cause):
    one = member()
    selected = (
        [one, one]
        if cause == "duplicate"
        else [one, member(owner="foreign")]
        if cause == "owner"
        else [one]
    )
    with pytest.raises(ValueError):
        compare_accounts(selected, FIRST, LAST, grouping="DAY")
