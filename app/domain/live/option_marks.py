"""Fresh basket trigger marks; available size affects filling, not a latched stop."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.model2_basket import BasketLeg, qualify_book
from app.domain.live.option_strategy import OptionBasket
from app.domain.live.quotes import QuoteView
from app.domain.model2.models import Side


@dataclass(frozen=True, slots=True)
class BasketMark:
    mid_points: Decimal
    executable_points: Decimal
    evidence: tuple[int, ...]


def basket_mark(
    basket: OptionBasket,
    cut: InputEnvelope,
    books: Mapping[str, QuoteView],
    last_update: InputEnvelope | None,
    *,
    max_age: timedelta,
) -> BasketMark | None:
    if (
        cut.kind == InputKind.GAP
        or last_update is None
        or last_update.kind != InputKind.QUOTE_PATCH
        or last_update.origin != InputOrigin.WS_UPDATE
        or last_update.stream_id != cut.stream_id
        or last_update.runtime_epoch != cut.runtime_epoch
        or last_update.connection_generation != cut.connection_generation
        or last_update.sequence > cut.sequence
        or last_update.available_at > cut.available_at
        or not timedelta(0) <= cut.available_at - last_update.received_at <= timedelta(seconds=2)
    ):
        return None
    mid, executable, evidence = Decimal(0), Decimal(0), []
    for leg in basket.legs:
        bid = qualify_book(
            BasketLeg(leg.key, Side.SELL, 1, leg.tick_size), books.get(leg.key), cut, max_age
        )
        ask = qualify_book(
            BasketLeg(leg.key, Side.BUY, 1, leg.tick_size), books.get(leg.key), cut, max_age
        )
        if bid is None or ask is None:
            return None
        mid += (bid.price + ask.price) / 2 * (1 if leg.side == "SELL" else -1)
        executable += ask.price if leg.side == "SELL" else -bid.price
        evidence.append(bid.input_sequence)
    return BasketMark(mid, executable, tuple(evidence))
