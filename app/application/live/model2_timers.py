"""Create idempotent Model 2 journal timers from pinned exchange sessions."""

from datetime import datetime, time, timedelta
from uuid import UUID

from app.application.live.ingestion import PendingInput
from app.application.live.model2_execution import PaperAttempt
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.values import canonical_hash, canonical_json
from app.domain.model2.calendar import Model2Session, WeeklyCycle
from app.domain.model2.market import BAR_INTERVAL, EXCHANGE_ZONE, exchange_time


def _timer(
    trial: UUID,
    purpose: str,
    scheduled: datetime,
    observed: datetime,
    generation: int,
    monotonic_ns: int,
    *,
    activation_sequence: int | None = None,
    quality: tuple[str, ...] = (),
) -> PendingInput:
    identity = "model2:" + canonical_hash(
        [str(trial), generation, purpose, scheduled, activation_sequence]
    )
    return PendingInput(
        InputKind.TIMER,
        InputOrigin.SYSTEM,
        observed,
        monotonic_ns,
        generation,
        canonical_json(
            {
                "timer_id": identity,
                "scheduled_at": scheduled,
                "purpose": purpose,
                "trial_id": str(trial),
                "activation_sequence": activation_sequence,
            }
        ),
        system_event_key=identity,
        quality=quality,
    )


def due_session_timer(
    trial: UUID,
    cycle: WeeklyCycle,
    session: Model2Session,
    *,
    now: datetime,
    generation: int,
    monotonic_ns: int,
    quality: tuple[str, ...] = (),
) -> PendingInput | None:
    """Emit the current approved clock slot, using actual receipt time for causality."""
    at = exchange_time(now)
    if (
        cycle.classification != "READY"
        or session.kind != "NORMAL"
        or session.session_date != at.date()
        or at.date() not in {cycle.entry_session, cycle.expiry}
        or session.opens_at is None
        or session.closes_at is None
        or not session.opens_at <= at.time() < session.closes_at
    ):
        return None
    opens_at = datetime.combine(at.date(), session.opens_at, EXCHANGE_ZONE)
    slot = opens_at + ((at - opens_at) // BAR_INTERVAL) * BAR_INTERVAL
    purpose = "MONITOR"
    if at.date() == cycle.entry_session and slot.time() in {time(15, 20), time(15, 25)}:
        if at - slot >= timedelta(minutes=1):
            return None
        purpose = "ENTRY"
    elif at.date() == cycle.expiry and slot.time() == time(14, 30):
        purpose = "TIME_EXIT"
    return _timer(trial, purpose, slot, now, generation, monotonic_ns, quality=quality)


def due_attempt_timer(
    trial: UUID,
    attempt: PaperAttempt,
    *,
    now: datetime,
    generation: int,
    monotonic_ns: int,
) -> PendingInput | None:
    """Expiry beats recheck when the entry window is no longer open."""
    exchange_time(now)  # Reject naive clocks before constructing journal evidence.
    activation = attempt.basket.activation
    if generation != activation.connection_generation:
        return None
    deadline = attempt.basket.entry_deadline
    alert_after = attempt.exit_alert_after
    if deadline is not None and now >= deadline:
        purpose, scheduled = "ENTRY_EXPIRED", deadline
    elif attempt.initial is not None and now >= attempt.initial.recheck_due_at:
        purpose, scheduled = "RECHECK", attempt.initial.recheck_due_at
    elif alert_after is not None and now > alert_after:
        purpose, scheduled = "EXIT_ALERT", alert_after
    else:
        return None
    return _timer(
        trial,
        purpose,
        scheduled,
        now,
        generation,
        monotonic_ns,
        activation_sequence=activation.sequence,
        quality=activation.quality,
    )


def expiry_boundary_timer(
    trial: UUID,
    *,
    close: datetime,
    now: datetime,
    generation: int,
    monotonic_ns: int,
    quality: tuple[str, ...] = ("FIXTURE_ONLY",),
) -> PendingInput:
    return _timer(trial, "EXPIRY_BOUNDARY", close, now, generation, monotonic_ns, quality=quality)
