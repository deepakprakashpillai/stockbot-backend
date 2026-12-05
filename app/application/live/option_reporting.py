"""Exact report reconciliation; open entry cash is never realized profit."""

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import uuid5

from app.domain.live.algorithm import IntentAction
from app.domain.live.errors import LiveDomainError
from app.domain.live.option_execution import OptionAccount, OptionFill
from app.domain.live.option_strategy import OptionPosition, PositionStatus


@dataclass(frozen=True, slots=True)
class ReportTotals:
    initialized: bool
    cash: Decimal | None
    realized_gross: Decimal
    realized_fees: Decimal
    realized_net: Decimal
    held_entry_cash: Decimal


def expected_records(
    account: OptionAccount,
    position: OptionPosition | None,
) -> dict[str, list[dict[str, Any]]]:
    records: dict[str, list[dict[str, Any]]] = {
        "fills": [],
        "ledger": [],
        "positions": [],
        "settlements": [],
    }

    def add_fill(fill: OptionFill, fee: Decimal) -> None:
        amounts = []
        for ordinal, (leg, price, before, after) in enumerate(
            zip(
                fill.request.basket.legs,
                fill.prices,
                fill.initial.readings,
                fill.final.readings,
                strict=True,
            )
        ):
            buying = (leg.side == "BUY") == (fill.request.action == IntentAction.ENTRY)
            source = (
                before
                if (before.price >= after.price if buying else before.price <= after.price)
                else after
            )
            records["fills"].append(
                {
                    "intent_id": fill.request.id,
                    "leg_ordinal": ordinal,
                    "instrument_key": leg.key,
                    "side": "BUY" if buying else "SELL",
                    "units": leg.lot_size,
                    "price": price,
                    "stream_id": fill.final.cut.stream_id,
                    "book_sequence": source.input_sequence,
                    "observed_at": source.received_at,
                    "filled_at": fill.at,
                    "simulator_version": "stockbot.option-paper.v1",
                }
            )
            amounts.append(price * leg.lot_size * (-1 if buying else 1))
        for ordinal, amount in enumerate((*amounts, -fee)):
            records["ledger"].append(
                {
                    "intent_id": fill.request.id,
                    "settlement_id": None,
                    "ordinal": ordinal,
                    "kind": "FEE" if ordinal == len(amounts) else "CASH_FLOW",
                    "amount": amount,
                }
            )

    for trade in account.trades:
        add_fill(trade.entry, Decimal(0))
        add_fill(trade.exit, trade.fees)
        records["positions"].append(
            {
                "id": trade.entry.request.position_id,
                "entry_intent_id": trade.entry.request.id,
                "exit_intent_id": trade.exit.request.id,
                "settlement_id": None,
                "status": "CLOSED",
                "realized_gross": trade.net_pnl + trade.fees,
                "realized_net": trade.net_pnl,
            }
        )
    for settled in account.settlements:
        add_fill(settled.entry, Decimal(0))
        result = settled.result
        settlement_id = uuid5(result.position_id, "official-settlement")
        records["positions"].append(
            {
                "id": result.position_id,
                "entry_intent_id": settled.entry.request.id,
                "exit_intent_id": None,
                "settlement_id": settlement_id,
                "status": "CLOSED",
                "realized_gross": result.net_pnl + result.fees,
                "realized_net": result.net_pnl,
            }
        )
        records["settlements"].append(
            {
                "id": settlement_id,
                "position_id": result.position_id,
                "applied_at": result.applied_at,
                "result": result.model_dump(mode="json"),
            }
        )
        for ordinal, amount in enumerate((*result.leg_cash_flows, -result.fees)):
            records["ledger"].append(
                {
                    "intent_id": None,
                    "settlement_id": settlement_id,
                    "ordinal": ordinal,
                    "kind": "FEE" if ordinal == len(result.leg_cash_flows) else "CASH_FLOW",
                    "amount": amount,
                }
            )
    if account.entry is not None:
        entry = account.entry
        if (
            position is None
            or position.id != entry.request.position_id
            or position.basket != entry.request.basket
        ):
            raise LiveDomainError("Report held position differs from its account")
        add_fill(entry, Decimal(0))
        records["positions"].append(
            {
                "id": position.id,
                "entry_intent_id": entry.request.id,
                "exit_intent_id": None,
                "settlement_id": None,
                "status": "UNRESOLVED" if position.status == PositionStatus.UNRESOLVED else "OPEN",
                "realized_gross": None,
                "realized_net": None,
            }
        )
    elif position is not None:
        raise LiveDomainError("Report position has no held entry")
    return records


