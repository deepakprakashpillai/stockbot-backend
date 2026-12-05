"""Exchange-aligned intervals and journaled timer availability."""

from collections.abc import Mapping
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.domain.live.errors import LiveDomainError

EXCHANGE_ZONE = ZoneInfo("Asia/Kolkata")


def exchange_interval(
    observed_at: datetime, session_open: datetime, width: timedelta
) -> tuple[datetime, datetime]:
    if (
        observed_at.utcoffset() is None
        or session_open.utcoffset() is None
        or observed_at < session_open
        or width <= timedelta(0)
    ):
        raise LiveDomainError("Invalid timestamp or exchange interval")
    offset = (observed_at - session_open) // width
    start = session_open.astimezone(EXCHANGE_ZONE) + offset * width
    return start, start + width


def timer_identity(payload: object, received_at: datetime) -> str:
    if not isinstance(payload, Mapping):
        raise LiveDomainError("Timer payload must be a mapping")
    identity, timestamp = payload.get("timer_id"), payload.get("scheduled_at")
    if (
        not isinstance(identity, str)
        or not 1 <= len(identity) <= 120
        or not isinstance(timestamp, str)
    ):
        raise LiveDomainError("A timer requires its identity and scheduled time")
    try:
        scheduled_at = datetime.fromisoformat(timestamp)
    except ValueError:
        raise LiveDomainError("Invalid timer schedule") from None
    if scheduled_at.utcoffset() is None or scheduled_at > received_at:
        raise LiveDomainError("Timer was observed before a qualified schedule")
    return identity
