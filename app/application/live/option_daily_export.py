"""Bounded daily paper audit CSV; snapshots and normal/manual outcomes stay distinct."""

import csv
from collections.abc import Iterable, Mapping
from typing import Any, Protocol

from pydantic_core import to_jsonable_python

from app.domain.live.values import canonical_hash, canonical_json

EXPORT_VERSION = "stockbot.option-daily-audit.v1"
MIN_RETENTION_YEARS = 3
MAX_ROWS = 50_000
MAX_BYTES = 32 * 1024 * 1024
FIELDS = (
    "version",
    "record_type",
    "trial_id",
    "model",
    "index",
    "configuration",
    "shadow",
    "fixture_only",
    "event_time",
    "payload_json",
    "content_hash",
)


class CSVOutput(Protocol):
    def write(self, value: str, /) -> object: ...


class _BoundedOutput:
    def __init__(self, target: CSVOutput) -> None:
        self.target, self.size = target, 0

    def write(self, value: str) -> object:
        self.size += len(value.encode("utf-8"))
        if self.size > MAX_BYTES:
            raise ValueError("Daily export exceeds its byte bound")
        return self.target.write(value)


def csv_cell(value: object) -> str:
    text = str(value)
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def write_daily_audit(
    output: CSVOutput,
    rows: Iterable[tuple[str, Mapping[str, Any]]],
    *,
    scope: Mapping[str, Any],
    max_rows: int = MAX_ROWS,
) -> int:
    if type(max_rows) is not int or not 1 <= max_rows <= MAX_ROWS:
        raise ValueError("Daily export requires a bounded positive row limit")
    writer = csv.writer(_BoundedOutput(output), lineterminator="\n")
    writer.writerow(FIELDS)
    count = 0
    for kind, raw in rows:
        count += 1
        if count > max_rows:
            raise ValueError("Daily export exceeds its row bound; no complete export was produced")
        data = to_jsonable_python(dict(raw))
        data["_scope"] = to_jsonable_python(dict(scope))
        payload = canonical_json(data).decode()
        row = (
            EXPORT_VERSION,
            kind,
            scope["trial_id"],
            scope["model"],
            scope["index"],
            scope["configuration"],
            scope["shadow"],
            scope["fixture_only"],
            data.get("event_time", ""),
            payload,
            canonical_hash(data),
        )
        writer.writerow(tuple(csv_cell(value) for value in row))
    return count
