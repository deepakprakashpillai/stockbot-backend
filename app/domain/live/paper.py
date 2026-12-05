"""Exact fixture-only execution and accounting for complete synthetic baskets."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.live.algorithm import IntentAction
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.quality import BookQuality, book_quality
from app.domain.live.quotes import QuoteField, QuoteView
from app.domain.live.values import canonical_hash


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class FixturePaperPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    activation_delay_ms: int = Field(ge=0, le=60_000, strict=True)
    max_quote_age_ms: int = Field(gt=0, le=60_000, strict=True)
    max_cross_leg_skew_ms: int = Field(ge=0, le=60_000, strict=True)
    depth_participation: Decimal = Field(gt=0, le=1, decimal_places=6)
    adverse_slippage_bps: Decimal = Field(ge=0, lt=10_000, decimal_places=6)
    intent_lifetime_ms: int = Field(gt=0, le=600_000, strict=True)
    basket_fee: Decimal = Field(ge=0, max_digits=18, decimal_places=6)
    maximum_reserved_loss: Decimal = Field(gt=0, max_digits=18, decimal_places=6)

    @property
    def digest(self) -> str:
        return canonical_hash({"schema": "stockbot.fixture-paper.v1", **self.model_dump()})


@dataclass(frozen=True, slots=True)
class Contract:
    key: str
    tick: Decimal
    lot: int
    expiry: date


@dataclass(frozen=True, slots=True)
class Leg:
    key: str
    side: Side
    units: int


@dataclass(frozen=True, slots=True)
class Intent:
    id: UUID
    position_id: UUID
    action: IntentAction
    legs: tuple[Leg, ...]
    decision_sequence: int
    expires_at: datetime
    maximum_debit: Decimal | None = None

    def validate(self, contracts: Mapping[str, Contract], session_date: date) -> None:
        if (
            not 2 <= len(self.legs) <= 4
            or len({leg.key for leg in self.legs}) != len(self.legs)
            or len({leg.units for leg in self.legs}) != 1
            or {leg.side for leg in self.legs} != {Side.BUY, Side.SELL}
            or self.decision_sequence < 1
            or self.expires_at.utcoffset() is None
            or (self.maximum_debit is not None and not self.maximum_debit.is_finite())
        ):
            raise LiveDomainError("Invalid synthetic basket intent")
        for leg in self.legs:
            contract = contracts.get(leg.key)
            if (
                contract is None
                or contract.key != leg.key
                or not leg.key.startswith("FIXTURE|")
                or contract.expiry < session_date
                or not contract.tick.is_finite()
                or contract.tick <= 0
                or contract.lot < 1
                or type(leg.units) is not int
                or leg.units <= 0
                or leg.units % contract.lot
            ):
                raise LiveDomainError("Basket leg does not match its synthetic contract")


@dataclass(frozen=True, slots=True)
class Activation:
    sequence: int
    eligible_at: datetime
    stream_id: UUID
    runtime_epoch: UUID
    connection_generation: int


def activation_from_event(
    intent: Intent, event: InputEnvelope, policy: FixturePaperPolicy
) -> Activation:
    if (
        event.kind != InputKind.INTENT_ACTIVATION
        or event.origin != InputOrigin.SYSTEM
        or "FIXTURE_ONLY" not in event.quality
        or event.payload.get("intent_id") != str(intent.id)
        or event.system_event_key != f"intent-activation:{intent.id}"
        or not intent.decision_sequence < event.sequence
        or event.available_at >= intent.expires_at
    ):
        raise LiveDomainError("Synthetic intent requires its committed activation barrier")
    return Activation(
        event.sequence,
        event.available_at + timedelta(milliseconds=policy.activation_delay_ms),
        event.stream_id,
        event.runtime_epoch,
        event.connection_generation,
    )


@dataclass(frozen=True, slots=True)
class Fill:
    leg: Leg
    price: Decimal
    book_sequence: int
    observed_at: datetime

    @property
    def cash_flow(self) -> Decimal:
        return self.price * self.leg.units * (-1 if self.leg.side == Side.BUY else 1)


def match(
    intent: Intent,
    activation: Activation,
    event: InputEnvelope,
    books: Mapping[str, QuoteView],
    contracts: Mapping[str, Contract],
    policy: FixturePaperPolicy,
    *,
    session_date: date,
    session_ready: bool,
    used_depth: Mapping[tuple[int, Side], int],
) -> tuple[Fill, ...]:
    if (
        not session_ready
        or "FIXTURE_ONLY" not in event.quality
        or event.kind != InputKind.QUOTE_PATCH
        or event.origin != InputOrigin.WS_UPDATE
        or event.stream_id != activation.stream_id
        or event.runtime_epoch != activation.runtime_epoch
        or event.connection_generation != activation.connection_generation
        or event.sequence <= activation.sequence
        or event.available_at >= intent.expires_at
        or event.received_at < activation.eligible_at
    ):
        return ()
    intent.validate(contracts, session_date)
    result = []
    for leg in intent.legs:
        book = books.get(leg.key)
        if book is None or book_quality(book.fields) != BookQuality.READY:
            return ()
        price_field, units_field = (
            (QuoteField.ASK_PRICE, QuoteField.ASK_UNITS)
            if leg.side == Side.BUY
            else (QuoteField.BID_PRICE, QuoteField.BID_UNITS)
        )
        price, units = book.fields[price_field], book.fields[units_field]
        if (
            price.origin != InputOrigin.WS_UPDATE
            or units.origin != InputOrigin.WS_UPDATE
            or price.sequence != units.sequence
            or units.received_at != price.received_at
            or not activation.sequence < price.sequence <= event.sequence
            or not activation.eligible_at <= price.received_at <= event.received_at
            or event.available_at - price.received_at
            > timedelta(milliseconds=policy.max_quote_age_ms)
            or not isinstance(price.value, Decimal)
            or type(units.value) is not int
            or Decimal(units.value) * policy.depth_participation
            - used_depth.get((price.sequence, leg.side), 0)
            < leg.units
        ):
            return ()
        tick = contracts[leg.key].tick
        slippage = policy.adverse_slippage_bps / 10_000
        rounded = (
            price.value * (1 + slippage if leg.side == Side.BUY else 1 - slippage) / tick
        ).to_integral_value(rounding=ROUND_CEILING if leg.side == Side.BUY else ROUND_FLOOR) * tick
        if rounded <= 0:
            return ()
        result.append(Fill(leg, rounded, price.sequence, price.received_at))
    times = [item.observed_at for item in result]
    if max(times) - min(times) > timedelta(milliseconds=policy.max_cross_leg_skew_ms):
        return ()
    if not any(
        row.book_sequence == event.sequence and row.leg.key == event.instrument_key
        for row in result
    ):
        return ()  # The current observation must contain a newly eligible book.
    if (
        intent.maximum_debit is not None
        and -sum(row.cash_flow for row in result) > intent.maximum_debit
    ):
        return ()
    return tuple(result)


@dataclass(frozen=True, slots=True)
class Position:
    id: UUID
    entry: tuple[Fill, ...]
    entry_fee: Decimal
    exit: tuple[Fill, ...] = ()
    exit_fee: Decimal = Decimal(0)
    unresolved: bool = False

    @property
    def realized_gross(self) -> Decimal | None:
        return (
            sum((row.cash_flow for row in self.entry + self.exit), Decimal(0))
            if self.exit
            else None
        )

    @property
    def realized_net(self) -> Decimal | None:
        gross = self.realized_gross
        return gross - self.entry_fee - self.exit_fee if gross is not None else None


def account_fill(
    intent: Intent,
    fills: tuple[Fill, ...],
    policy: FixturePaperPolicy,
    cash: Decimal,
    held: Position | None,
) -> tuple[Decimal, Position]:
    if not fills or tuple(row.leg for row in fills) != intent.legs:
        raise LiveDomainError("Paper accounting requires the entire exact basket")
    updated = cash + sum((row.cash_flow for row in fills), Decimal(0)) - policy.basket_fee
    if intent.action == IntentAction.ENTRY:
        if held is not None or min(cash, updated) < policy.maximum_reserved_loss:
            raise LiveDomainError("Fixture basket exceeds available independent paper capital")
        return updated, Position(intent.position_id, fills, policy.basket_fee)
    if held is None or held.id != intent.position_id or held.exit or held.unresolved:
        raise LiveDomainError("Exit requires the exact open synthetic position")
    expected = {
        (row.leg.key, Side.SELL if row.leg.side == Side.BUY else Side.BUY, row.leg.units)
        for row in held.entry
    }
    if {(leg.key, leg.side, leg.units) for leg in intent.legs} != expected:
        raise LiveDomainError("Exit must close the entire existing basket")
    return updated, Position(held.id, held.entry, held.entry_fee, fills, policy.basket_fee)


def liquidation(
    position: Position, books: Mapping[str, QuoteView], *, now: datetime, policy: FixturePaperPolicy
) -> Decimal | None:
    if position.unresolved or position.exit:
        return None
    total = Decimal(0)
    for row in position.entry:
        book = books.get(row.leg.key)
        if book is None or book_quality(book.fields) != BookQuality.READY:
            return None
        field = QuoteField.BID_PRICE if row.leg.side == Side.BUY else QuoteField.ASK_PRICE
        quote = book.fields[field]
        if (
            quote.origin != InputOrigin.WS_UPDATE
            or not isinstance(quote.value, Decimal)
            or not timedelta(0)
            <= now - quote.received_at
            <= timedelta(milliseconds=policy.max_quote_age_ms)
        ):
            return None
        total += quote.value * row.leg.units * (1 if row.leg.side == Side.BUY else -1)
    return total
