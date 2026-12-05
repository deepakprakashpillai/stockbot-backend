from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.application.live.option_assessment import (
    AssessmentAccount,
    HistoricalBaseline,
    assess_accounts,
    basket_signature,
)
from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint
from app.domain.live.option_execution import OptionAccount
from tests.live.test_option_execution import NOW
from tests.live.test_option_period_reporting import overnight
from tests.live.test_option_strategy import binding_for


def sample(count=1):
    binding = binding_for()
    members, baselines = [], []
    for _ in range(count):
        account = overnight()
        trade = account.trades[0]
        entry = trade.entry
        members.append(
            AssessmentAccount(uuid4(), binding, OptionExecutionCheckpoint(account, None))
        )
        baselines.append(
            HistoricalBaseline(
                position_id=entry.request.position_id,
                entry_day=entry.at.date(),
                expiry=binding.scope.expiry,
                basket_hash=basket_signature(entry),
                policy_hash=binding.policy_hash,
                baseline_version="aligned-test-v1",
                source_reference="controlled historical file",
                source_sha256="b" * 64,
                timing="COMPLETED_CANDLE_CAUSAL",
                entry_cash_points=entry.cash_flow / 65,
                exit_cost_points=-trade.exit.cash_flow / 65,
                net_pnl_inr=trade.net_pnl,
            )
        )
    return members, baselines


def test_twelve_aligned_positions_meet_execution_criteria_but_do_not_count_fixture_trial():
    members, baselines = sample(12)
    result = assess_accounts(members, baselines)
    assert result["criteria_met"] and not result["counted_trial"]
    assert result["live_acceptance_status"] == "CONTROLLED_ONLY"
    assert result["completed_trades"] == result["entry_signals"] == 12
    assert result["mean_paper_minus_backtest_pnl_inr"] == 0
    assert not result["profitability_is_execution_pass_criterion"]


def test_missing_history_exposes_match_keys_without_assuming_pass():
    members, _ = sample()
    result = assess_accounts(members, [])
    assert not result["criteria_met"] and len(result["unmatched"]) == 1
    assert result["criteria"]["historical_alignment"] == "PENDING"
    assert result["mean_paper_minus_backtest_pnl_inr"] is None
    assert result["unmatched"][0]["basket_hash"] == basket_signature(
        members[0].execution.account.trades[0].entry
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("basket_hash", "0" * 64),
        ("policy_hash", "0" * 64),
        ("entry_day", NOW.date().replace(day=29)),
    ],
)
def test_mismatched_inputs_are_reported_instead_of_paired(field, value):
    members, baselines = sample()
    result = assess_accounts(members, [baselines[0].model_copy(update={field: value})])
    assert not result["matched"] and len(result["mismatched"]) == 1
    assert not result["criteria_met"]


def test_unfilled_exit_remains_in_denominator_and_retries_are_one_signal():
    members, _ = sample()
    trade = members[0].execution.account.trades[0]
    from tests.live.test_option_execution import attempt

    pending = replace(attempt(), request=trade.exit.request)
    execution = OptionExecutionCheckpoint(
        OptionAccount().apply(trade.entry), pending, entry_signal_id=trade.entry.request.position_id
    )
    result = assess_accounts([replace(members[0], execution=execution)], [])
    assert result["entry_signals"] == result["filled_entries"] == 1
    assert list(result["quote_exit_delays"].values()) == [None]
    assert result["criteria"]["all_exits_within_300_seconds"] == "FAIL"


def test_mean_pnl_tolerance_boundary_is_exact_and_negative_baseline_is_not_rejected():
    members, baselines = sample(12)
    rows = [row.model_copy(update={"net_pnl_inr": row.net_pnl_inr - 300}) for row in baselines]
    assert assess_accounts(members, rows)["criteria"]["mean_pnl_delta"] == "PASS"
    rows[0] = rows[0].model_copy(update={"net_pnl_inr": rows[0].net_pnl_inr - Decimal("0.01")})
    assert assess_accounts(members, rows)["criteria"]["mean_pnl_delta"] == "FAIL"


@pytest.mark.parametrize("cause", ["version", "duplicate", "duplicate_baseline", "unused_baseline"])
def test_version_isolation_and_duplicate_or_unmatched_baselines(cause):
    members, baselines = sample(2)
    if cause == "version":
        members[1] = replace(
            members[1],
            binding=members[1].binding.model_copy(update={"parameter_version_id": uuid4()}),
        )
    elif cause == "duplicate":
        members = [members[0], members[0]]
    elif cause == "duplicate_baseline":
        baselines = [baselines[0], baselines[0]]
    else:
        baselines[0] = baselines[0].model_copy(update={"position_id": uuid4()})
        result = assess_accounts(members, baselines)
        assert len(result["unused_baseline_position_ids"]) == 1 and not result["criteria_met"]
        return
    with pytest.raises(ValueError):
        assess_accounts(members, baselines)


def test_nonfinite_historical_values_are_rejected():
    _, rows = sample()
    with pytest.raises(ValidationError):
        HistoricalBaseline.model_validate({**rows[0].model_dump(), "net_pnl_inr": "NaN"})


def test_missing_inputs_before_basket_creation_remain_one_unfilled_signal():
    binding = binding_for()
    member = AssessmentAccount(
        uuid4(), binding, OptionExecutionCheckpoint(OptionAccount(), None), uuid4(), "SKIP_DATA"
    )
    result = assess_accounts([member], [])
    assert result["entry_signals"] == 1 and result["filled_entries"] == 0
    assert result["criteria"]["entry_fill_rate"] == "FAIL"
    assert result["pre_execution_skips"][0]["reason"] == "SKIP_DATA"
