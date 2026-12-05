"""Daily contract-master views and explicit bounded subscription planning."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

from pydantic import Field

from app.domain.live.option_strategy import Digest, FrozenModel, OptionIndex, OptionLeg


class ListedOption(FrozenModel):
    snapshot_id: UUID
    key: str = Field(min_length=3, max_length=250)
    index: OptionIndex
    snapshot_date: date
    expiry: date
    strike: Decimal = Field(gt=0, allow_inf_nan=False)
    option_type: str = Field(pattern=r"^(CE|PE)$")
    lot_size: int = Field(gt=0, strict=True)
    tick_size: Decimal = Field(gt=0, allow_inf_nan=False)
    source_hash: Digest

    def leg(self, side: str) -> OptionLeg:
        return OptionLeg(
            snapshot_id=self.snapshot_id,
            key=self.key,
            expiry=self.expiry,
            strike=self.strike,
            option_type=self.option_type,
            side=side,
            lot_size=self.lot_size,
            tick_size=self.tick_size,
        )


@dataclass(frozen=True, slots=True)
class DailyOptionMaster:
    index: OptionIndex
    session_date: date
    contracts: tuple[ListedOption, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "contracts", tuple(self.contracts))
        if not isinstance(self.index, OptionIndex):
            raise ValueError("Master requires an explicit index")
        if not self.contracts or any(
            row.index != self.index
            or row.snapshot_date != self.session_date
            or row.expiry < self.session_date
            for row in self.contracts
        ):
            raise ValueError("Master must contain current daily contracts for one index")
        if (
            len({row.key for row in self.contracts}) != len(self.contracts)
            or len({(row.expiry, row.strike, row.option_type) for row in self.contracts})
            != len(self.contracts)
            or len({row.snapshot_id for row in self.contracts}) != len(self.contracts)
        ):
            raise ValueError("Master contains ambiguous contracts or snapshot identities")
        for expiry in {row.expiry for row in self.contracts}:
            if len({row.lot_size for row in self.contracts if row.expiry == expiry}) != 1:
                raise ValueError("Same-expiry contracts have inconsistent lot sizes")

    def exact(self, expiry: date, strike: Decimal, option_type: str) -> ListedOption | None:
        return next(
            (
                row
                for row in self.contracts
                if (row.expiry, row.strike, row.option_type) == (expiry, strike, option_type)
            ),
            None,
        )

    def candidates(self, spot: Decimal, expiries: tuple[date, ...]) -> tuple[str, ...]:
        if not spot.is_finite() or spot <= 0:
            raise ValueError("Subscription planning requires a positive finite spot")
        # Nearest-strike substitution and width ties await D03. This operation
        # only enumerates listed contracts; it never substitutes a strategy leg.
        return tuple(
            sorted(
                row.key
                for row in self.contracts
                if row.expiry in expiries and abs(row.strike - spot) <= spot * Decimal("0.04")
            )
        )


class SubscriptionCapacityError(ValueError):
    def __init__(self, requested: int, cap: int) -> None:
        self.requested = requested
        self.cap = cap
        super().__init__(f"SUBSCRIPTION_CAPACITY_EXCEEDED: {requested} required, cap {cap}")


def subscription_union(
    *,
    candidates: tuple[str, ...],
    open_legs: tuple[str, ...],
    hedge_legs: tuple[str, ...],
    index_keys: tuple[str, ...],
    cap: int,
) -> tuple[str, ...]:
    if type(cap) is not int or cap < 1:
        raise ValueError("An explicit positive subscription cap is required")
    keys = tuple(sorted(set((*candidates, *open_legs, *hedge_legs, *index_keys))))
    if any(not key or "|" not in key for key in keys):
        raise ValueError("Subscription requires exact provider instrument keys")
    if len(keys) > cap:
        raise SubscriptionCapacityError(len(keys), cap)
    return keys
