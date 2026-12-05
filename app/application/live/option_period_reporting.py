"""IST activity periods: realization and ledger cash movement are different measures."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal

from app.domain.live.option_execution import OptionAccount
from app.domain.model2.market import EXCHANGE_ZONE

Grouping = Literal["DAY", "ISO_WEEK"]
MAX_PERIOD_DAYS = 366


def period_bounds(first: date, last: date) -> tuple[datetime, datetime]:
    if last < first or last == date.max or (last - first).days >= MAX_PERIOD_DAYS:
        raise ValueError("Select an ordered period of at most 366 days")
    return datetime.combine(first, time(), EXCHANGE_ZONE), datetime.combine(
        last + timedelta(days=1), time(), EXCHANGE_ZONE
    )


def activity_period(
    account: OptionAccount, first: date, last: date, *, grouping: Grouping = "DAY"
) -> dict[str, Any]:
    start, end = period_bounds(first, last)
    if grouping not in {"DAY", "ISO_WEEK"}:
        raise ValueError("Unknown period grouping")
    names = ("cash_flow", "entry_cash_flow", "realized_gross", "realized_fees", "realized_net")
    totals: dict[str, Any] = {name: Decimal(0) for name in names}
    totals.update(quote_closed_count=0, official_settlement_count=0)
    buckets: dict[date, dict[str, Any]] = {}
    for n in range((last - first).days + 1):
        day = first + timedelta(days=n)
        key = day if grouping == "DAY" else day - timedelta(days=day.weekday())
        if key not in buckets:
            buckets[key] = {
                **totals,
                "bucket_start": key,
                "included_from_day": day,
                "included_to_day": day,
            }
        else:
            buckets[key]["included_to_day"] = day

    def accumulate(at: datetime, **amounts: Any) -> None:
        if start <= at < end:
            day = at.astimezone(EXCHANGE_ZONE).date()
            key = day if grouping == "DAY" else day - timedelta(days=day.weekday())
            for name, amount in amounts.items():
                totals[name] += amount
                buckets[key][name] += amount

    closed: list[dict[str, Any]] = []
    for trade in account.trades:
        entry, exit = trade.entry, trade.exit
        accumulate(entry.at, cash_flow=entry.cash_flow, entry_cash_flow=entry.cash_flow)
        accumulate(
            exit.at,
            cash_flow=exit.cash_flow - trade.fees,
            realized_gross=trade.net_pnl + trade.fees,
            realized_fees=trade.fees,
            realized_net=trade.net_pnl,
            quote_closed_count=1,
        )
        if start <= exit.at < end:
            closed.append(
                {
                    "position_id": entry.request.position_id,
                    "method": "QUOTE_EXIT",
                    "entry_at": entry.at,
                    "realized_at": exit.at,
                    "entry_cash": entry.cash_flow,
                    "closing_cash": exit.cash_flow,
                    "fees": trade.fees,
                    "gross": trade.net_pnl + trade.fees,
                    "net": trade.net_pnl,
                    "entry_source_sequence": entry.final.cut.sequence,
                    "exit_source_sequence": exit.final.cut.sequence,
                    "official_evidence": None,
                }
            )
    for settled in account.settlements:
        entry, result = settled.entry, settled.result
        accumulate(entry.at, cash_flow=entry.cash_flow, entry_cash_flow=entry.cash_flow)
        accumulate(
            result.applied_at,
            cash_flow=result.cash_flow - result.fees,
            realized_gross=result.net_pnl + result.fees,
            realized_fees=result.fees,
            realized_net=result.net_pnl,
            official_settlement_count=1,
        )
        if start <= result.applied_at < end:
            closed.append(
                {
                    "position_id": entry.request.position_id,
                    "method": "OFFICIAL_SETTLEMENT",
                    "entry_at": entry.at,
                    "realized_at": result.applied_at,
                    "entry_cash": entry.cash_flow,
                    "closing_cash": result.cash_flow,
                    "fees": result.fees,
                    "gross": result.net_pnl + result.fees,
                    "net": result.net_pnl,
                    "entry_source_sequence": entry.final.cut.sequence,
                    "exit_source_sequence": None,
                    "official_evidence": result.evidence.model_dump(mode="json"),
                }
            )
    if account.entry:
        accumulate(
            account.entry.at,
            cash_flow=account.entry.cash_flow,
            entry_cash_flow=account.entry.cash_flow,
        )
    return {
        "from_day": first,
        "to_day": last,
        "group_by": grouping,
        "totals": totals,
        "buckets": list(buckets.values()),
        "closed_trades": sorted(
            closed, key=lambda row: (row["realized_at"], str(row["position_id"]))
        ),
    }


def expiry_period(account: OptionAccount, expiry: date) -> tuple[date, date]:
    stamps = [expiry]
    for trade in account.trades:
        stamps.extend(
            (
                trade.entry.at.astimezone(EXCHANGE_ZONE).date(),
                trade.exit.at.astimezone(EXCHANGE_ZONE).date(),
            )
        )
    for settled in account.settlements:
        stamps.extend(
            (
                settled.entry.at.astimezone(EXCHANGE_ZONE).date(),
                settled.result.applied_at.astimezone(EXCHANGE_ZONE).date(),
            )
        )
    if account.entry:
        stamps.append(account.entry.at.astimezone(EXCHANGE_ZONE).date())
    return min(stamps), max(stamps)
