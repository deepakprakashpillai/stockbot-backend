"""Reviewed official-close files and causal 09:15 provider opening references."""

import csv
import hashlib
import io
from datetime import date, datetime, time, timedelta
from decimal import Decimal, DecimalException
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.expiry_condors import OpeningGapReference
from app.domain.live.option_calendar import OptionCalendar
from app.domain.live.option_daily_history import DailyCloseHistory, VerifiedDailyClose
from app.domain.live.option_strategy import Digest, FrozenModel, OptionIndex
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE


def _positive_price(value: object) -> Decimal:
    try:
        price = Decimal(str(value))
    except (DecimalException, ValueError, TypeError) as exc:
        raise ValueError("Official/opening price is not a decimal value") from exc
    if not price.is_finite() or price <= 0:
        raise ValueError("Official/opening price must be positive and finite")
    return price


class OfficialCloseFile(FrozenModel):
    index: OptionIndex
    filename: str = Field(min_length=1, max_length=250)
    sha256: Digest
    source_url: str = Field(min_length=8, max_length=2000)
    value_kind: Literal["OFFICIAL_UNDERLYING_INDEX_CLOSE"]
    index_field: str = Field(min_length=1, max_length=100)
    index_value: str = Field(min_length=1, max_length=100)
    date_field: str = Field(min_length=1, max_length=100)
    date_format: Literal["%Y-%m-%d", "%d-%m-%Y", "%d-%b-%Y"]
    close_field: str = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def official_mapping(self) -> "OfficialCloseFile":
        host = urlsplit(self.source_url).hostname or ""
        domain = "bseindia.com" if self.index == OptionIndex.SENSEX else "nseindia.com"
        labels = {
            OptionIndex.NIFTY: {"NIFTY", "NIFTY50", "NIFTY 50"},
            OptionIndex.BANKNIFTY: {"BANKNIFTY", "NIFTY BANK"},
            OptionIndex.SENSEX: {"SENSEX", "BSE SENSEX", "S&P BSE SENSEX"},
        }
        if (
            urlsplit(self.source_url).scheme != "https"
            or not (host == domain or host.endswith("." + domain))
            or self.index_value.strip().upper() not in labels[self.index]
            or "/" in self.filename
            or "\\" in self.filename
            or self.filename in {".", ".."}
        ):
            raise ValueError(
                "Daily-close mapping needs the official exchange and exact index identity"
            )
        return self


class OfficialCloseManifest(FrozenModel):
    version: Literal["stockbot.official-close-import.v1"] = "stockbot.official-close-import.v1"
    index: OptionIndex
    session_date: date
    verified_by: str = Field(min_length=1, max_length=250)
    review_reference: str = Field(min_length=1, max_length=500)
    fixture_only: bool = Field(strict=True)
    files: tuple[OfficialCloseFile, ...] = Field(min_length=1, max_length=42)


def import_official_closes(
    manifest: OfficialCloseManifest,
    files: dict[str, bytes],
    *,
    calendar: OptionCalendar,
    imported_at: datetime,
) -> DailyCloseHistory:
    if (
        imported_at.utcoffset() is None
        or calendar.index != manifest.index
        or imported_at.astimezone(EXCHANGE_ZONE).date() != manifest.session_date
    ):
        raise ValueError("Official history import must target its actual current preparation day")
    calendar.calendar.require_coverage(manifest.session_date)
    if set(files) != {item.filename for item in manifest.files}:
        raise ValueError("Import files do not match the reviewed manifest")
    expected = tuple(
        row.session_date
        for row in calendar.calendar.sessions
        if row.session_date < manifest.session_date
    )[-21:]
    allowed = {manifest.index, OptionIndex.NIFTY}
    result: dict[tuple[OptionIndex, date], VerifiedDailyClose] = {}
    for mapping in manifest.files:
        if mapping.index not in allowed:
            raise ValueError("Import contains another index's history")
        raw = files[mapping.filename]
        if len(raw) > 32 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != mapping.sha256:
            raise ValueError("Official-close file differs from the reviewed bytes")
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
        fields = reader.fieldnames or []
        if len(fields) != len(set(fields)) or not {
            mapping.index_field,
            mapping.date_field,
            mapping.close_field,
        } <= set(fields):
            raise ValueError("Official-close CSV does not match its reviewed schema")
        for record in reader:
            if None in record or any(
                record.get(field) is None
                for field in (mapping.index_field, mapping.date_field, mapping.close_field)
            ):
                raise ValueError("Malformed official-close CSV row")
            if record[mapping.index_field].strip() != mapping.index_value:
                continue
            day = datetime.strptime(record[mapping.date_field].strip(), mapping.date_format).date()
            if day not in expected:
                continue
            source_session = calendar.calendar.session(day)
            if (
                source_session is None
                or source_session.closes_at is None
                or imported_at < datetime.combine(day, source_session.closes_at, EXCHANGE_ZONE)
            ):
                raise ValueError("Official close precedes its sourced session close")
            key = mapping.index, day
            if key in result:
                raise ValueError(
                    "Duplicate/revised official closes need a separate explicit import"
                )
            result[key] = VerifiedDailyClose(
                index=mapping.index,
                session_date=day,
                close=_positive_price(record[mapping.close_field].strip()),
                available_at=imported_at,
                source_reference=mapping.source_url,
                source_hash=canonical_hash(
                    {
                        "file": mapping.model_dump(mode="json"),
                        "operator": manifest.verified_by,
                        "review": manifest.review_reference,
                    }
                ),
                verified_official_close=True,
                fixture_only=manifest.fixture_only,
            )
    if not result:
        raise ValueError("No previous-session official closes matched the reviewed import")
    return DailyCloseHistory(
        index=manifest.index,
        session_date=manifest.session_date,
        observations=tuple(
            result[key] for key in sorted(result, key=lambda item: (item[0].value, item[1]))
        ),
    )


