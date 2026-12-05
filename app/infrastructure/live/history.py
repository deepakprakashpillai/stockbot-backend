"""Read-only consumption of explicitly exported fixture journal evidence."""

import json
from collections.abc import Iterator
from datetime import datetime
from typing import BinaryIO
from uuid import UUID

from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.values import canonical_hash

_MAX_LINE_BYTES = 1024 * 1024


def fixture_journal(source: BinaryIO) -> Iterator[InputEnvelope]:
    """Yield canonical JSON Lines in file order, with a bounded individual row size."""
    while line := source.readline(_MAX_LINE_BYTES + 1):
        if len(line) > _MAX_LINE_BYTES:
            raise LiveDomainError("Fixture journal input exceeds its row-size limit")
        try:
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("payload"), dict):
                raise ValueError("Invalid journal payload")
            if row.get("content_hash") != canonical_hash(row["payload"]):
                raise ValueError("Journal payload hash mismatch")
            yield InputEnvelope(
                stream_id=UUID(row["stream_id"]),
                runtime_epoch=UUID(row["runtime_epoch"]),
                sequence=row["sequence"],
                kind=InputKind(row["kind"]),
                instrument_key=row.get("instrument_key"),
                source_at=datetime.fromisoformat(row["source_at"])
                if row.get("source_at")
                else None,
                received_at=datetime.fromisoformat(row["received_at"]),
                available_at=datetime.fromisoformat(row["available_at"]),
                ingress_monotonic_ns=row["ingress_monotonic_ns"],
                connection_generation=row["connection_generation"],
                origin=InputOrigin(row["origin"]),
                content_hash=row["content_hash"],
                payload=row["payload"],
                quality=tuple(row["quality"]),
                schema_version=row["schema_version"],
                system_event_key=row.get("system_event_key"),
            )
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError) as exc:
            raise LiveDomainError("Invalid fixture journal row") from exc
