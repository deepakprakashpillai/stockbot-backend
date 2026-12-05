"""Versioned expanded execution state with immutable journal references."""

from collections.abc import Callable
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from pydantic_core import to_jsonable_python

from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope
from app.domain.live.option_execution import EntryAssessment, OptionAccount, OptionAttempt
from app.domain.live.option_operator import OperatorFlatten
from app.domain.live.option_recovery import OptionRecovery
from app.domain.live.option_strategy import BasketRequest
from app.domain.live.values import canonical_json

VERSION = "stockbot.option-execution-checkpoint.v1"


@dataclass(frozen=True, slots=True)
class PendingOptionRequest:
    request: BasketRequest
    source: InputEnvelope
    scheduled_at: datetime


@dataclass(frozen=True, slots=True)
class OptionRetry:
    position_id: UUID
    at: datetime


@dataclass(frozen=True, slots=True)
class OptionExecutionCheckpoint:
    account: OptionAccount
    attempt: OptionAttempt | None
    pending: PendingOptionRequest | None = None
    retry: OptionRetry | None = None
    outcome: str | None = None
    entry_assessment: EntryAssessment | None = None
    entry_signal_id: UUID | None = None
    signal_complete: bool = False
    recovery: OptionRecovery = OptionRecovery()
    awaiting_since: datetime | None = None
    unresolved_at: datetime | None = None
    provisional_spot: str | None = None
    provisional_source_sequence: int | None = None
    activation_generation: int = 0
    operator_flatten: OperatorFlatten | None = None

    def __post_init__(self) -> None:
        if sum(value is not None for value in (self.attempt, self.pending, self.retry)) > 1:
            raise ValueError("Execution may have only one pending operation")
        request = (
            self.attempt.request if self.attempt else self.pending.request if self.pending else None
        )
        if request is not None and request.id in self.account.applied_requests:
            raise ValueError("Applied request cannot remain pending")

    def snapshot(self) -> dict[str, Any]:
        return {"version": VERSION, "state": _encode(self)}

    @classmethod
    def restore(
        cls,
        body: dict[str, Any],
        observation_at: Callable[[int], InputEnvelope],
        *,
        cursor: int,
    ) -> "OptionExecutionCheckpoint":
        if body.get("version") != VERSION or len(canonical_json(body)) > 2**20:
            raise LiveDomainError("Unknown or oversized expanded execution checkpoint")
        try:
            return _ADAPTER.validate_python(_decode(body["state"], observation_at, cursor))
        except LiveDomainError:
            raise
        except (KeyError, TypeError, ValueError, ValidationError) as exc:
            raise LiveDomainError("Invalid expanded execution checkpoint") from exc


_ADAPTER = TypeAdapter(OptionExecutionCheckpoint)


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
    if isinstance(value, (set, frozenset)):
        return sorted(to_jsonable_python(item) for item in value)
    return to_jsonable_python(value)


def _decode(value: Any, observation_at: Callable[[int], InputEnvelope], cursor: int) -> Any:
    if isinstance(value, list):
        return [_decode(item, observation_at, cursor) for item in value]
    if isinstance(value, dict):
        if "journal_sequence" in value:
            sequence = value["journal_sequence"]
            if type(sequence) is not int or not 1 <= sequence <= cursor:
                raise LiveDomainError("Expanded execution checkpoint contains a future journal cut")
            event = observation_at(sequence)
            if _encode(event) != value:
                raise LiveDomainError("Expanded execution journal evidence does not match")
            return event
        return {key: _decode(item, observation_at, cursor) for key, item in value.items()}
    return value
