"""Persist Model 2 paper state with references to immutable journal inputs."""

from collections.abc import Callable
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from pydantic_core import to_jsonable_python

from app.application.live.model2_execution import ExitPlan, PaperAttempt
from app.application.live.model2_paper import Model2PaperAccount
from app.application.live.model2_signals import EntrySignal
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope
from app.domain.live.values import canonical_json

CHECKPOINT_VERSION = "stockbot.model2-paper-checkpoint.v1"


@dataclass(frozen=True, slots=True)
class PendingModel2Intent:
    id: UUID
    source: InputEnvelope
    signal: EntrySignal | ExitPlan
    quote_age: timedelta
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class Model2Checkpoint:
    account: Model2PaperAccount
    attempt: PaperAttempt | None
    pending: PendingModel2Intent | None = None
    exit_plan: ExitPlan | None = None

    def snapshot(self) -> dict[str, Any]:
        return {"version": CHECKPOINT_VERSION, "state": _encode(self)}

    @classmethod
    def restore(
        cls,
        snapshot: dict[str, Any],
        observation_at: Callable[[int], InputEnvelope],
        *,
        cursor: int,
    ) -> "Model2Checkpoint":
        if snapshot.get("version") != CHECKPOINT_VERSION or len(canonical_json(snapshot)) > 2**20:
            raise LiveDomainError("Unknown or oversized Model 2 checkpoint")
        try:
            return _ADAPTER.validate_python(_decode(snapshot["state"], observation_at, cursor))
        except (KeyError, TypeError, ValidationError) as exc:
            raise LiveDomainError("Invalid Model 2 checkpoint") from exc


_ADAPTER = TypeAdapter(Model2Checkpoint)


def _encode(value: Any) -> Any:
    if isinstance(value, InputEnvelope):
        return {
            "journal_sequence": value.sequence,
            "content_hash": value.content_hash,
            "stream": str(value.stream_id),
            "epoch": str(value.runtime_epoch),
        }
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: _encode(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, (list, tuple)):
        return [_encode(item) for item in value]
    return to_jsonable_python(value)


def _decode(value: Any, observation_at: Callable[[int], InputEnvelope], cursor: int) -> Any:
    if isinstance(value, list):
        return [_decode(item, observation_at, cursor) for item in value]
    if isinstance(value, dict):
        if "journal_sequence" in value:
            sequence = value["journal_sequence"]
            if type(sequence) is not int or not 1 <= sequence <= cursor:
                raise LiveDomainError("Model 2 checkpoint contains an invalid journal cut")
            event = observation_at(sequence)
            if _encode(event) != value:
                raise LiveDomainError("Model 2 checkpoint journal evidence does not match")
            return event
        return {key: _decode(item, observation_at, cursor) for key, item in value.items()}
    return value
