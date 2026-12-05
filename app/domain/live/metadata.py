"""Immutable inputs for verifying an exact provider subscription manifest."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from app.domain.live.errors import LiveDomainError

InstrumentType = Literal["INDEX", "FUT", "CE", "PE"]


@dataclass(frozen=True, slots=True)
class InstrumentRequirement:
    key: str
    search_query: str
    exchange: str
    instrument_type: InstrumentType
    role: str
    expiry: date | None = None
    underlying_key: str | None = None
    provider_tick_factor: Decimal | None = None

    def __post_init__(self) -> None:
        if (
            len(self.key) > 250
            or not self.key.partition("|")[2]
            or not 1 <= len(self.search_query.strip()) <= 50
            or not self.role.strip()
            or self.exchange not in {"NSE", "BSE", "MCX"}
        ):
            raise LiveDomainError("Invalid exact instrument requirement")
        if self.instrument_type == "INDEX":
            if any(
                v is not None for v in (self.expiry, self.underlying_key, self.provider_tick_factor)
            ):
                raise LiveDomainError("Index metadata must remain non-executable")
        elif (
            self.instrument_type not in {"FUT", "CE", "PE"}
            or self.expiry is None
            or not self.underlying_key
            or not isinstance(self.provider_tick_factor, Decimal)
            or not self.provider_tick_factor.is_finite()
            or self.provider_tick_factor <= 0
        ):
            raise LiveDomainError(
                "Derivative metadata requires an exact expiry and tick conversion"
            )
