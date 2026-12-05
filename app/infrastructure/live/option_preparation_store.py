"""Persist complete daily option preparation and publish scoped availability."""

import json
from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db.models.live import LiveInstrumentSnapshot
from app.db.models.option_market import OptionMarketPreparation
from app.domain.live.option_calendar import ScheduledKind
from app.domain.live.option_contracts import SubscriptionCapacityError, subscription_union
from app.domain.live.option_daily_history import DailyCloseHistory
from app.domain.live.option_reference_import import OfficialCloseManifest, import_official_closes
from app.domain.live.option_strategy import OptionIndex, OptionModel
from app.domain.live.values import canonical_hash, canonical_json
from app.infrastructure.live.option_metadata import daily_master_from_snapshots
from app.infrastructure.live.option_preparation import (
    CollectedOptionPreparation,
    calendar_body,
    restore_calendar,
)

PREPARATION_SCHEMA = "stockbot.option-market-preparation.v1"


def _lock_preparation_day(session: Session, owner: str, index: str, day: date) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:scope,0))"),
        {"scope": f"option-preparation:{owner}:{index}:{day.isoformat()}"},
    )


def save_option_preparation(
    session: Session,
    collection: CollectedOptionPreparation,
    *,
    owner: str,
    subscription_cap: int,
) -> OptionMarketPreparation:
    if not owner.strip() or len(owner) > 250 or not 1 <= subscription_cap <= 1500:
        raise ValueError("An owner and bounded explicit subscription capacity are required")
    _lock_preparation_day(session, owner, collection.profile.index.value, collection.session_date)
    ids = []
    option_rows = []
    for snapshot in collection.instruments:
        requirement = snapshot.requirement
        raw = {
            "provider": "upstox",
            "source": snapshot.source,
            "record": json.loads(snapshot.raw_json),
            "tick_conversion": str(requirement.provider_tick_factor)
            if requirement.provider_tick_factor is not None
            else None,
        }
        values = {
            "provider_key": requirement.key,
            "snapshot_date": snapshot.session_date,
            "content_hash": canonical_hash(raw),
        }
        row_id = session.scalar(
            insert(LiveInstrumentSnapshot)
            .values(
                id=uuid4(),
                **values,
                created_at=snapshot.fetched_at,
                raw_metadata=raw,
                segment=snapshot.segment,
                instrument_type=requirement.instrument_type,
                expiry=requirement.expiry,
                tick_size=snapshot.tick_size,
                lot_size=snapshot.lot_size,
            )
            .on_conflict_do_nothing(constraint="uq_live_instrument_snapshot")
            .returning(LiveInstrumentSnapshot.id)
        )
        if row_id is None:
            row_id = session.scalars(select(LiveInstrumentSnapshot.id).filter_by(**values)).one()
        ids.append(str(row_id))
        if requirement.instrument_type in {"CE", "PE"}:
            option_rows.append(session.get_one(LiveInstrumentSnapshot, row_id))
    profile = collection.profile
    master = daily_master_from_snapshots(
        option_rows,
        index=profile.index,
        session_date=collection.session_date,
        underlying_key=profile.spot_key,
    )
    active_expiries = tuple(sorted({row.expiry for row in master.contracts}))[:2]
    candidates = master.candidates(collection.spot, active_expiries)
    events = collection.calendar.events_on(collection.session_date)
    hedge_expiries = {
        row.expiry
        for row in events
        if row.model == OptionModel.MONTHLY_HEDGE and row.kind == ScheduledKind.ENTRY
    }
    # Keep the complete monthly put catalogue subscribed on hedge entry days.
    # Selected held/pending legs are additionally protected by runtime unioning.
    hedge_keys = tuple(
        row.key
        for row in master.contracts
        if row.expiry in hedge_expiries and row.option_type == "PE"
    )
    all_keys = tuple(sorted(set((*candidates, *hedge_keys, profile.spot_key, profile.vix_key))))
    blockers = []
    try:
        subscription_union(
            candidates=candidates,
            open_legs=(),
            hedge_legs=hedge_keys,
            index_keys=(profile.spot_key, profile.vix_key),
            cap=subscription_cap,
        )
    except SubscriptionCapacityError:
        blockers.append("SUBSCRIPTION_CAPACITY_EXCEEDED")
    if collection.calendar.calendar.session(collection.session_date) is None:
        blockers.append("MARKET_CLOSED")
    body = {
        "schema": PREPARATION_SCHEMA,
        "profile": profile.model_dump(mode="json"),
        "session_date": collection.session_date.isoformat(),
        "prepared_at": collection.fetched_at,
        "reference_spot": collection.spot,
        "previous_close": collection.previous_close,
        "previous_close_source": "UPSTOX_QUOTE_OHLC_CLOSE_BEFORE_SESSION_CLOSE",
        "reference_quotes_hash": collection.quotes_hash,
        "calendar": calendar_body(collection.calendar),
        "timing_evidence": collection.timing_evidence,
        "contracts_response_hash": collection.contracts_hash,
        "instrument_snapshot_ids": sorted(ids),
        "subscription_keys": list(all_keys),
        "subscription_cap": subscription_cap,
        "required_instruments": len(all_keys),
        "blockers": blockers,
        "option_books_verified": False,
        "strategy_activation": False,
    }
    previous = session.scalar(
        select(OptionMarketPreparation)
        .where(
            OptionMarketPreparation.owner == owner,
            OptionMarketPreparation.index_name == profile.index.value,
            OptionMarketPreparation.session_date == collection.session_date,
            OptionMarketPreparation.body["profile"] == profile.model_dump(mode="json"),
        )
        .order_by(OptionMarketPreparation.prepared_at.desc(), OptionMarketPreparation.id)
        .limit(1)
    )
    if previous is not None and previous.prepared_at > collection.fetched_at:
        preparation_summary(previous)
        return previous  # A delayed refresh cannot roll a newer import/preparation back.
    if previous is not None and previous.body.get("official_close_import") is not None:
        preparation_summary(previous)
        body["official_close_import"] = previous.body["official_close_import"]
        body["daily_close_history"] = previous.body["daily_close_history"]
    encoded = canonical_json(body)
    if len(encoded) > 8 * 1024 * 1024:
        raise ValueError("Daily preparation exceeded its evidence size bound")
    digest = canonical_hash(body)
    row_id = session.scalar(
        insert(OptionMarketPreparation)
        .values(
            id=uuid4(),
            owner=owner,
            index_name=profile.index.value,
            session_date=collection.session_date,
            prepared_at=collection.fetched_at,
            body=json.loads(encoded),
            body_hash=digest,
        )
        .on_conflict_do_nothing(constraint="uq_option_preparation_body")
        .returning(OptionMarketPreparation.id)
    )
    if row_id is None:
        row_id = session.scalars(
            select(OptionMarketPreparation.id).where(
                OptionMarketPreparation.owner == owner,
                OptionMarketPreparation.index_name == profile.index.value,
                OptionMarketPreparation.session_date == collection.session_date,
                OptionMarketPreparation.body_hash == digest,
            )
        ).one()
    return session.get_one(OptionMarketPreparation, row_id)


