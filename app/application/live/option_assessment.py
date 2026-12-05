"""Execution assessment from reconciled accounts and explicitly aligned baselines."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint
from app.domain.live.algorithm import IntentAction
from app.domain.live.baseline_pauses import BaselineCycle, ReplayedCycle, replay_baseline_pauses
from app.domain.live.option_execution import OptionFill
from app.domain.live.option_strategy import OptionModel, StrategyBinding
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE


class HistoricalBaseline(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    position_id: UUID
    entry_day: date
    expiry: date
    basket_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    baseline_version: str = Field(min_length=1, max_length=200)
    source_reference: str = Field(min_length=1, max_length=500)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    timing: Literal["COMPLETED_CANDLE_CAUSAL"]
    entry_cash_points: Decimal
    exit_cost_points: Decimal | None
    net_pnl_inr: Decimal
    spot: Decimal | None = Field(default=None, gt=0)
    # Partner D04: lets the comparison replay apply the Rs 12,500 skip and the pauses.
    maximum_loss_inr: Decimal | None = Field(default=None, gt=0)

    def dump(self) -> dict[str, Any]:
        """Serialize; an absent maximum loss is omitted so earlier baselines hash unchanged."""
        return self.model_dump(
            mode="json", exclude=None if self.maximum_loss_inr is not None else {"maximum_loss_inr"}
        )


@dataclass(frozen=True)
class AssessmentAccount:
    trial_id: UUID
    binding: StrategyBinding
    execution: OptionExecutionCheckpoint
    strategy_signal_id: UUID | None = None
    pre_execution_reason: str | None = None


def basket_signature(fill: OptionFill) -> str:
    return canonical_hash(
        sorted(
            [
                {
                    "expiry": leg.expiry.isoformat(),
                    "strike": format(leg.strike.normalize(), "f"),
                    "type": leg.option_type,
                    "side": leg.side,
                    "units": leg.lot_size,
                }
                for leg in fill.request.basket.legs
            ],
            key=lambda row: (str(row["type"]), str(row["side"]), str(row["strike"])),
        )
    )


def delay_seconds(fill: OptionFill) -> Decimal:
    return Decimal((fill.at - fill.trigger_at) // timedelta(microseconds=1)) / 1_000_000


PARTNER_POLICY_MARK = "partner-2026-12-05"


def _skip_reason(member: AssessmentAccount) -> str | None:
    state = member.execution
    if state.account.trades or state.account.settlements or state.account.entry:
        return None
    assessment = state.entry_assessment
    return member.pre_execution_reason or (assessment.rejection if assessment else None)


def matched_baseline_pauses(
    members: list[AssessmentAccount], baselines: list[HistoricalBaseline]
) -> tuple[list[ReplayedCycle], dict[UUID, str]]:
    """Replay the baseline through the partner pauses; map paused positions paper also skipped."""
    binding = members[0].binding
    if PARTNER_POLICY_MARK not in binding.policy_version or not baselines:
        return [], {}
    verdicts = replay_baseline_pauses(
        [
            BaselineCycle(
                str(row.position_id),
                binding.scope.model.value,
                binding.scope.index.value,
                row.entry_day,
                row.expiry,
                row.net_pnl_inr,
                row.maximum_loss_inr,
            )
            for row in baselines
        ]
    )
    paused = [row for row in verdicts if not row.survives]
    skipped = {
        (member.binding.scope.expiry, reason)
        for member in members
        if (reason := _skip_reason(member)) is not None
    }
    matched = {
        UUID(row.cycle.key): row.reason
        for row in paused
        if row.reason is not None and (row.cycle.expiry, row.reason) in skipped
    }
    return paused, matched


def assess_accounts(
    members: list[AssessmentAccount], baselines: list[HistoricalBaseline]
) -> dict[str, Any]:
    if not 1 <= len(members) <= 100 or len({row.trial_id for row in members}) != len(members):
        raise ValueError("Select unique assessment sessions")
    identities = {
        (
            row.binding.scope.owner,
            row.binding.scope.model,
            row.binding.scope.index,
            row.binding.scope.configuration,
            row.binding.scope.shadow,
            row.binding.code_version,
            row.binding.policy_hash,
            row.binding.artifact_hash,
            row.binding.fixture_only,
            row.binding.parameter_version_id,
        )
        for row in members
    }
    if len(identities) != 1:
        raise ValueError("Assess one exact strategy/version/provenance scope at a time")
    indexed = {row.position_id: row for row in baselines}
    if len(indexed) != len(baselines):
        raise ValueError("Duplicate historical position")
    binding = members[0].binding
    paused, paused_matches = matched_baseline_pauses(members, baselines)
    entries: dict[UUID, OptionFill] = {}
    closes: dict[UUID, tuple[OptionFill | None, Decimal]] = {}
    signals: set[tuple[UUID, str]] = set()
    exits: dict[UUID, Decimal | None] = {}
    settlement_count = 0
    pre_execution_skips: list[dict[str, str]] = []
    for member in members:
        state, account = member.execution, member.execution.account
        fills = [trade.entry for trade in account.trades] + [
            trade.entry for trade in account.settlements
        ]
        if account.entry:
            fills.append(account.entry)
        signal_id = (
            member.strategy_signal_id
            or state.entry_signal_id
            or (fills[0].request.position_id if fills else None)
        )
        if signal_id:
            signals.add((member.trial_id, str(signal_id)))
        if member.pre_execution_reason and not fills:
            pre_execution_skips.append(
                {"trial_id": str(member.trial_id), "reason": member.pre_execution_reason}
            )
        for entry in fills:
            if entry.request.position_id in entries:
                raise ValueError("Repeated paper position")
            entries[entry.request.position_id] = entry
        for trade in account.trades:
            pid = trade.entry.request.position_id
            closes[pid] = (trade.exit, trade.net_pnl)
            exits[pid] = delay_seconds(trade.exit)
        for settled in account.settlements:
            closes[settled.entry.request.position_id] = (None, settled.result.net_pnl)
            settlement_count += 1
        pending = (
            state.attempt.request
            if state.attempt
            else state.pending.request
            if state.pending
            else None
        )
        if pending and pending.action == IntentAction.EXIT:
            exits.setdefault(pending.position_id, None)
    unmatched: list[dict[str, Any]] = []
    matched: list[dict[str, Any]] = []
    mismatched: list[dict[str, Any]] = []
    for pid, (exit_fill, net) in closes.items():
        entry, baseline = entries[pid], indexed.get(pid)
        expected = {
            "position_id": str(pid),
            "entry_day": entry.at.astimezone(EXCHANGE_ZONE).date().isoformat(),
            "expiry": entry.request.basket.legs[0].expiry.isoformat(),
            "basket_hash": basket_signature(entry),
            "policy_hash": binding.policy_hash,
        }
        if baseline is None:
            unmatched.append(expected)
            continue
        if (
            (
                baseline.entry_day.isoformat(),
                baseline.expiry.isoformat(),
                baseline.basket_hash,
                baseline.policy_hash,
            )
            != (
                expected["entry_day"],
                expected["expiry"],
                expected["basket_hash"],
                expected["policy_hash"],
            )
            or (exit_fill is not None and baseline.exit_cost_points is None)
            or (
                binding.scope.index.value != "NIFTY"
                and exit_fill is not None
                and baseline.spot is None
            )
        ):
            mismatched.append(expected)
            continue
        units = entry.request.basket.legs[0].lot_size
        matched.append(
            {
                **expected,
                "paper_entry_cash_points": entry.cash_flow / units,
                "paper_exit_cost_points": -exit_fill.cash_flow / units if exit_fill else None,
                "paper_net_pnl_inr": net,
                "baseline": baseline.dump(),
            }
        )
    unused = sorted(
        str(pid) for pid in set(indexed) - set(closes) - set(paused_matches)
    )  # a baseline trade the same pause rules skip, and paper also skipped, is not unused
    delta = sum(
        (
            row["paper_net_pnl_inr"] - indexed[UUID(row["position_id"])].net_pnl_inr
            for row in matched
        ),
        Decimal(0),
    )
    credit_rows = [row for row in matched if binding.scope.model != OptionModel.MONTHLY_HEDGE]
    costs = [row for row in matched if row["paper_exit_cost_points"] is not None]
    credit_ok = all(
        indexed[UUID(row["position_id"])].entry_cash_points > 0 for row in credit_rows
    ) and sum((row["paper_entry_cash_points"] for row in credit_rows), Decimal(0)) >= sum(
        (indexed[UUID(row["position_id"])].entry_cash_points for row in credit_rows), Decimal(0)
    ) * Decimal("0.90")
    cost_excess, allowance = Decimal(0), Decimal(0)
    for row in costs:
        base = indexed[UUID(row["position_id"])]
        assert base.exit_cost_points is not None
        cost_excess += row["paper_exit_cost_points"] - base.exit_cost_points
        if binding.scope.index.value != "NIFTY" and base.spot is None:
            raise ValueError("Scaled cost allowance requires matched spot")
        floor = (
            Decimal(2)
            if binding.scope.index.value == "NIFTY"
            else Decimal("0.00008") * (base.spot or Decimal(0))
        )
        allowance += max(Decimal("0.10") * abs(base.exit_cost_points), floor)

    def check(value: bool, present: bool = True) -> str:
        return "PASS" if value else "FAIL" if present else "PENDING"

    complete_matching = bool(closes) and not unmatched and not mismatched and not unused
    criteria = {
        "minimum_completed_trades": check(len(closes) >= 12, bool(closes)),
        "entry_fill_rate": check(
            bool(signals) and len(entries) * 10 >= len(signals) * 9, bool(signals)
        ),
        "historical_alignment": check(complete_matching, bool(baselines)),
        "entry_credit": "NOT_APPLICABLE"
        if binding.scope.model == OptionModel.MONTHLY_HEDGE
        else check(complete_matching and credit_ok, bool(credit_rows)),
        "exit_cost": check(complete_matching and cost_excess <= allowance, bool(costs))
        if exits
        else "NOT_APPLICABLE",
        "mean_pnl_delta": check(
            complete_matching and abs(delta) <= 300 * len(matched), bool(matched)
        ),
        "exits_within_60_seconds": check(
            bool(exits)
            and sum(value is not None and value <= 60 for value in exits.values()) * 10
            >= len(exits) * 9,
            bool(exits),
        )
        if exits
        else "NOT_APPLICABLE",
        "all_exits_within_300_seconds": check(
            all(value is not None and value <= 300 for value in exits.values()), bool(exits)
        )
        if exits
        else "NOT_APPLICABLE",
        "official_settlement_reconciliation": "PASS" if settlement_count else "NOT_APPLICABLE",
    }
    return {
        "scope": binding.scope.model_dump(mode="json"),
        "fixture_only": binding.fixture_only,
        "counted_trial": False,
        "criteria": criteria,
        "criteria_met": all(value in {"PASS", "NOT_APPLICABLE"} for value in criteria.values()),
        "live_acceptance_status": "CONTROLLED_ONLY"
        if binding.fixture_only
        else "MEASUREMENT_AND_COUNTED_POLICY_ACCEPTANCE_REQUIRED",
        "baseline_provenance": "CLIENT_DECLARED_SOURCE_IDENTITIES_NOT_INDEPENDENTLY_VERIFIED",
        "baseline_bundle_hash": canonical_hash([row.dump() for row in baselines]),
        "entry_signal_basis": "ONE_OBSERVED_STRATEGY_CYCLE_INCLUDING_PRE_EXECUTION_SKIPS",
        "pre_execution_skips": pre_execution_skips,
        "entry_delays": {
            str(pid): {
                "trigger_to_first_qualified_seconds": Decimal(
                    (fill.initial.cut.available_at - fill.trigger_at) // timedelta(microseconds=1)
                )
                / 1_000_000,
                "trigger_to_fill_seconds": delay_seconds(fill),
            }
            for pid, fill in entries.items()
        },
        "entry_signals": len(signals),
        "filled_entries": len(entries),
        "completed_trades": len(closes),
        "official_settlements": settlement_count,
        "quote_exit_delays": {str(key): value for key, value in exits.items()},
        "matched": matched,
        "unmatched": unmatched,
        "mismatched": mismatched,
        "unused_baseline_position_ids": unused,
        **(
            {
                "baseline_pauses": {
                    "rules": "PARTNER_D04_SAME_PAUSES_AS_PAPER",
                    "paused": [
                        {
                            "position_id": row.cycle.key,
                            "expiry": row.cycle.expiry.isoformat(),
                            "reason": row.reason,
                            "paper_skipped_same_reason": UUID(row.cycle.key) in paused_matches,
                        }
                        for row in paused
                    ],
                    "matched_count": len(paused_matches),
                },
            }
            if PARTNER_POLICY_MARK in binding.policy_version
            else {}
        ),
        "mean_paper_minus_backtest_pnl_inr": delta / len(matched) if matched else None,
        "mean_exit_cost_excess_points": cost_excess / len(costs) if costs else None,
        "mean_exit_cost_allowance_points": allowance / len(costs) if costs else None,
        "profitability_is_execution_pass_criterion": False,
    }
