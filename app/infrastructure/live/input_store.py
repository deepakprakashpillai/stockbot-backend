"""Transaction boundary for the ordered PostgreSQL input journal."""

import hashlib
import json
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from app.application.live.ingestion import PendingInput
from app.db.models.live import LiveInputEvent
from app.db.repositories.live import append_inputs
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin


class PostgresInputStore:
    def __init__(
        self,
        factory: sessionmaker[Session],
        *,
        owner: UUID,
        fence: int,
        stream: UUID,
        epoch: UUID,
    ) -> None:
        self._factory = factory
        self._owner = owner
        self._fence = fence
        self._stream = stream
        self._epoch = epoch

    def append(self, batch: tuple[PendingInput, ...]) -> tuple[InputEnvelope, ...]:
        with self._factory.begin() as session:
            rows = append_inputs(
                session,
                owner=self._owner,
                fence=self._fence,
                events=[
                    LiveInputEvent(
                        stream_id=self._stream,
                        runtime_epoch=self._epoch,
                        schema_version="stockbot.live-input.v1",
                        kind=item.kind,
                        origin=item.origin,
                        received_at=item.observed_at,
                        available_at=item.observed_at,
                        source_at=item.source_at,
                        ingress_monotonic_ns=item.ingress_monotonic_ns,
                        connection_generation=item.connection_generation,
                        instrument_key=item.instrument_key,
                        system_event_key=item.system_event_key,
                        content_hash=hashlib.sha256(item.payload_json).hexdigest(),
                        payload=json.loads(item.payload_json),
                        quality=list(item.quality),
                    )
                    for item in batch
                ],
            )
            committed = tuple(as_envelope(row) for row in rows)
        return committed


def as_envelope(row: LiveInputEvent) -> InputEnvelope:
    return InputEnvelope(
        stream_id=row.stream_id,
        runtime_epoch=row.runtime_epoch,
        schema_version=row.schema_version,
        sequence=row.sequence,
        kind=InputKind(row.kind),
        origin=InputOrigin(row.origin),
        received_at=row.received_at,
        available_at=row.available_at,
        source_at=row.source_at,
        ingress_monotonic_ns=row.ingress_monotonic_ns,
        connection_generation=row.connection_generation,
        instrument_key=row.instrument_key,
        system_event_key=row.system_event_key,
        content_hash=row.content_hash,
        payload=row.payload,
        quality=tuple(row.quality),
    )
