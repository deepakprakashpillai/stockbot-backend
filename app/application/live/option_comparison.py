"""Descriptive primary totals; shadows and historical acceptance stay separate."""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from app.application.live.option_period_reporting import Grouping, activity_period
from app.domain.live.option_execution import OptionAccount
from app.domain.live.option_strategy import OptionModel, StrategyScope


@dataclass(frozen=True)
class ComparisonAccount:
    trial_id: UUID
    scope: StrategyScope
    account: OptionAccount


def compare_accounts(
    members: list[ComparisonAccount], first: date, last: date, *, grouping: Grouping
) -> dict[str, Any]:
    if not 2 <= len(members) <= 8 or len({row.trial_id for row in members}) != len(members):
        raise ValueError("Select two to eight unique trials")
    if len({row.scope.owner for row in members}) != 1:
        raise ValueError("Comparison requires one owner")
    if len({row.scope.index for row in members}) != 1:
        raise ValueError("Comparison requires one index")
    reports = {
        row.trial_id: activity_period(row.account, first, last, grouping=grouping)
        for row in members
    }
    empty = activity_period(OptionAccount(), first, last, grouping=grouping)["totals"]

    def amounts(selected: list[ComparisonAccount]) -> dict[str, Any]:
        return {
            key: sum((reports[row.trial_id]["totals"][key] for row in selected), value)
            for key, value in empty.items()
        }

    primary = [row for row in members if not row.scope.shadow]
    model6 = [row for row in primary if row.scope.model == OptionModel.MODEL6]
    hedge = [row for row in primary if row.scope.model == OptionModel.MONTHLY_HEDGE]
    exposure: dict[tuple[Any, ...], dict[str, Any]] = {}
    for member in primary:
        if member.account.entry is None:
            continue
        for leg in member.account.entry.request.basket.legs:
            identity = (member.scope.index, leg.key, leg.expiry, leg.option_type, leg.strike)
            row = exposure.setdefault(
                identity,
                {
                    "index": member.scope.index,
                    "key": leg.key,
                    "expiry": leg.expiry,
                    "option_type": leg.option_type,
                    "strike": leg.strike,
                    "buy_units": 0,
                    "sell_units": 0,
                    "trial_ids": [],
                },
            )
            row["buy_units" if leg.side == "BUY" else "sell_units"] += leg.lot_size
            row["trial_ids"].append(member.trial_id)
    for row in exposure.values():
        row["net_units"] = row["buy_units"] - row["sell_units"]
        row["trial_ids"] = sorted(set(row["trial_ids"]), key=str)
    return {
        "reports": reports,
        "primary_totals": amounts(primary),
        "model6_without_hedge": amounts(model6) if model6 else None,
        "model6_with_hedge": amounts(model6 + hedge) if model6 and hedge else None,
        "selected_primary_hedge_count": len(hedge),
        "primary_open_exposure": [exposure[key] for key in sorted(exposure)],
    }
