"""Lease identity and captured continuity failures for the live runner."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

LEASE_DURATION = timedelta(seconds=5)
HEARTBEAT_INTERVAL = 1.0


@dataclass(frozen=True, slots=True)
class RuntimeLease:
    owner: UUID
    fence: int
    stream: UUID
    epoch: UUID


@dataclass(frozen=True, slots=True)
class CaptureGap:
    cause: str
    started_at: datetime
