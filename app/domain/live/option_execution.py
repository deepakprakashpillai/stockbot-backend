"""Pure expanded-policy basket attempts and atomic paper-account transitions.

The runtime must call advance for every committed cut, using books rebuilt in
that cut's connection only. Skipping an intervening bad book invalidates the
continuous qualification guarantee. No broker/order API is used here.
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from app.domain.live.algorithm import IntentAction
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.model2_basket import BasketLeg, BookReading, qualify_book
from app.domain.live.option_settlement import SettlementResult
from app.domain.live.option_strategy import BasketRequest, OptionBasket
from app.domain.live.quotes import QuoteField, QuoteView
from app.domain.model2.models import Side
from app.domain.model2.pricing import adverse_fill


@dataclass(frozen=True, slots=True)
class QualifiedBasket:
    cut: InputEnvelope
    readings: tuple[BookReading, ...]
    midpoints: tuple[Decimal, ...] = ()
    spreads: tuple[Decimal, ...] = ()


@dataclass(frozen=True, slots=True)
class OptionFill:
    request: BasketRequest
    trigger_at: datetime
    initial: QualifiedBasket
    final: QualifiedBasket
    prices: tuple[Decimal, ...]

    def __post_init__(self) -> None:
        first, final = self.initial.cut, self.final.cut
        legs = self.request.basket.legs
        if (
            self.trigger_at.utcoffset() is None
            or not self.trigger_at <= first.available_at
            or final.available_at < first.available_at + timedelta(seconds=1)
            or first.sequence >= final.sequence
            or first.stream_id != final.stream_id
            or first.runtime_epoch != final.runtime_epoch
            or first.connection_generation != final.connection_generation
            or len(self.initial.readings) != len(legs)
            or len(self.final.readings) != len(legs)
            or len(self.prices) != len(legs)
        ):
            raise ValueError("Fill requires two complete, causal, same-connection basket checks")
        for leg, before, after, price in zip(
            legs, self.initial.readings, self.final.readings, self.prices, strict=True
        ):
            for reading, cut in ((before, first), (after, final)):
                if (
                    reading.input_sequence > cut.sequence
                    or reading.input_sequence <= 0
                    or reading.received_at.utcoffset() is None
                    or reading.received_at > cut.available_at
                    or not reading.price.is_finite()
                    or reading.price < 0
                ):
                    raise ValueError("Fill contains invalid book evidence")
            buying = (leg.side == "BUY") == (self.request.action == IntentAction.ENTRY)
            reference = max(before.price, after.price) if buying else min(before.price, after.price)
            expected = adverse_fill(
                reference, leg.tick_size, Side.BUY if buying else Side.SELL, Decimal(0)
            )
            if price != expected:
                raise ValueError("Fill price does not match its saved quote checks")

    @property
    def at(self) -> datetime:
        return self.final.cut.available_at

    @property
    def cash_flow(self) -> Decimal:
        closing = self.request.action == IntentAction.EXIT
        return sum(
            (
                price * leg.lot_size * (-1 if (leg.side == "BUY") != closing else 1)
                for leg, price in zip(self.request.basket.legs, self.prices, strict=True)
            ),
            Decimal(0),
        )


@dataclass(frozen=True, slots=True)
class OptionAttempt:
    request: BasketRequest
    activation: InputEnvelope
    trigger_at: datetime
    max_quote_age: timedelta
    scheduled_at: datetime
    attempt_number: int = 1
    initial: QualifiedBasket | None = None
    last_cut: InputEnvelope | None = None
    exit_alerted: bool = False

    def __post_init__(self) -> None:
        if (
            self.activation.kind != InputKind.INTENT_ACTIVATION
            or self.activation.origin != InputOrigin.SYSTEM
            or any(t.utcoffset() is None for t in (self.trigger_at, self.scheduled_at))
            or self.trigger_at > self.activation.available_at
            or self.max_quote_age <= timedelta(0)
            or type(self.attempt_number) is not int
            or self.attempt_number not in (1, 2)
            or (
                self.request.action == IntentAction.ENTRY
                and not self.scheduled_at <= self.activation.available_at < self.deadline
            )
        ):
            raise ValueError("Invalid expanded basket attempt")

    @property
    def deadline(self) -> datetime:
        return self.scheduled_at + timedelta(seconds=60)

    def advance(
        self,
        cut: InputEnvelope,
        books: Mapping[str, QuoteView],
        last_update: InputEnvelope | None,
        *,
        session_ready: bool,
    ) -> "ExecutionStep":
        prior = self.last_cut or self.activation
        if (
            cut.stream_id != prior.stream_id
            or cut.runtime_epoch != prior.runtime_epoch
            or cut.sequence <= prior.sequence
            or cut.available_at < prior.available_at
        ):
            raise ValueError("Execution cuts must advance the same committed journal")
        entry = self.request.action == IntentAction.ENTRY
        if entry and cut.available_at >= self.deadline:
            return ExecutionStep(
                None,
                outcome="ENTRY_RETRY_PENDING"
                if self.attempt_number == 1
                else ("SKIP_WINDOW" if self.initial is not None else "SKIP_LEGS"),
                retry_at=self.scheduled_at + timedelta(minutes=5)
                if self.attempt_number == 1
                else None,
            )
        alert = (
            not entry
            and not self.exit_alerted
            and cut.available_at >= self.trigger_at + timedelta(minutes=5)
        )
        state = replace(self, last_cut=cut, exit_alerted=self.exit_alerted or alert)
        same_connection = cut.connection_generation == prior.connection_generation
        valid = (
            session_ready
            and same_connection
            and cut.kind != InputKind.GAP
            and last_update is not None
            and last_update.kind == InputKind.QUOTE_PATCH
            and last_update.origin == InputOrigin.WS_UPDATE
            and last_update.stream_id == cut.stream_id
            and last_update.runtime_epoch == cut.runtime_epoch
            and last_update.connection_generation == cut.connection_generation
            and last_update.sequence <= cut.sequence
            and last_update.available_at <= cut.available_at
            and timedelta(0) <= cut.available_at - last_update.received_at <= timedelta(seconds=2)
        )
        readings: list[BookReading] = []
        midpoints: list[Decimal] = []
        spreads: list[Decimal] = []
        if valid:
            for leg in self.request.basket.legs:
                side = Side(leg.side)
                if not entry:
                    side = Side.SELL if side == Side.BUY else Side.BUY
                reading = qualify_book(
                    BasketLeg(leg.key, side, leg.lot_size, leg.tick_size),
                    books.get(leg.key),
                    cut,
                    self.max_quote_age,
                )
                if reading is None:
                    valid = False
                    break
                readings.append(reading)
                book = books[leg.key]
                bid, ask = (
                    book.fields[QuoteField.BID_PRICE].value,
                    book.fields[QuoteField.ASK_PRICE].value,
                )
                assert isinstance(bid, Decimal) and isinstance(ask, Decimal)
                midpoints.append((bid + ask) / 2)
                spreads.append(ask - bid)
        if not valid:
            return ExecutionStep(replace(state, initial=None), alert=alert)
        check = QualifiedBasket(cut, tuple(readings), tuple(midpoints), tuple(spreads))
        if self.initial is None:
            return ExecutionStep(replace(state, initial=check), alert=alert)
        if cut.available_at < self.initial.cut.available_at + timedelta(seconds=1):
            return ExecutionStep(state, alert=alert)
        prices = []
        for leg, first, second in zip(
            self.request.basket.legs, self.initial.readings, check.readings, strict=True
        ):
            buying = (leg.side == "BUY") == entry
            reference = max(first.price, second.price) if buying else min(first.price, second.price)
            prices.append(
                adverse_fill(
                    reference, leg.tick_size, Side.BUY if buying else Side.SELL, Decimal(0)
                )
            )
        fill = OptionFill(self.request, self.trigger_at, self.initial, check, tuple(prices))
        assessment = assess_entry(fill) if entry else None
        if assessment is not None and assessment.rejection is not None:
            return ExecutionStep(None, outcome=assessment.rejection, assessment=assessment)
        return ExecutionStep(
            None,
            fill,
            "PAPER_OPENED" if entry else "PAPER_CLOSED",
            alert=alert,
            assessment=assessment,
        )


@dataclass(frozen=True, slots=True)
class ExecutionStep:
    attempt: OptionAttempt | None
    fill: OptionFill | None = None
    outcome: str | None = None
    retry_at: datetime | None = None
    alert: bool = False
    assessment: "EntryAssessment | None" = None


def terminal_cash_flow(basket: OptionBasket, spot: Decimal) -> Decimal:
    """Intrinsic payoff only; caller must verify any eventual settlement price."""
    if not spot.is_finite() or spot < 0:
        raise ValueError("Invalid terminal spot")
    return sum(
        (
            max(Decimal(0), spot - leg.strike if leg.option_type == "CE" else leg.strike - spot)
            * leg.lot_size
            * (1 if leg.side == "BUY" else -1)
            for leg in basket.legs
        ),
        Decimal(0),
    )


def maximum_loss(entry: OptionFill) -> Decimal:
    if entry.request.action != IntentAction.ENTRY:
        raise ValueError("Maximum loss requires an entry")
    basket = entry.request.basket
    fees = Decimal(100 * len(basket.legs))
    # These protected spreads are piecewise linear, bounded, and flat above
    # the largest strike, so zero plus strike breakpoints cover every region.
    worst = min(
        terminal_cash_flow(basket, spot)
        for spot in {Decimal(0), *(leg.strike for leg in basket.legs)}
    )
    return max(Decimal(0), -(entry.cash_flow + worst - fees))


@dataclass(frozen=True, slots=True)
class EntryAssessment:
    cash_flow: Decimal
    cash_points: Decimal
    maximum_loss_inr: Decimal
    rejection: str | None
    flags: tuple[str, ...]
    initial_sequence: int
    final_sequence: int
    prices: tuple[Decimal, ...]
    request_id: UUID | None = None
    position_id: UUID | None = None
    initial_midpoints: tuple[Decimal, ...] = ()
    final_midpoints: tuple[Decimal, ...] = ()
    initial_spreads: tuple[Decimal, ...] = ()
    final_spreads: tuple[Decimal, ...] = ()
    # D06: margin logged at entry; basis "ASSUMED" = maximum loss x multiple.
    margin_inr: Decimal | None = None
    margin_basis: str | None = None


def assess_entry(candidate: OptionFill) -> EntryAssessment:
    if candidate.request.action != IntentAction.ENTRY:
        raise ValueError("Entry acceptance cannot be applied to an exit")
    limits = candidate.request.entry_acceptance
    cash, loss = candidate.cash_flow, maximum_loss(candidate)
    points = cash / candidate.request.basket.legs[0].lot_size
    reason: str | None = None
    flags: tuple[str, ...] = ()
    margin = (
        loss * limits.margin_multiple
        if limits is not None and limits.margin_multiple is not None
        else None
    )
    if limits is not None:
        if (
            limits.kind == "CREDIT"
            and limits.minimum_credit_points is not None
            and points < limits.minimum_credit_points
        ):
            reason = "SKIP_CREDIT"
        elif limits.kind == "DEBIT" and (
            points > 0
            or (limits.maximum_debit_points is not None and -points > limits.maximum_debit_points)
        ):
            reason = "SKIP_DEBIT"
        elif limits.maximum_loss_inr is not None and loss > limits.maximum_loss_inr:
            reason = "SKIP_MAXLOSS"
        elif margin is not None and limits.maximum_margin_inr is not None:
            if margin > limits.maximum_margin_inr:
                reason = "SKIP_MARGIN"
        if (
            limits.flag_maximum_loss_above_inr is not None
            and loss > limits.flag_maximum_loss_above_inr
        ):
            flags = ("MAXLOSS_OVER",)
    return EntryAssessment(
        cash,
        points,
        loss,
        reason,
        flags,
        candidate.initial.cut.sequence,
        candidate.final.cut.sequence,
        candidate.prices,
        candidate.request.id,
        candidate.request.position_id,
        candidate.initial.midpoints,
        candidate.final.midpoints,
        candidate.initial.spreads,
        candidate.final.spreads,
        margin,
        "ASSUMED" if margin is not None else None,
    )


@dataclass(frozen=True, slots=True)
class OptionTrade:
    entry: OptionFill
    exit: OptionFill

    @property
    def fees(self) -> Decimal:
        return Decimal(100 * len(self.entry.request.basket.legs))

    @property
    def net_pnl(self) -> Decimal:
        return self.entry.cash_flow + self.exit.cash_flow - self.fees


@dataclass(frozen=True, slots=True)
class OptionAccount:
    entry: OptionFill | None = None
    trades: tuple[OptionTrade, ...] = ()
    applied_requests: frozenset[UUID] = frozenset()
    settlements: tuple["OptionSettledTrade", ...] = ()

    def __post_init__(self) -> None:
        ids: list[UUID] = []
        positions: list[UUID] = []
        for settled in self.settlements:
            entry, result = settled.entry, settled.result
            if (
                entry.request.action != IntentAction.ENTRY
                or result.position_id != entry.request.position_id
                or result.entry_cash != entry.cash_flow
                or result.applied_at < entry.at
                or result.fees != Decimal(100 * len(entry.request.basket.legs))
                or assess_entry(entry).rejection is not None
            ):
                raise ValueError("Saved settlement does not reconcile its entry")
            expected = tuple(
                max(
                    Decimal(0),
                    result.evidence.price - leg.strike
                    if leg.option_type == "CE"
                    else leg.strike - result.evidence.price,
                )
                * leg.lot_size
                * (1 if leg.side == "BUY" else -1)
                for leg in entry.request.basket.legs
            )
            if (
                result.leg_cash_flows != expected
                or result.evidence.expiry != entry.request.basket.legs[0].expiry
                or result.applied_at < result.evidence.available_at
            ):
                raise ValueError("Saved settlement has an invalid intrinsic payoff")
            ids.append(entry.request.id)
            positions.append(entry.request.position_id)
        for trade in self.trades:
            entry, exit = trade.entry, trade.exit
            if (
                entry.request.action != IntentAction.ENTRY
                or exit.request.action != IntentAction.EXIT
                or entry.request.basket != exit.request.basket
                or entry.request.position_id != exit.request.position_id
                or not entry.at <= exit.trigger_at <= exit.initial.cut.available_at < exit.at
            ):
                raise ValueError("Saved trade does not reconcile its entry and exit")
            if assess_entry(entry).rejection is not None:
                raise ValueError("Saved trade entry failed its acceptance limits")
            ids.extend((entry.request.id, exit.request.id))
            positions.append(entry.request.position_id)
        if self.entry is not None:
            if self.entry.request.action != IntentAction.ENTRY:
                raise ValueError("Held account fill must be an entry")
            if assess_entry(self.entry).rejection is not None:
                raise ValueError("Held account entry failed its acceptance limits")
            ids.append(self.entry.request.id)
            positions.append(self.entry.request.position_id)
        if (
            len(set(ids)) != len(ids)
            or len(set(positions)) != len(positions)
            or frozenset(ids) != self.applied_requests
        ):
            raise ValueError("Saved account request or position identities do not reconcile")

    def apply(self, fill: OptionFill) -> "OptionAccount":
        if fill.request.id in self.applied_requests:
            raise ValueError("Paper fill already applied")
        applied = self.applied_requests | {fill.request.id}
        if fill.request.action == IntentAction.ENTRY:
            if assess_entry(fill).rejection is not None:
                raise ValueError("Entry failed its final-price acceptance limits")
            if self.entry is not None:
                raise ValueError("Held position blocks another entry")
            if any(
                t.entry.request.position_id == fill.request.position_id for t in self.trades
            ) or any(
                t.entry.request.position_id == fill.request.position_id for t in self.settlements
            ):
                raise ValueError("Position identity already finalized")
            return replace(self, entry=fill, applied_requests=applied)
        entry = self.entry
        if (
            entry is None
            or fill.request.position_id != entry.request.position_id
            or fill.request.basket != entry.request.basket
            or not entry.at <= fill.trigger_at <= fill.initial.cut.available_at < fill.at
        ):
            raise ValueError("Exit must close the exact held position after its trigger")
        return replace(
            self,
            entry=None,
            trades=(*self.trades, OptionTrade(entry, fill)),
            applied_requests=applied,
        )

    def settle(self, result: SettlementResult) -> "OptionAccount":
        entry = self.entry
        if entry is None or entry.request.position_id != result.position_id:
            raise ValueError(
                "Settlement requires the exact held position; duplicate application rejected"
            )
        return replace(
            self, entry=None, settlements=(*self.settlements, OptionSettledTrade(entry, result))
        )


@dataclass(frozen=True, slots=True)
class OptionSettledTrade:
    entry: OptionFill
    result: SettlementResult