def opening_reference_from_journal(
    history: DailyCloseHistory | None,
    observations: tuple[InputEnvelope, ...],
    *,
    cut: InputEnvelope,
    calendar: OptionCalendar,
    spot_key: str,
    vix_key: str,
    fixture_only: bool,
) -> OpeningGapReference | None:
    if not spot_key or not vix_key or spot_key == vix_key:
        raise ValueError("Opening spot and VIX require distinct pinned instrument keys")
    day = cut.available_at.astimezone(EXCHANGE_ZONE).date()
    if history is None:
        return None
    if history.index != calendar.index or history.session_date != day:
        raise ValueError("Opening history belongs to another session/index")
    previous = calendar.calendar.previous_session(day).session_date
    closes = tuple(
        row
        for row in history.observations
        if row.index == calendar.index and row.session_date == previous
    )
    if not closes:
        return None
    if len(closes) != 1:
        raise ValueError("Previous official close is ambiguous")
    close = closes[0]
    if (
        close.available_at.utcoffset() is None
        or close.available_at > cut.available_at
        or close.fixture_only != fixture_only
    ):
        raise ValueError("Official previous close is future or has different provenance")
    opening = datetime.combine(day, time(9, 15), EXCHANGE_ZONE)
    end = opening + timedelta(minutes=5)
    values = []
    for key in (spot_key, vix_key):
        candidates = []
        for row in observations:
            if (
                row.instrument_key != key
                or row.stream_id != cut.stream_id
                or row.runtime_epoch != cut.runtime_epoch
                or row.sequence > cut.sequence
                or row.available_at > cut.available_at
                or row.kind != InputKind.BAR_FINAL
                or row.origin != InputOrigin.REST_HISTORY
                or row.source_at != end
                or row.payload.get("fidelity") != "PROVIDER_COMPLETE"
                or ("FIXTURE_ONLY" in row.quality) != fixture_only
            ):
                continue
            if (
                datetime.fromisoformat(row.payload["start"]) != opening
                or datetime.fromisoformat(row.payload["end"]) != end
            ):
                continue
            price = _positive_price(row.payload["open"])
            candidates.append((row, price))
        if not candidates:
            return None
        if len({price for _, price in candidates}) != 1:
            raise ValueError("Conflicting 09:15 opening observations")
        values.append(min(candidates, key=lambda item: item[0].sequence))
    (spot, spot_price), (vix, vix_price) = values
    return OpeningGapReference(
        schema_version="stockbot.verified-opening-reference.v1",
        index=calendar.index,
        session_date=day,
        previous_session=previous,
        previous_close=close.close,
        opening_spot=spot_price,
        opening_vix=vix_price,
        opening_at=opening,
        available_at=max(close.available_at, spot.available_at, vix.available_at),
        verified_official_close=True,
        official_close_source=close.source_reference,
        official_close_evidence_hash=close.source_hash,
        opening_source=f"COMMITTED_PROVIDER_5M_OPEN:{spot.sequence}:{vix.sequence}",
        opening_evidence_hash=canonical_hash(
            {
                "stream": str(cut.stream_id),
                "epoch": str(cut.runtime_epoch),
                "spot_sequence": spot.sequence,
                "spot_hash": spot.content_hash,
                "vix_sequence": vix.sequence,
                "vix_hash": vix.content_hash,
            }
        ),
        fixture_only=fixture_only,
    )