def preparation_summary(row: OptionMarketPreparation) -> dict[str, Any]:
    if canonical_hash(row.body) != row.body_hash or row.body.get("schema") != PREPARATION_SCHEMA:
        raise ValueError("Daily preparation identity cannot be verified")
    if (
        row.body["profile"]["index"] != row.index_name
        or row.body["session_date"] != row.session_date.isoformat()
        or datetime.fromisoformat(row.body["prepared_at"]) != row.prepared_at
    ):
        raise ValueError("Daily preparation scope differs from its saved identity")
    calendar = restore_calendar(row.body["calendar"])
    if row.body.get("official_close_import") is not None:
        history = DailyCloseHistory.model_validate(row.body["daily_close_history"])
        manifest = OfficialCloseManifest.model_validate(
            row.body["official_close_import"]["manifest"]
        )
        imported = datetime.fromisoformat(row.body["official_close_import"]["imported_at"])
        if (
            history.index.value != row.index_name
            or history.session_date != row.session_date
            or manifest.index != history.index
            or manifest.session_date != history.session_date
            or canonical_hash(manifest.model_dump(mode="json"))
            != row.body["official_close_import"]["manifest_hash"]
            or imported > row.prepared_at
            or any(
                item.available_at != imported
                or item.fixture_only != manifest.fixture_only
                or item.session_date >= row.session_date
                or item.index not in {history.index, OptionIndex.NIFTY}
                for item in history.observations
            )
        ):
            raise ValueError("Imported daily-close evidence differs from its preparation")
    return {
        "id": str(row.id),
        "owner": row.owner,
        "index": row.index_name,
        "session_date": row.session_date.isoformat(),
        "prepared_at": row.prepared_at.isoformat(),
        "data_prepared": not row.body["blockers"],
        "blockers": row.body["blockers"],
        "required_instruments": row.body["required_instruments"],
        "subscription_cap": row.body["subscription_cap"],
        "option_books_verified": False,
        "strategy_activation": False,
        "body_hash": row.body_hash,
        "scheduled_actions": len(calendar.events_on(row.session_date)),
        "official_close_history_imported": row.body.get("official_close_import") is not None,
    }


