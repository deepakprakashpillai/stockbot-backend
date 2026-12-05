"""Per-field quote observations and immutable market views."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType

from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputOrigin


class QuoteField(StrEnum):
    LAST_PRICE = "last_price"
    LAST_TRADE_TIME = "last_trade_time"
    BID_PRICE = "bid_price"
    ASK_PRICE = "ask_price"
    BID_UNITS = "bid_units"
    ASK_UNITS = "ask_units"
    VOLUME = "volume"
    OPEN_INTEREST = "open_interest"


QuoteValue = Decimal | int | datetime | None
_DECIMAL_FIELDS = {
    QuoteField.LAST_PRICE,
    QuoteField.BID_PRICE,
    QuoteField.ASK_PRICE,
    QuoteField.OPEN_INTEREST,
}
_QUOTE_ORIGINS = {InputOrigin.WS_UPDATE, InputOrigin.WS_INITIAL_SNAPSHOT, InputOrigin.REST_SNAPSHOT}


def _aware(value: datetime) -> bool:
    return value.tzinfo is not None and value.utcoffset() is not None


def _validate_value(name: QuoteField, value: QuoteValue) -> None:
    if value is None:
        return
    if name in _DECIMAL_FIELDS:
        valid = isinstance(value, Decimal) and value.is_finite() and value >= 0
    elif name == QuoteField.LAST_TRADE_TIME:
        valid = isinstance(value, datetime) and _aware(value)
    else:
        valid = type(value) is int and value >= 0
    if not valid:
        raise LiveDomainError(f"Invalid value for {name}")


@dataclass(frozen=True, slots=True)
class QuotePatch:
    instrument_key: str
    received_at: datetime
    origin: InputOrigin
    fields: Mapping[QuoteField, QuoteValue]
    source_times: Mapping[QuoteField, datetime] = field(default_factory=dict)

    def __post_init__(self) -> None:
        fields = dict(self.fields)
        source_times = dict(self.source_times)
        if (
            not self.instrument_key
            or not _aware(self.received_at)
            or self.origin not in _QUOTE_ORIGINS
        ):
            raise LiveDomainError("Invalid quote identity, receipt time or origin")
        if not fields or not source_times.keys() <= fields.keys():
            raise LiveDomainError("A quote patch must identify its observed fields")
        for name, value in fields.items():
            if not isinstance(name, QuoteField):
                raise LiveDomainError("Unknown quote field")
            _validate_value(name, value)
        if any(not _aware(value) for value in source_times.values()):
            raise LiveDomainError("Quote source times must be timezone-aware")
        object.__setattr__(self, "fields", MappingProxyType(fields))
        object.__setattr__(self, "source_times", MappingProxyType(source_times))


@dataclass(frozen=True, slots=True)
class QuoteObservation:
    value: QuoteValue
    sequence: int
    received_at: datetime
    source_at: datetime | None
    origin: InputOrigin


@dataclass(frozen=True, slots=True)
class QuoteView:
    instrument_key: str
    sequence: int = 0
    fields: Mapping[QuoteField, QuoteObservation] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))

    def apply(self, patch: QuotePatch, sequence: int) -> "QuoteView":
        if patch.instrument_key != self.instrument_key or sequence <= self.sequence:
            raise LiveDomainError("Quote patch does not advance the instrument view")
        observations = dict(self.fields)
        for name, value in patch.fields.items():
            observations[name] = QuoteObservation(
                value, sequence, patch.received_at, patch.source_times.get(name), patch.origin
            )
        return QuoteView(self.instrument_key, sequence, observations)
