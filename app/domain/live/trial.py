"""Trial lifecycle rules, independent of persistence and operator transport."""

from enum import StrEnum

from app.domain.live.errors import LiveDomainError


class TrialMode(StrEnum):
    SHADOW = "SHADOW"
    PAPER = "PAPER"


class TrialState(StrEnum):
    CREATED = "CREATED"
    STARTING = "STARTING"
    WARMING = "WARMING"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    FAILED = "FAILED"


_TRANSITIONS: dict[TrialState, frozenset[TrialState]] = {
    TrialState.CREATED: frozenset({TrialState.STARTING}),
    TrialState.STARTING: frozenset(
        {TrialState.WARMING, TrialState.PAUSED, TrialState.STOPPING, TrialState.FAILED}
    ),
    TrialState.WARMING: frozenset(
        {TrialState.RUNNING, TrialState.PAUSED, TrialState.STOPPING, TrialState.FAILED}
    ),
    TrialState.RUNNING: frozenset({TrialState.PAUSED, TrialState.STOPPING, TrialState.FAILED}),
    TrialState.PAUSED: frozenset({TrialState.WARMING, TrialState.STOPPING}),
    TrialState.STOPPING: frozenset({TrialState.STOPPED}),
    TrialState.STOPPED: frozenset(),
    TrialState.FAILED: frozenset(),
}


def validate_transition(
    current: TrialState, target: TrialState, *, explicit_resume: bool = False
) -> None:
    """Validate the lifecycle edge; resume must be explicitly requested."""
    if target not in _TRANSITIONS[current]:
        raise LiveDomainError(f"Invalid trial transition: {current} -> {target}")
    if current == TrialState.PAUSED and target == TrialState.WARMING and not explicit_resume:
        raise LiveDomainError("A paused trial requires an explicit resume")
