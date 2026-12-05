"""Audit fixes B: scaled Model 4 margin, D06 open margin, baseline pauses, scaled visibility."""

import csv
import io
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from app.application.live.option_assessment import (
    AssessmentAccount,
    HistoricalBaseline,
    assess_accounts,
)
from app.application.live.option_daily_export import write_daily_audit
from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint
from app.application.live.option_reporting import open_margin_report
from app.domain.live.baseline_pauses import BaselineCycle, replay_baseline_pauses
from app.domain.live.option_execution import OptionAccount
from app.domain.live.option_strategy import OptionModel
from tests.live.test_option_strategy import binding_for
from tests.live.test_partner_decisions_d03_d06_scaled import BANK, SENSEX, run_entry

# ------------------------------------------------------------------ item 1


def test_scaled_model4_has_no_margin_skip_but_model2_keeps_it():
    for index in (SENSEX, BANK):
        limits = run_entry(OptionModel.MODEL4, index)[3].request.entry_acceptance
        assert limits.margin_multiple is None and limits.maximum_margin_inr is None
        assert limits.flag_maximum_loss_above_inr == 12500
        limits = run_entry(OptionModel.MODEL2, index)[3].request.entry_acceptance
        assert (limits.margin_multiple, limits.maximum_margin_inr) == (
            Decimal("1.5"),
            Decimal(200000),
        )


# ------------------------------------------------------------------ item 4


def test_r_default_is_a_transition_reason_once_for_scaled_models():
    for model in (OptionModel.MODEL2, OptionModel.MODEL4):
        out = run_entry(model, BANK)[3]
        assert out.reasons.count("R_DEFAULT") == 1


# ------------------------------------------------------------------ item 2


def row(model, index, outputs):
    return {
        "trial_id": uuid4(),
        "position_id": uuid4(),
        "model": model,
        "index": index,
        "outputs": outputs,
    }


def test_open_margin_total_uses_recorded_then_assumed_and_flags_missing():
    report = open_margin_report(
        [
            row("MODEL2", "SENSEX", {"margin": "30000", "margin_basis": "ASSUMED"}),
            row("MODEL4", "BANKNIFTY", {"margin": "10000.5", "margin_basis": "PROVIDER"}),
            row("MODEL4", "NIFTY", {"maximum_loss": "8000"}),
            row("MODEL5", "NIFTY", {}),
        ]
    )
    assert report["total_margin"] == Decimal("52000.5")
    assert report["by_basis"] == {"ASSUMED": Decimal(42000), "PROVIDER": Decimal("10000.5")}
    assert (report["open_position_count"], report["missing_margin_count"]) == (4, 1)
    assert report["complete"] is False
    sources = sorted(p["margin_source"] for p in report["positions"])
    assert sources == ["DERIVED", "MISSING", "RECORDED", "RECORDED"]
    assert open_margin_report([])["total_margin"] == 0


def test_daily_csv_carries_open_margin_rows_and_is_unchanged_without_it():
    scope = {
        "trial_id": "t",
        "model": "MODEL2",
        "index": "SENSEX",
        "configuration": "c",
        "shadow": False,
        "fixture_only": True,
    }
    report = open_margin_report([row("MODEL2", "SENSEX", {"margin": "100", "margin_basis": "X"})])
    plain, extra = io.StringIO(), io.StringIO()
    assert write_daily_audit(plain, [], scope=scope) == 0
    assert write_daily_audit(extra, [], scope=scope, open_margin=report) == 2
    kinds = [r[1] for r in list(csv.reader(io.StringIO(extra.getvalue())))[1:]]
    assert kinds == ["open_margin_total", "open_margin_position"]
    assert "total_margin" in extra.getvalue()


# ------------------------------------------------------------------ item 3

D0 = date(2026, 1, 5)


def cycles(index, pnls, losses=None, *, entry_gap=7):
    return [
        BaselineCycle(
            f"c{n}",
            "MODEL2",
            index,
            D0 + timedelta(days=entry_gap * n),
            D0 + timedelta(days=entry_gap * n + 3),
            Decimal(pnl),
            Decimal(losses[n]) if losses and losses[n] else None,
        )
        for n, pnl in enumerate(pnls)
    ]


def verdicts(rows):
    return [(r.cycle.key, r.survives, r.reason) for r in rows]


def test_three_straight_losses_skip_the_next_two_cycles_and_zero_is_not_a_loss():
    got = verdicts(replay_baseline_pauses(cycles("NIFTY", ["-100"] * 3 + ["50"] * 3)))
    assert got[:3] == [("c0", True, None), ("c1", True, None), ("c2", True, None)]
    assert got[3:5] == [("c3", False, "LOSS_STREAK_PAUSE"), ("c4", False, "LOSS_STREAK_PAUSE")]
    assert got[5] == ("c5", True, None)
    zero = replay_baseline_pauses(cycles("NIFTY", ["-100", "-100", "0", "50"]))
    assert all(r.survives for r in zero)  # zero keeps the streak at two, a win resets it
    three = replay_baseline_pauses(cycles("NIFTY", ["-100", "-100", "0", "-100", "50", "50"]))
    assert [r.survives for r in three] == [True] * 4 + [False, False]


