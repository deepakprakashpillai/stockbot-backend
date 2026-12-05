import hashlib
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

from app.domain.live.events import InputKind
from app.domain.live.option_daily_history import qualify_daily_ratio
from app.domain.live.option_reference_import import (
    OfficialCloseFile,
    OfficialCloseManifest,
    import_official_closes,
    opening_reference_from_journal,
)
from app.domain.live.option_strategy import OptionIndex
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE
from tests.live.test_model6_paper import bar
from tests.live.test_option_execution import event
from tests.live.test_option_market_inputs import calendar_for

DAY = date(2026, 12, 1)
IMPORTED = datetime.combine(DAY, time(8, 30), EXCHANGE_ZONE)


def source_manifest(index=OptionIndex.NIFTY, day=DAY):
    calendar = calendar_for(index)
    dates = tuple(row.session_date for row in calendar.calendar.sessions if row.session_date < day)[
        -21:
    ]
    files, mappings = {}, []
    labels = {
        OptionIndex.NIFTY: "NIFTY 50",
        OptionIndex.SENSEX: "SENSEX",
        OptionIndex.BANKNIFTY: "NIFTY BANK",
    }
    for name in sorted({index, OptionIndex.NIFTY}, key=lambda item: item.value):
        filename = f"FIXTURE_{name}.csv"
        raw = (
            "INDEX,DAY,CLOSE\n"
            + "".join(
                f"{labels[name]},{when},{25000 + i if name == OptionIndex.NIFTY else 55000 + 3 * i}\n"
                for i, when in enumerate(dates)
            )
        ).encode()
        files[filename] = raw
        mappings.append(
            OfficialCloseFile(
                index=name,
                filename=filename,
                sha256=hashlib.sha256(raw).hexdigest(),
                source_url=f"https://www.{'bseindia.com' if name == OptionIndex.SENSEX else 'nseindia.com'}/{filename}",
                value_kind="OFFICIAL_UNDERLYING_INDEX_CLOSE",
                index_field="INDEX",
                index_value=labels[name],
                date_field="DAY",
                date_format="%Y-%m-%d",
                close_field="CLOSE",
            )
        )
    return OfficialCloseManifest(
        index=index,
        session_date=day,
        verified_by="fixture-operator",
        review_reference="FIXTURE_REVIEW_ONLY",
        fixture_only=True,
        files=tuple(mappings),
    ), files


def opening_bars(day=DAY, *, spot="25400", vix="14"):
    end = datetime.combine(day, time(9, 20), EXCHANGE_ZONE)
    rows = []
    for sequence, key, opened in ((10, "FIXTURE|SPOT", spot), (11, "FIXTURE|VIX", vix)):
        row = bar(sequence, key, "26000" if key.endswith("SPOT") else "18", end=end)
        payload = dict(row.payload) | {"open": opened}
        rows.append(
            replace(
                row,
                payload=payload,
                content_hash=canonical_hash(payload),
                quality=("FIXTURE_ONLY",),
            )
        )
    cut = replace(event(100, 0), available_at=end, received_at=end, quality=("FIXTURE_ONLY",))
    return tuple(rows), cut


@pytest.mark.parametrize("index", list(OptionIndex))
def test_imported_official_history_has_real_import_availability_and_source_identity(index):
    manifest, files = source_manifest(index)
    history = import_official_closes(
        manifest, files, calendar=calendar_for(index), imported_at=IMPORTED
    )
    assert len(history.observations) == (21 if index == OptionIndex.NIFTY else 42)
    assert all(row.available_at == IMPORTED and row.fixture_only for row in history.observations)
    if index != OptionIndex.NIFTY:
        ratio = qualify_daily_ratio(
            history,
            index=index,
            calendar=calendar_for(index),
            at=datetime.combine(DAY, time(15, 20), EXCHANGE_ZONE),
            return_count=20,
            fixture_only=True,
        )
        assert ratio.value is not None and not ratio.flags


