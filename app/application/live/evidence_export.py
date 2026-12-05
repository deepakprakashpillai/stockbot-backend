"""Write bounded trial evidence without copying arbitrary payloads or files."""

from collections.abc import Iterable, Mapping
from hashlib import sha256
from typing import Any, Protocol
from uuid import UUID

from app.domain.live.errors import LiveDomainError
from app.domain.live.values import canonical_json

MAX_EXPORT_BYTES = 8 * 1024 * 1024
MAX_EXPORT_ROWS = 20_000


class EvidenceWriter(Protocol):
    def write(self, data: bytes, /) -> int: ...


# Keep this projection explicit. Journal payloads, free-form notes, approval
# text, credential config and arbitrary decision outputs stay out of the export.
EXPORT_FIELDS = {
    "trial": ("id", "mode", "state", "cursor", "definition_hash", "algorithm_version_id"),
    "account": ("starting_capital", "cash", "currency"),
    "policy": ("kind", "id", "version", "hash", "fixture_only"),
    "instrument": ("id", "provider_key", "hash"),
    "input": ("sequence", "stream_id", "kind", "instrument_key", "available_at", "content_hash"),
    "decision": (
        "id",
        "stream_id",
        "source_sequence",
        "ordinal",
        "decision_type",
        "code_digest",
        "policy_digest",
    ),
    "intent": (
        "id",
        "decision_id",
        "position_id",
        "action",
        "state",
        "activation_sequence",
        "legs_hash",
    ),
    "fill": (
        "intent_id",
        "leg_ordinal",
        "stream_id",
        "book_sequence",
        "instrument_key",
        "side",
        "units",
        "price",
        "filled_at",
        "simulator_version",
    ),
    "position": (
        "id",
        "entry_intent_id",
        "exit_intent_id",
        "status",
        "realized_gross",
        "realized_net",
    ),
    "ledger": ("sequence", "intent_id", "ordinal", "kind", "amount"),
    "mark": ("position_id", "stream_id", "input_sequence", "gross", "net_estimate"),
    "gap": (
        "stream_id",
        "start_sequence",
        "end_sequence",
        "started_at",
        "ended_at",
        "continuity_impact",
    ),
}


def write_evidence(
    target: EvidenceWriter,
    rows: Iterable[tuple[str, Mapping[str, Any]]],
    *,
    start: int,
    end: int,
    max_rows: int = MAX_EXPORT_ROWS,
    max_bytes: int = MAX_EXPORT_BYTES,
) -> dict[str, object]:
    """Write JSON Lines and a terminal manifest. The caller publishes only on success."""
    if (
        not 0 < start <= end
        or not 0 < max_rows <= MAX_EXPORT_ROWS
        or not 0 < max_bytes <= MAX_EXPORT_BYTES
    ):
        raise ValueError("Invalid evidence export limits")
    content = sha256()
    counts: dict[str, int] = {}
    written = 0
    for total, (section, row) in enumerate(rows, 1):
        if total > max_rows:
            raise LiveDomainError("Evidence export exceeds its row limit")
        fields = EXPORT_FIELDS[section]
        projected = {
            key: str(row[key]) if isinstance(row[key], UUID) else row[key] for key in fields
        }
        line = canonical_json({"section": section, "row": projected}) + b"\n"
        written += len(line)
        if written > max_bytes:
            raise LiveDomainError("Evidence export exceeds its byte limit")
        counts[section] = counts.get(section, 0) + 1
        content.update(line)
        target.write(line)
    manifest: dict[str, object] = {
        "schema": "stockbot.live-evidence.v1",
        "input_range": [start, end],
        "scope": "INPUT_RANGE_AND_CURRENT_TRIAL_LEDGER_SNAPSHOT",
        "counts": counts,
        "sha256": content.hexdigest(),
    }
    line = canonical_json({"section": "manifest", "row": manifest}) + b"\n"
    if written + len(line) > max_bytes:
        raise LiveDomainError("Evidence export exceeds its byte limit")
    target.write(line)
    return manifest
