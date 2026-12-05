"""Recovery preserves account evidence and forbids implicit continuation."""

from collections.abc import Iterable
from uuid import UUID

from app.domain.live.events import InputEnvelope


class ClockDiscontinuity(RuntimeError):
    """A wall-clock change invalidates pending execution assumptions."""


def check_clock(previous: InputEnvelope, current: InputEnvelope) -> None:
    receipt_elapsed = (current.received_at - previous.received_at).total_seconds()
    monotonic_elapsed = (current.ingress_monotonic_ns - previous.ingress_monotonic_ns) / 1e9
    if receipt_elapsed < 0 or monotonic_elapsed < 0 or abs(receipt_elapsed - monotonic_elapsed) > 2:
        raise ClockDiscontinuity("Runtime observation clock changed")


def resume_blocker(
    unresolved_gaps: Iterable[UUID], acknowledged: Iterable[str], *, has_open_position: bool
) -> str | None:
    if has_open_position:
        return "OPEN_POSITION_CONTINUATION_UNAPPROVED"
    if not set(map(str, unresolved_gaps)).issubset(acknowledged):
        return "GAP_ACKNOWLEDGEMENT_REQUIRED"
    return None