@pytest.mark.parametrize(
    "fault", ["hash", "schema", "duplicate", "negative", "future_day", "foreign", "file_set"]
)
def test_import_rejects_invalid_or_mis_scoped_official_sources(fault):
    manifest, files = source_manifest()
    mapping = manifest.files[0]
    if fault in {"hash", "schema", "duplicate", "negative"}:
        raw = files[mapping.filename]
        if fault == "hash":
            raw += b"\n"
        elif fault == "schema":
            raw = raw.replace(b"CLOSE", b"PREMIUM")
        elif fault == "duplicate":
            raw += raw.splitlines(keepends=True)[-1]
        else:
            raw = raw.replace(b",25020", b",-1")
        files[mapping.filename] = raw
        if fault != "hash":
            manifest = manifest.model_copy(
                update={
                    "files": (
                        mapping.model_copy(update={"sha256": hashlib.sha256(raw).hexdigest()}),
                    )
                }
            )
    elif fault == "future_day":
        manifest = manifest.model_copy(update={"session_date": DAY + timedelta(days=1)})
    elif fault == "foreign":
        manifest = manifest.model_copy(update={"index": OptionIndex.SENSEX})
    else:
        files["unlisted.csv"] = b""
    with pytest.raises(ValueError):
        import_official_closes(manifest, files, calendar=calendar_for(), imported_at=IMPORTED)


@pytest.mark.parametrize(
    "field,value",
    [
        ("source_url", "https://nseindia.com.evil.example/file"),
        ("source_url", "https://www.bseindia.com/file"),
        ("filename", "../secret.csv"),
        ("index_value", "NIFTY BANK"),
    ],
)
def test_source_mapping_cannot_change_exchange_or_index_or_escape_manifest_directory(field, value):
    manifest, _ = source_manifest()
    data = manifest.files[0].model_dump(mode="json") | {field: value}
    with pytest.raises(ValueError):
        OfficialCloseFile.model_validate(data)


@pytest.mark.parametrize("index", list(OptionIndex))
def test_opening_reference_uses_candle_opens_and_the_previous_sourced_session(index):
    manifest, files = source_manifest(index)
    history = import_official_closes(
        manifest, files, calendar=calendar_for(index), imported_at=IMPORTED
    )
    rows, cut = opening_bars()
    reference = opening_reference_from_journal(
        history,
        rows,
        cut=cut,
        calendar=calendar_for(index),
        spot_key="FIXTURE|SPOT",
        vix_key="FIXTURE|VIX",
        fixture_only=True,
    )
    assert reference.opening_spot == 25400 and reference.opening_vix == 14
    assert reference.previous_close == (25020 if index == OptionIndex.NIFTY else 55060)
    assert reference.previous_session == date(2026, 11, 30)
    assert reference.available_at == cut.available_at
    assert reference.opening_source.endswith(":10:11")


def test_missing_opening_or_official_history_remains_missing():
    manifest, files = source_manifest()
    history = import_official_closes(manifest, files, calendar=calendar_for(), imported_at=IMPORTED)
    rows, cut = opening_bars()
    options = dict(
        cut=cut,
        calendar=calendar_for(),
        spot_key="FIXTURE|SPOT",
        vix_key="FIXTURE|VIX",
        fixture_only=True,
    )
    assert opening_reference_from_journal(None, rows, **options) is None
    assert opening_reference_from_journal(history, rows[:1], **options) is None
    assert (
        opening_reference_from_journal(
            history.model_copy(update={"observations": ()}), rows, **options
        )
        is None
    )


