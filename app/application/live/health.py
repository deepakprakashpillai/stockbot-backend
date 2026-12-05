"""Liveness and progress are independent of exchange and trial readiness."""

from dataclasses import dataclass
from datetime import datetime

from app.domain.live.events import InputEnvelope, InputKind, InputOrigin


@dataclass(slots=True)
class RuntimeProgress:
    transport_open: bool = False
    heartbeat_count: int = 0
    journal_sequence: int = 0
    evaluation_sequence: int = 0
    market_status_seen: bool = False
    initial_snapshot_seen: bool = False
    last_committed_at: datetime | None = None

    def observe(self, event: InputEnvelope) -> None:
        if event.kind is InputKind.MARKET_STATUS:
            self.market_status_seen = True
        if event.kind is InputKind.QUOTE_PATCH and event.origin is InputOrigin.WS_INITIAL_SNAPSHOT:
            self.initial_snapshot_seen = True
        self.evaluation_sequence = event.sequence
