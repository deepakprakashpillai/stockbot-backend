"""Bounded fixture bar history with explicit fidelity and causal readiness."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Context, Decimal, localcontext
from enum import StrEnum
from itertools import pairwise

from app.domain.live.errors import LiveDomainError


class Fidelity(StrEnum):
    PROVIDER_COMPLETE = "PROVIDER_COMPLETE"
    OBSERVED_UPDATES = "OBSERVED_UPDATES"


@dataclass(frozen=True, slots=True)
class CompletedBar:
    instrument_key: str
    start: datetime
    end: datetime
    available_at: datetime
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    fidelity: Fidelity
    input_sequence: int

    def __post_init__(self) -> None:
        if (
            not self.instrument_key
            or any(value.utcoffset() is None for value in (self.start, self.end, self.available_at))
            or not self.start < self.end <= self.available_at
            or any(
                not value.is_finite() or value < 0 for value in (self.high, self.low, self.close)
            )
            or not self.low <= self.close <= self.high
            or type(self.volume) is not int
            or self.volume < 0
            or self.input_sequence < 1
        ):
            raise LiveDomainError("Invalid completed bar")


@dataclass(frozen=True, slots=True)
class FixtureFeatures:
    instrument_key: str
    required_fidelity: Fidelity
    minimum_samples: int
    bars: tuple[CompletedBar, ...] = ()

    def __post_init__(self) -> None:
        if not 2 <= self.minimum_samples <= 256 or len(self.bars) > self.minimum_samples:
            raise LiveDomainError("Invalid feature window")

    def push(self, bar: CompletedBar, *, at: datetime, sequence: int) -> "FixtureFeatures":
        if (
            at.utcoffset() is None
            or bar.instrument_key != self.instrument_key
            or bar.fidelity != self.required_fidelity
            or bar.available_at > at
            or bar.input_sequence > sequence
        ):
            raise LiveDomainError("Bar is out of scope, incomplete or unavailable at this event")
        if self.bars and bar.start < self.bars[-1].end:
            raise LiveDomainError("Bar overlaps previously committed feature history")
        previous = self.bars if self.bars and bar.start == self.bars[-1].end else ()
        return FixtureFeatures(
            self.instrument_key,
            self.required_fidelity,
            self.minimum_samples,
            (*previous, bar)[-self.minimum_samples :],
        )

    def reset(self) -> "FixtureFeatures":
        return FixtureFeatures(self.instrument_key, self.required_fidelity, self.minimum_samples)

    def values(self) -> tuple[Decimal, Decimal] | None:
        """Fixture-only simple-window RSI and typical-price VWAP."""
        volume = sum(bar.volume for bar in self.bars)
        if len(self.bars) < self.minimum_samples or not volume:
            return None
        with localcontext(Context(prec=28)):
            changes = [later.close - earlier.close for earlier, later in pairwise(self.bars)]
            gain = sum((max(change, Decimal(0)) for change in changes), Decimal(0))
            loss = sum((max(-change, Decimal(0)) for change in changes), Decimal(0))
            rsi = Decimal(50) if gain + loss == 0 else Decimal(100) * gain / (gain + loss)
            weighted = sum(
                ((bar.high + bar.low + bar.close) * bar.volume for bar in self.bars), Decimal(0)
            )
            return rsi, weighted / (3 * volume)