@pytest.mark.parametrize(
    "fault", ["future", "later_candle", "rest_snapshot", "fixture", "wrong_stream"]
)
def test_later_or_noncausal_or_wrong_provenance_prices_cannot_replace_the_open(fault):
    from uuid import uuid4

    from app.domain.live.events import InputOrigin

    manifest, files = source_manifest()
    history = import_official_closes(manifest, files, calendar=calendar_for(), imported_at=IMPORTED)
    rows, cut = opening_bars()
    bad = rows[0]
    if fault == "future":
        bad = replace(bad, available_at=cut.available_at + timedelta(seconds=1))
    elif fault == "later_candle":
        bad = replace(bad, source_at=cut.available_at + timedelta(minutes=5))
    elif fault == "rest_snapshot":
        bad = replace(bad, kind=InputKind.QUOTE_PATCH, origin=InputOrigin.REST_SNAPSHOT)
    elif fault == "fixture":
        bad = replace(bad, quality=())
    else:
        bad = replace(bad, stream_id=uuid4())
    assert (
        opening_reference_from_journal(
            history,
            (bad, rows[1]),
            cut=cut,
            calendar=calendar_for(),
            spot_key="FIXTURE|SPOT",
            vix_key="FIXTURE|VIX",
            fixture_only=True,
        )
        is None
    )


def test_conflicting_opening_revisions_are_rejected():
    manifest, files = source_manifest()
    history = import_official_closes(manifest, files, calendar=calendar_for(), imported_at=IMPORTED)
    rows, cut = opening_bars()
    conflict = replace(rows[0], sequence=12, payload=dict(rows[0].payload) | {"open": "25500"})
    with pytest.raises(ValueError, match="Conflicting"):
        opening_reference_from_journal(
            history,
            (*rows, conflict),
            cut=cut,
            calendar=calendar_for(),
            spot_key="FIXTURE|SPOT",
            vix_key="FIXTURE|VIX",
            fixture_only=True,
        )


def test_late_history_is_never_backdated_into_the_preopen_ratio_snapshot():
    manifest, files = source_manifest(OptionIndex.BANKNIFTY)
    late = datetime.combine(DAY, time(9, 16), EXCHANGE_ZONE)
    history = import_official_closes(
        manifest, files, calendar=calendar_for(OptionIndex.BANKNIFTY), imported_at=late
    )
    assert all(row.available_at == late for row in history.observations)
    with pytest.raises(ValueError, match="future"):
        qualify_daily_ratio(
            history,
            index=OptionIndex.BANKNIFTY,
            calendar=calendar_for(OptionIndex.BANKNIFTY),
            at=datetime.combine(DAY, time(15, 20), EXCHANGE_ZONE),
            return_count=20,
            fixture_only=True,
        )


@pytest.mark.parametrize("value", ["N/A", "NaN", "Infinity", "-1", "0"])
def test_invalid_opening_values_fail_as_scoped_validation_errors(value):
    manifest, files = source_manifest()
    history = import_official_closes(manifest, files, calendar=calendar_for(), imported_at=IMPORTED)
    rows, cut = opening_bars(spot=value)
    with pytest.raises(ValueError):
        opening_reference_from_journal(
            history,
            rows,
            cut=cut,
            calendar=calendar_for(),
            spot_key="FIXTURE|SPOT",
            vix_key="FIXTURE|VIX",
            fixture_only=True,
        )


def test_reobserved_opening_keeps_original_provenance_but_rejects_price_changes():
    from app.domain.live.expiry_condors import preserve_opening_reference

    manifest, files = source_manifest()
    history = import_official_closes(manifest, files, calendar=calendar_for(), imported_at=IMPORTED)
    rows, cut = opening_bars()
    previous = opening_reference_from_journal(
        history,
        rows,
        cut=cut,
        calendar=calendar_for(),
        spot_key="FIXTURE|SPOT",
        vix_key="FIXTURE|VIX",
        fixture_only=True,
    )
    incoming = previous.model_copy(
        update={
            "available_at": previous.available_at + timedelta(minutes=5),
            "opening_source": "NEW_CAPTURE_SAME_OPEN",
            "opening_evidence_hash": "d" * 64,
        }
    )
    assert preserve_opening_reference(previous, incoming) == previous
    with pytest.raises(ValueError, match="Conflicting"):
        preserve_opening_reference(
            previous, incoming.model_copy(update={"opening_spot": Decimal(25500)})
        )
