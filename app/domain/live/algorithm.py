"""Immutable inputs and outputs for deterministic live strategies."""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope
from app.domain.live.values import canonical_json


class Trigger(StrEnum):
    QUOTE = "QUOTE"
    BAR_FINAL = "BAR_FINAL"
    TIMER = "TIMER"
    SESSION_CHANGE = "SESSION_CHANGE"
    FILL = "FILL"


@dataclass(frozen=True, slots=True)
class State:
    schema: str
    body: bytes

    def __post_init__(self) -> None:
        if not self.schema or not isinstance(self.body, bytes) or len(self.body) > 1024 * 1024:
            raise LiveDomainError("Invalid or oversized strategy state")
        if (
            not isinstance(value := json.loads(self.body), dict)
            or canonical_json(value) != self.body
        ):
            raise LiveDomainError("Strategy state must be a canonical JSON object")

    @classmethod
    def freeze(cls, schema: str, data: Mapping[str, Any]) -> "State":
        return cls(schema, canonical_json(data))

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.schema.encode() + b"\0" + self.body).hexdigest()

    def read(self) -> dict[str, Any]:
        value: dict[str, Any] = json.loads(self.body)
        return value


@dataclass(frozen=True, slots=True)
class Descriptor:
    key: str
    code_version: str
    adapter_version: str
    state_schema: str
    parameter_schema: str
    instruments: tuple[str, ...]
    triggers: frozenset[Trigger]
    fixture_only: bool
    artifact_digest: str
    supported_modes: frozenset[str]
    feature_versions: tuple[str, ...] = ()
    calendar_profile: str = "FIXTURE_ONLY"
    approval_reference: str | None = None

    @property
    def identity(self) -> tuple[str, str, str]:
        return self.key, self.code_version, self.adapter_version


@dataclass(frozen=True, slots=True)
class TrialContext:
    parameter_version_id: UUID
    parameters: State
    fixture_only: bool
    mode: str = "SHADOW"


@dataclass(frozen=True, slots=True)
class EvaluationFrame:
    event: InputEnvelope
    triggers: frozenset[Trigger]
    observations: tuple[InputEnvelope, ...]
    open_position: bool = False
    feature_values: tuple[Decimal, Decimal] | None = None

    def __post_init__(self) -> None:
        if len(self.observations) > 32 or any(
            item.stream_id != self.event.stream_id
            or item.runtime_epoch != self.event.runtime_epoch
            or item.sequence > self.event.sequence
            or item.available_at > self.event.available_at
            for item in self.observations
        ):
            raise LiveDomainError("Evaluation cannot see future or unrelated observations")


class IntentAction(StrEnum):
    ENTRY = "ENTRY"
    EXIT = "EXIT"


@dataclass(frozen=True, slots=True)
class FixtureIntent:
    action: IntentAction
    instrument_key: str
    units: int


@dataclass(frozen=True, slots=True)
class StrategyTransition:
    state: State
    reasons: tuple[str, ...] = ()
    intents: tuple[FixtureIntent, ...] = ()


class LiveAlgorithm(Protocol):
    descriptor: Descriptor

    def initialize(self, context: TrialContext) -> State: ...

    def reduce(self, state: State, frame: EvaluationFrame) -> StrategyTransition: ...
