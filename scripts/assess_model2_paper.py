"""Assess a separately matched Model 2 paper/backtest evidence file offline."""

import argparse
import sys
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from app.domain.live.values import canonical_json


class PairedTrade(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paper_entry_credit_points: Decimal
    backtest_entry_credit_points: Decimal
    paper_exit_debit_points: Decimal
    backtest_exit_debit_points: Decimal
    paper_net_pnl_inr: Decimal
    backtest_net_pnl_inr: Decimal


class AssessmentEvidence(BaseModel):
    """Use one ID per entry signal and one ID per triggered exit."""

    model_config = ConfigDict(extra="forbid")

    # 15:20 and 15:25 together produce a single filled or unfilled result.
    entry_signals: dict[str, StrictBool]
    # A still-open exit has a null fill delay and remains in the denominator.
    exit_delay_seconds: dict[str, Decimal | None]
    # Match the same dates and settings before supplying rows, keyed by exit ID.
    paired_trades: dict[str, PairedTrade] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_evidence(self) -> "AssessmentEvidence":
        if any(delay is not None and delay < 0 for delay in self.exit_delay_seconds.values()):
            raise ValueError("Exit delay cannot be negative")
        if any(self.exit_delay_seconds.get(exit_id) is None for exit_id in self.paired_trades):
            raise ValueError("Each paired trade must refer to a filled exit")
        return self


def assess(evidence: AssessmentEvidence) -> dict[str, object]:
    entries = evidence.entry_signals
    exits = evidence.exit_delay_seconds
    paired = list(evidence.paired_trades.values())
    filled_entries = sum(entries.values())
    filled_exits = sum(delay is not None for delay in exits.values())
    unmatched = sorted(
        exit_id
        for exit_id, delay in exits.items()
        if delay is not None and exit_id not in evidence.paired_trades
    )
    within_minute = sum(delay is not None and delay <= 60 for delay in exits.values())
    late = sorted(exit_id for exit_id, delay in exits.items() if delay is not None and delay > 300)
    count = len(paired)
    paper_credit = sum((trade.paper_entry_credit_points for trade in paired), Decimal(0))
    backtest_credit = sum((trade.backtest_entry_credit_points for trade in paired), Decimal(0))
    exit_excess = sum(
        (trade.paper_exit_debit_points - trade.backtest_exit_debit_points for trade in paired),
        Decimal(0),
    )
    exit_allowance = sum(
        (max(Decimal("0.10") * trade.backtest_exit_debit_points, Decimal(2)) for trade in paired),
        Decimal(0),
    )
    pnl_delta = sum(
        (trade.paper_net_pnl_inr - trade.backtest_net_pnl_inr for trade in paired), Decimal(0)
    )
    checks = {
        "minimum_paired_trades": count >= 12,
        "entry_credit": bool(count) and paper_credit >= backtest_credit * Decimal("0.90"),
        "exit_cost": bool(count) and exit_excess <= exit_allowance,
        "mean_pnl_delta": bool(count) and abs(pnl_delta) <= 300 * count,
        "entry_fill_rate": bool(entries) and filled_entries * 10 >= len(entries) * 9,
        "exit_within_one_minute": bool(exits) and within_minute * 10 >= len(exits) * 9,
        "all_exits_within_five_minutes": bool(exits) and filled_exits == len(exits) and not late,
    }
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "paired_trades": count,
        "entry_signals": len(entries),
        "filled_entries": filled_entries,
        "exit_signals": len(exits),
        "filled_exits": filled_exits,
        "exits_within_one_minute": within_minute,
        "late_exit_ids": late,
        "unmatched_filled_exit_ids": unmatched,
        "unfilled_exit_ids": sorted(exit_id for exit_id, delay in exits.items() if delay is None),
        "mean_exit_cost_excess_points": exit_excess / count if count else None,
        "mean_exit_cost_allowance_points": exit_allowance / count if count else None,
        "mean_paper_minus_backtest_pnl_inr": pnl_delta / count if count else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    evidence = AssessmentEvidence.model_validate_json(args.evidence.read_bytes())
    result = assess(evidence)
    sys.stdout.buffer.write(canonical_json(result) + b"\n")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
