"""Expanded-policy feed recovery. Legacy sessions retain their own policy."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID

from app.domain.live.events import InputEnvelope, InputKind


def restart_event_key(trial_id: UUID, epoch: UUID, *, operator_id: UUID | None = None) -> str:
    key = f"option-restart:{trial_id}:{epoch}"
    return key if operator_id is None else f"{key}:operator:{operator_id}"


@dataclass(frozen=True, slots=True)
class FeedGapInterval:
    started_at: datetime
    start_sequence: int
    reason: str
    ended_at: datetime | None = None
    end_sequence: int | None = None


@dataclass(frozen=True, slots=True)
class OptionRecovery:
    version: str = "stockbot.option-auto-recovery.v1"
    blocked: bool = False
    stream_id: UUID | None = None
    epoch: UUID | None = None
    generation: int | None = None
    healthy_since: datetime | None = None
    last_healthy_at: datetime | None = None
    gaps: tuple[FeedGapInterval, ...] = ()

    def interrupt(self, cut: InputEnvelope, reason: str) -> "OptionRecovery":
        gaps = self.gaps
        if not gaps or gaps[-1].ended_at is not None:
            started = cut.available_at
            if cut.kind == InputKind.GAP and isinstance(cut.payload.get("started_at"), str):
                declared = datetime.fromisoformat(cut.payload["started_at"])
                if declared.utcoffset() is not None and declared <= cut.available_at:
                    started = declared
            gaps = (*gaps, FeedGapInterval(started, cut.sequence, reason))
        return replace(
            self,
            blocked=True,
            stream_id=cut.stream_id,
            epoch=cut.runtime_epoch,
            generation=cut.connection_generation,
            healthy_since=None,
            last_healthy_at=None,
            gaps=gaps,
        )

    def advance(self, cut: InputEnvelope, *, healthy: bool) -> "OptionRecovery":
        if self.version != "stockbot.option-auto-recovery.v1":
            raise ValueError("Unknown expanded recovery policy")
        changed = (
            self.stream_id is not None
            and self.generation not in (None, 0)
            and cut.connection_generation > 0
            and (self.stream_id, self.epoch, self.generation)
            != (cut.stream_id, cut.runtime_epoch, cut.connection_generation)
        )
        state = self.interrupt(cut, "CONNECTION_CHANGED") if changed else self
        if cut.kind == InputKind.GAP:
            return state.interrupt(cut, "CAPTURE_GAP")
        if state.stream_id is None or (state.generation == 0 and cut.connection_generation > 0):
            state = replace(
                state,
                stream_id=cut.stream_id,
                epoch=cut.runtime_epoch,
                generation=cut.connection_generation,
            )
        if not state.blocked:
            return state
        if not healthy:
            return replace(state, healthy_since=None, last_healthy_at=None)
        continuous = state.last_healthy_at is not None and timedelta(
            0
        ) <= cut.available_at - state.last_healthy_at <= timedelta(seconds=2)
        since = state.healthy_since if continuous else cut.available_at
        assert since is not None
        if cut.available_at - since < timedelta(seconds=30):
            return replace(state, healthy_since=since, last_healthy_at=cut.available_at)
        gaps = state.gaps
        if gaps and gaps[-1].ended_at is None:
            gaps = (
                *gaps[:-1],
                replace(gaps[-1], ended_at=cut.available_at, end_sequence=cut.sequence),
            )
        return replace(
            state, blocked=False, healthy_since=since, last_healthy_at=cut.available_at, gaps=gaps
        )