def test_max_loss_daily_and_monthly_limits_skip_for_nifty():
    over = replay_baseline_pauses(cycles("NIFTY", ["10", "10"], ["12501", "12500"]))
    assert verdicts(over) == [("c0", False, "SKIP_MAXLOSS"), ("c1", True, None)]
    # Rs 20,000 monthly: two -10,000 trades in January then the third cycle is paused
    month = replay_baseline_pauses(cycles("NIFTY", ["-10000", "-10000", "10"], entry_gap=4))
    assert month[2].survives is False and month[2].reason == "MONTHLY_LOSS_LIMIT"
    assert month[0].survives and month[1].survives


def test_daily_limit_pauses_a_same_day_follow_up():
    same_day = [
        BaselineCycle("a", "MODEL4", "NIFTY", D0, D0, Decimal("-7500")),
        BaselineCycle(
            "b", "MODEL4", "NIFTY", D0 + timedelta(days=7), D0 + timedelta(days=7), Decimal(1)
        ),
    ]
    assert all(r.survives for r in replay_baseline_pauses(same_day))
    day_two = [
        BaselineCycle("a", "MODEL2", "NIFTY", D0, D0 + timedelta(days=3), Decimal("-7500")),
        BaselineCycle(
            "b", "MODEL2", "NIFTY", D0 + timedelta(days=3), D0 + timedelta(days=6), Decimal(1)
        ),
    ]
    got = verdicts(replay_baseline_pauses(day_two))
    assert got == [("a", True, None), ("b", False, "DAILY_LOSS_LIMIT")]


def test_scaled_indices_are_only_flagged_and_chains_are_independent():
    rows = replay_baseline_pauses(cycles("SENSEX", ["-100"] * 4, ["13000", None, None, None]))
    assert all(r.survives and not r.enforced for r in rows)
    assert rows[0].flags == ("MAXLOSS_OVER",) and rows[3].flags == ("WOULD_PAUSE_STREAK",)
    mixed = replay_baseline_pauses(
        cycles("NIFTY", ["-100"] * 3 + ["1"]) + cycles("BANKNIFTY", ["1"] * 4)
    )
    nifty = [r for r in mixed if r.cycle.index == "NIFTY"]
    assert [r.survives for r in nifty] == [True, True, True, False]
    assert all(r.survives for r in mixed if r.cycle.index == "BANKNIFTY")


BASE = binding_for()


def partner_binding(expiry):
    base = BASE
    return base.model_copy(
        update={
            "policy_version": "model6-nifty-paper-v1-partner-2026-12-05",
            "scope": base.scope.model_copy(update={"expiry": expiry}),
        }
    )


def baseline(pid, entry, expiry, pnl):
    return HistoricalBaseline(
        position_id=pid,
        entry_day=entry,
        expiry=expiry,
        basket_hash="a" * 64,
        policy_hash=BASE.policy_hash,
        baseline_version="v",
        source_reference="r",
        source_sha256="b" * 64,
        timing="COMPLETED_CANDLE_CAUSAL",
        entry_cash_points=Decimal(10),
        exit_cost_points=None,
        net_pnl_inr=Decimal(pnl),
    )


def test_assessment_counts_a_replay_paused_baseline_the_paper_also_skipped_as_matched():
    ids = [uuid4() for _ in range(5)]
    expiries = [D0 + timedelta(days=7 * n + 3) for n in range(5)]
    baselines = [
        baseline(ids[n], D0 + timedelta(days=7 * n), expiries[n], -100 if n < 3 else 5)
        for n in range(5)
    ]

    def member(n, reason):
        return AssessmentAccount(
            uuid4(),
            partner_binding(expiries[n]),
            OptionExecutionCheckpoint(OptionAccount(), None),
            None,
            reason,
        )

    members = [member(0, "SKIP_X"), member(3, "LOSS_STREAK_PAUSE"), member(4, "LOSS_STREAK_PAUSE")]
    out = assess_accounts(members, baselines)
    assert out["baseline_pauses"]["matched_count"] == 2
    assert [p["paper_skipped_same_reason"] for p in out["baseline_pauses"]["paused"]] == [
        True,
        True,
    ]
    unused = set(out["unused_baseline_position_ids"])
    assert str(ids[3]) not in unused and str(ids[4]) not in unused
    assert {str(ids[1]), str(ids[2]), str(ids[0])} <= unused  # paper never traded those
    # paper skipped for a different reason -> not matched
    wrong = assess_accounts([member(3, "SKIP_DATA"), member(4, "SKIP_DATA")], baselines)
    assert wrong["baseline_pauses"]["matched_count"] == 0
    assert str(ids[3]) in wrong["unused_baseline_position_ids"]


def test_assessment_for_non_partner_policy_is_unchanged():
    pid = UUID(int=7)
    binding = binding_for()
    member = AssessmentAccount(
        uuid4(),
        binding,
        OptionExecutionCheckpoint(OptionAccount(), None),
        None,
        "LOSS_STREAK_PAUSE",
    )
    out = assess_accounts([member], [baseline(pid, D0, binding.scope.expiry, 1)])
    assert "baseline_pauses" not in out and out["unused_baseline_position_ids"] == [str(pid)]
    assert "maximum_loss_inr" not in out["baseline_bundle_hash"] and baseline(
        pid, D0, D0, 1
    ).dump().keys().isdisjoint({"maximum_loss_inr"})
