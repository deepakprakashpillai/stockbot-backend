"""Fixture account transitions over committed journal evidence."""

from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid5

from app.domain.live.algorithm import IntentAction
from app.domain.live.paper import FixturePaperPolicy, Intent, Leg, Side


def fixture_intent(
    session_id: UUID,
    sequence: int,
    action: IntentAction,
    sides: tuple[Leg, ...],
    *,
    at: object,
    policy: FixturePaperPolicy,
    position_id: UUID | None,
) -> Intent:
    from datetime import datetime

    if not isinstance(at, datetime):
        raise TypeError("An intent requires committed observation time")
    request_id = uuid5(session_id, f"{sequence}:{action.value}")
    if action == IntentAction.EXIT:
        if position_id is None:
            raise ValueError("Cannot build an exit without an open position")
        sides = tuple(
            Leg(item.key, Side.SELL if item.side == Side.BUY else Side.BUY, item.units)
            for item in sides
        )
    else:
        position_id = uuid5(request_id, "position")
    return Intent(
        request_id,
        position_id,
        action,
        sides,
        sequence,
        at + timedelta(milliseconds=policy.intent_lifetime_ms),
    )


def report_paper(
    starting_capital: Decimal,
    cash: Decimal,
    ledger_total: Decimal,
    *,
    realized_gross: Decimal,
    realized_net: Decimal,
    closed: int,
    opened: int,
    unresolved: int,
    liquidation: Decimal | None = None,
) -> dict[str, object]:
    equity = (
        cash + liquidation
        if liquidation is not None
        else (cash if opened == unresolved == 0 else None)
    )
    return {
        "simulated": True,
        "actual_execution": False,
        "currency": "INR",
        "starting_capital": str(starting_capital),
        "cash": str(cash),
        "equity": str(equity) if equity is not None else None,
        "reconciled": starting_capital + ledger_total == cash,
        "realized_gross": str(realized_gross),
        "realized_net": str(realized_net),
        "closed_positions": closed,
        "open_positions": opened,
        "unresolved_positions": unresolved,
    }