def attach_official_history(
    session: Session,
    preparation_id: UUID,
    *,
    owner: str,
    manifest: OfficialCloseManifest,
    files: dict[str, bytes],
    imported_at: datetime,
) -> OptionMarketPreparation:
    original = session.get(OptionMarketPreparation, preparation_id)
    if (
        original is None
        or original.owner != owner
        or original.index_name != manifest.index.value
        or original.session_date != manifest.session_date
        or imported_at.utcoffset() is None
        or imported_at < original.prepared_at
    ):
        raise ValueError("Official-history import does not match its owner/preparation")
    preparation_summary(original)
    _lock_preparation_day(session, owner, original.index_name, original.session_date)
    latest = (
        session.scalar(
            select(OptionMarketPreparation)
            .where(
                OptionMarketPreparation.owner == owner,
                OptionMarketPreparation.index_name == original.index_name,
                OptionMarketPreparation.session_date == original.session_date,
                OptionMarketPreparation.body["profile"] == original.body["profile"],
            )
            .order_by(OptionMarketPreparation.prepared_at.desc(), OptionMarketPreparation.id)
            .limit(1)
        )
        or original
    )
    preparation_summary(latest)
    if latest.prepared_at > imported_at:
        raise ValueError("A newer preparation was published; retry with the actual current time")
    manifest_hash = canonical_hash(manifest.model_dump(mode="json"))
    if latest.body.get("official_close_import", {}).get("manifest_hash") == manifest_hash:
        # Retries still verify the source bytes; don't relabel the original import time.
        import_official_closes(
            manifest,
            files,
            calendar=restore_calendar(latest.body["calendar"]),
            imported_at=imported_at,
        )
        return latest
    if imported_at <= latest.prepared_at:
        raise ValueError("A new official-history revision must advance preparation time")
    history = import_official_closes(
        manifest, files, calendar=restore_calendar(latest.body["calendar"]), imported_at=imported_at
    )
    body = dict(latest.body)
    body.update(
        {
            "prepared_at": imported_at,
            "daily_close_history": history.model_dump(mode="json"),
            "official_close_import": {
                "manifest": manifest.model_dump(mode="json"),
                "manifest_hash": manifest_hash,
                "imported_at": imported_at,
            },
        }
    )
    row = OptionMarketPreparation(
        id=uuid4(),
        owner=owner,
        index_name=original.index_name,
        session_date=original.session_date,
        prepared_at=imported_at,
        body=json.loads(canonical_json(body)),
        body_hash=canonical_hash(body),
    )
    session.add(row)
    session.flush()
    preparation_summary(row)
    return row


def list_option_preparations(session: Session, *, owner: str, day: date) -> list[dict[str, Any]]:
    result = []
    for index in OptionIndex:
        row = session.scalar(
            select(OptionMarketPreparation)
            .where(
                OptionMarketPreparation.owner == owner,
                OptionMarketPreparation.session_date == day,
                OptionMarketPreparation.index_name == index.value,
            )
            .order_by(OptionMarketPreparation.prepared_at.desc(), OptionMarketPreparation.id)
            .limit(1)
        )
        if row is not None:
            result.append(preparation_summary(row))
    return result
