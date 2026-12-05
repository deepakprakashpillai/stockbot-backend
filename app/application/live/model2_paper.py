"""Model 2 paper-account transitions over qualified, committed basket checks."""

from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from decimal import Decimal

from app.domain.live.model2_basket import BasketCheck, BasketLeg, PaperLegPrice
from app.domain.model2.approved_specification import decimal_rule
from app.domain.model2.calendar import WeeklyCycle
from app.domain.model2.market import exchange_time
from app.domain.model2.models import CondorSelection, Side
from app.domain.model2.numeric import inr
from app.domain.model2.risk import (
    RiskBudget,
    RiskEntry,
    RiskState,
    prepare_cycle,
    record_priced_result,
    risk_budget,
    round_trip_charges,
)


def paper_legs(selection: CondorSelection, *, closing: bool) -> tuple[BasketLeg, ...]:
    sides = {Side.SELL: Side.BUY, Side.BUY: Side.SELL}
    return tuple(
        BasketLeg(
            leg.contract.contract_id,
            sides[leg.entry_side] if closing else leg.entry_side,
            selection.quantity,
            leg.contract.tick_size,
        )
        for leg in selection.legs
    )


@dataclass(frozen=True, slots=True)
class PaperBasketFill:
    initial: BasketCheck
    recheck: BasketCheck
    legs: tuple[PaperLegPrice, ...]

    @property
    def at(self) -> datetime:
        return self.recheck.cut.available_at

    def cash_flow(self, *, comparison: bool = False) -> Decimal:
        return sum(
            (
                (row.comparison_price if comparison else row.price)
                * row.leg.units
                * (-1 if row.leg.side == Side.BUY else 1)
                for row in self.legs
            ),
            Decimal(0),
        )


def _fill(
    selection: CondorSelection, initial: BasketCheck, recheck: BasketCheck, *, closing: bool
) -> PaperBasketFill:
    basket = initial.basket
    if basket.legs != paper_legs(selection, closing=closing):
        raise ValueError("Paper basket must use the selected contracts, size and sides.")
    prices = basket.price(initial, recheck)
    if not prices:
        raise ValueError("Paper accounting requires two qualifying basket checks.")
    return PaperBasketFill(initial, recheck, prices)


@dataclass(frozen=True, slots=True)
class OpenModel2Position:
    selection: CondorSelection
    entry: PaperBasketFill
    budget: RiskBudget


@dataclass(frozen=True, slots=True)
class ClosedModel2Position:
    position: OpenModel2Position
    exit: PaperBasketFill
    planned_exit_at: datetime
    exit_reason: str
    fees: Decimal
    net_pnl: Decimal
    comparison_net_pnl: Decimal
    risk_entry: RiskEntry


@dataclass(frozen=True, slots=True)
class Model2PaperAccount:
    risk: RiskState
    position: OpenModel2Position | None = None

    def start_cycle(self, cycle: WeeklyCycle) -> tuple["Model2PaperAccount", str | None]:
        if self.position is not None:
            return self, "OPEN_POSITION_BLOCKS_ENTRY"
        decision = prepare_cycle(self.risk, cycle)
        return replace(self, risk=decision.state), decision.reason

    def enter(
        self, selection: CondorSelection, initial: BasketCheck, recheck: BasketCheck
    ) -> tuple["Model2PaperAccount", str | None]:
        if self.position is not None:
            return self, "OPEN_POSITION_BLOCKS_ENTRY"
        if (
            not self.risk.current_cycle_allowed
            or self.risk.current_cycle != selection.cycle
            or self.risk.last_finalized_expiry == selection.cycle.expiry
        ):
            return self, "CYCLE_NOT_ELIGIBLE"
        fill = _fill(selection, initial, recheck, closing=False)
        fill_time = exchange_time(fill.at)
        windows = [
            datetime.combine(selection.cycle.entry_session, attempt, tzinfo=fill_time.tzinfo)
            for attempt in (time(15, 20), time(15, 25))
        ]
        if not any(
            start <= initial.cut.available_at <= fill_time < start + timedelta(minutes=1)
            for start in windows
        ):
            return self, "ENTRY_WINDOW_CLOSED"
        if selection.vix > decimal_rule("maximum_entry_vix_inclusive"):
            return self, "VIX_LIMIT"
        credit = fill.cash_flow() / selection.quantity
        if credit < decimal_rule("minimum_credit_points"):
            return self, "MINIMUM_CREDIT"
        budget = risk_budget(
            Decimal(selection.width) - credit, selection.quantity, self.risk.starting_capital
        )
        if budget.reason is not None:
            return self, budget.reason
        return replace(self, position=OpenModel2Position(selection, fill, budget)), None

    def close(
        self,
        initial: BasketCheck,
        recheck: BasketCheck,
        *,
        planned_exit_at: datetime,
        reason: str,
    ) -> tuple["Model2PaperAccount", ClosedModel2Position]:
        position = self.position
        if position is None:
            raise ValueError("A paper exit requires an open position.")
        fill = _fill(position.selection, initial, recheck, closing=True)
        planned = exchange_time(planned_exit_at)
        initial_at = exchange_time(initial.cut.available_at)
        expiry = position.selection.cycle.expiry
        if (
            not reason.strip()
            or not position.entry.at <= planned <= initial_at < fill.at
            or exchange_time(fill.at).date() not in {position.selection.cycle.entry_session, expiry}
        ):
            raise ValueError("Paper exit must follow its plan and occur within the cycle.")
        fees = round_trip_charges()
        net = inr(position.entry.cash_flow() + fill.cash_flow() - fees)
        comparison = inr(
            position.entry.cash_flow(comparison=True) + fill.cash_flow(comparison=True) - fees
        )
        risk, entry = record_priced_result(self.risk, fill.at, net)
        result = ClosedModel2Position(position, fill, planned, reason, fees, net, comparison, entry)
        return replace(self, risk=risk, position=None), result