def reconcile_report(
    account: OptionAccount,
    position: OptionPosition | None,
    capital: Decimal,
    persisted_account: Mapping[str, Any] | None,
    records: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    pending_request: bool,
) -> ReportTotals:
    expected = expected_records(account, position)

    def freeze(value: Any) -> Any:
        if isinstance(value, Mapping):
            return tuple(sorted((key, freeze(item)) for key, item in value.items()))
        if isinstance(value, (list, tuple)):
            return tuple(freeze(item) for item in value)
        return value

    for kind, required in expected.items():
        actual = records[kind]
        # Compare complete multisets, including duplicate counts, without relying
        # on SQL row ordering or collapsing identities into a dictionary.
        keys = set(required[0]) if required else set()
        actual_rows = Counter(freeze({key: row[key] for key in keys}) for row in actual)
        if actual_rows != Counter(freeze(row) for row in required):
            raise LiveDomainError("Report evidence differs from its saved execution account")
    net = sum((t.net_pnl for t in account.trades), Decimal(0)) + sum(
        (t.result.net_pnl for t in account.settlements), Decimal(0)
    )
    fees = sum((t.fees for t in account.trades), Decimal(0)) + sum(
        (t.result.fees for t in account.settlements), Decimal(0)
    )
    held = account.entry.cash_flow if account.entry else Decimal(0)
    if persisted_account is None:
        if any(expected.values()) or pending_request:
            raise LiveDomainError("Report execution account is missing")
        return ReportTotals(False, None, net + fees, fees, net, held)
    cash = persisted_account["cash"]
    ledger_total = sum((row["amount"] for row in records["ledger"]), Decimal(0))
    if (
        persisted_account["currency"] != "INR"
        or persisted_account["starting_capital"] != capital
        or cash != capital + net + held
        or cash - capital != ledger_total
    ):
        raise LiveDomainError("Report cash and append-only ledger do not reconcile")
    return ReportTotals(True, cash, net + fees, fees, net, held)


ASSUMED_MARGIN_MULTIPLE = Decimal("1.5")


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        return None
    return number if number.is_finite() and number > 0 else None


def open_margin_report(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """D06: total margin over every simulated position open at the report's end of day.

    Each row carries the entry journal's ``outputs`` (``margin``/``margin_basis``/
    ``maximum_loss``) with its trial identity. A recorded margin is used as is. Without one,
    the ASSUMED margin is the recorded maximum loss x 1.5; with neither it is missing and
    listed, never invented. ``complete`` is false while any open position lacks a margin.
    """
    positions: list[dict[str, Any]] = []
    total = Decimal(0)
    by_basis: dict[str, Decimal] = {}
    missing = 0
    for row in rows:
        outputs = row.get("outputs") or {}
        margin, basis, source = _decimal(outputs.get("margin")), None, "RECORDED"
        if margin is not None:
            basis = str(outputs.get("margin_basis") or "PROVIDER")
        else:
            loss = _decimal(outputs.get("maximum_loss"))
            if loss is not None:
                margin, basis, source = loss * ASSUMED_MARGIN_MULTIPLE, "ASSUMED", "DERIVED"
            else:
                source = "MISSING"
        if margin is None:
            missing += 1
        else:
            total += margin
            by_basis[str(basis)] = by_basis.get(str(basis), Decimal(0)) + margin
        positions.append(
            {
                "trial_id": row["trial_id"],
                "position_id": row["position_id"],
                "model": row["model"],
                "index": row["index"],
                "margin": margin,
                "margin_basis": basis,
                "margin_source": source,
            }
        )
    positions.sort(key=lambda item: (item["model"], item["index"], str(item["position_id"])))
    return {
        "total_margin": total,
        "currency": "INR",
        "open_position_count": len(positions),
        "missing_margin_count": missing,
        "complete": missing == 0,
        "by_basis": by_basis,
        "positions": positions,
    }
