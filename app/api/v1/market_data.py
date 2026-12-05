"""Authenticated reads from committed market-data evidence."""

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import func, select

from app.api.v1.live_trials import Db, Limit, _headers
from app.db.models.live import (
    LiveInputEvent,
    LiveInstrumentSnapshot,
    LiveRuntimeControl,
    LiveStream,
)
from app.domain.live.events import InputKind
from app.domain.live.quotes import QuoteField

router = APIRouter(prefix="/market-data", tags=["market-data"])


@router.get("/status")
def status(request: Request, session: Db) -> dict[str, Any]:
    _headers(request)
    row = session.get(LiveRuntimeControl, "primary")
    now = session.execute(select(func.clock_timestamp())).scalar_one()
    active = bool(row and row.owner_uuid and row.lease_expires_at and row.lease_expires_at > now)
    age = (now - row.heartbeat_at).total_seconds() if row and row.heartbeat_at else None
    return {
        "status": (
            "OWNED"
            if active
            else "STALE"
            if row and row.owner_uuid
            else (row.status if row else "DISABLED")
        ),
        "heartbeat_age_seconds": max(0, age) if age is not None else None,
        "reason": row.stop_reason if row else None,
        "actual_execution": False,
    }


@router.get("/instruments")
def instruments(
    request: Request, session: Db, segment: str | None = None, limit: Limit = 50
) -> dict[str, Any]:
    _headers(request)
    query = select(LiveInstrumentSnapshot)
    if segment is not None:
        if segment not in {"FIXTURE", "NSE_FO", "NSE_INDEX", "BSE_FO", "BSE_INDEX", "MCX_FO"}:
            raise HTTPException(422, "Unsupported market segment")
        query = query.where(LiveInstrumentSnapshot.segment == segment)
    rows = session.scalars(
        query.order_by(
            LiveInstrumentSnapshot.snapshot_date.desc(), LiveInstrumentSnapshot.id
        ).limit(limit)
    ).all()
    return {
        "items": [
            {
                "id": str(row.id),
                "instrument_key": row.provider_key,
                "segment": row.segment,
                "instrument_type": row.instrument_type,
                "expiry": row.expiry,
                "tick_size": str(row.tick_size) if row.tick_size is not None else None,
                "lot_size": row.lot_size,
                "snapshot_date": row.snapshot_date,
            }
            for row in rows
        ]
    }


@router.get("/quotes")
def quotes(instrument_keys: str, request: Request, session: Db) -> dict[str, Any]:
    _headers(request)
    keys = instrument_keys.split(",")
    if (
        not 1 <= len(keys) <= 32
        or len(set(keys)) != len(keys)
        or any(not 1 <= len(key) <= 250 or "|" not in key for key in keys)
    ):
        raise HTTPException(422, "Expected 1 to 32 distinct instrument keys")
    stream = session.scalar(
        select(LiveStream.id)
        .where(LiveStream.ended_at.is_(None))
        .order_by(LiveStream.started_at.desc())
        .limit(1)
    )
    now = session.execute(select(func.clock_timestamp())).scalar_one()
    gap = (
        session.scalar(
            select(func.max(LiveInputEvent.sequence)).where(
                LiveInputEvent.stream_id == stream,
                LiveInputEvent.kind == InputKind.GAP,
            )
        )
        or 0
        if stream is not None
        else 0
    )
    items = []
    for key in keys:
        fields = {}
        if stream is not None:
            for field in QuoteField:
                row = session.scalar(
                    select(LiveInputEvent)
                    .where(
                        LiveInputEvent.stream_id == stream,
                        LiveInputEvent.instrument_key == key,
                        LiveInputEvent.kind == InputKind.QUOTE_PATCH,
                        LiveInputEvent.sequence > gap,
                        LiveInputEvent.payload["fields"].has_key(field.value),
                    )
                    .order_by(LiveInputEvent.sequence.desc())
                    .limit(1)
                )
                if row is not None:
                    fields[field.value] = {
                        "value": row.payload["fields"][field.value],
                        "origin": row.origin,
                        "sequence": row.sequence,
                        "received_at": row.received_at,
                        "source_at": row.payload.get("field_source_times", {}).get(field.value),
                        "age_seconds": max(0, (now - row.received_at).total_seconds()),
                    }
        items.append(
            {
                "instrument_key": key,
                "status": "OBSERVED" if fields else "UNAVAILABLE",
                "fields": fields,
            }
        )
    return {"items": items}
