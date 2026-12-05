"""Immutable input envelope for committed live-trial observations."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any
from uuid import UUID

from app.domain.live.errors import LiveDomainError
from app.domain.live.values import canonical_json


class InputKind(StrEnum):
    QUOTE_PATCH = "QUOTE_PATCH"
    MARKET_STATUS = "MARKET_STATUS"
    TIMER = "TIMER"
    BAR_FINAL = "BAR_FINAL"
    WARMUP = "WARMUP"
    GAP = "GAP"
    METADATA = "METADATA"
    COMMAND_BARRIER = "COMMAND_BARRIER"
    INTENT_ACTIVATION = "INTENT_ACTIVATION"


class InputOrigin(StrEnum):
    WS_UPDATE = "WS_UPDATE"
    WS_INITIAL_SNAPSHOT = "WS_INITIAL_SNAPSHOT"
    REST_SNAPSHOT = "REST_SNAPSHOT"
    REST_HISTORY = "REST_HISTORY"
    SYSTEM = "SYSTEM"
    OPERATOR = "OPERATOR"


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


@dataclass(frozen=True, slots=True)
class InputEnvelope:
    """Envelope with immutable payload; kind-specific checks belong to its adapter."""

    stream_id: UUID
    runtime_epoch: UUID
    sequence: int
    kind: InputKind
    instrument_key: str | None
    source_at: datetime | None
    received_at: datetime
    available_at: datetime
    ingress_monotonic_ns: int
    connection_generation: int
    origin: InputOrigin
    content_hash: str
    payload: Mapping[str, Any]
    quality: tuple[str, ...]
    system_event_key: str | None = None
    schema_version: str = "stockbot.live-input.v1"

    def __post_init__(self) -> None:
        if not isinstance(self.kind, InputKind) or not isinstance(self.origin, InputOrigin):
            raise LiveDomainError("Unknown input kind or origin")
        # Validate and detach nested values before storing the frozen view.
        canonical_json(dict(self.payload))
        object.__setattr__(self, "payload", _freeze(dict(self.payload)))
        object.__setattr__(self, "quality", tuple(self.quality))
        if any(not isinstance(code, str) or not code for code in self.quality):
            raise LiveDomainError("Quality codes must be nonempty strings")
        if self.schema_version != "stockbot.live-input.v1":
            raise LiveDomainError("Unsupported input schema")
        if self.sequence <= 0 or self.ingress_monotonic_ns < 0 or self.connection_generation < 0:
            raise LiveDomainError("Invalid sequence or ingress counter")
        for value in (self.source_at, self.received_at, self.available_at):
            if value is not None and (value.tzinfo is None or value.utcoffset() is None):
                raise LiveDomainError("Input timestamps must be timezone-aware")
        if self.available_at < self.received_at:
            raise LiveDomainError("Input cannot be available before receipt")
        if self.system_event_key is not None and self.origin not in {
            InputOrigin.SYSTEM,
            InputOrigin.OPERATOR,
        }:
            raise LiveDomainError("Provider events cannot use system idempotency keys")
        if len(self.content_hash) != 64 or any(
            c not in "0123456789abcdef" for c in self.content_hash
        ):
            raise LiveDomainError("Content hash must be lowercase SHA-256")
