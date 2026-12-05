"""Persist verified metadata and bind exact keys into an immutable manifest."""

import json
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db.models.live import LiveInstrumentSnapshot, LivePolicy, LivePolicyInstrument
from app.domain.live.errors import LiveDomainError
from app.domain.live.values import canonical_hash
from app.infrastructure.live.upstox.metadata import DatedInstrument


def stage_manifest(
    session: Session,
    snapshots: tuple[DatedInstrument, ...],
    *,
    selection_reference: str,
    fixture_only: bool,
    model2_provisional: bool = False,
) -> LivePolicy:
    """Create or reuse one content-addressed manifest in the caller's transaction."""
    if (
        not 1 <= len(snapshots) <= 32
        or len({item.requirement.key for item in snapshots}) != len(snapshots)
        or len({item.session_date for item in snapshots}) != 1
        or not selection_reference.strip()
    ):
        raise LiveDomainError("Manifest requires unique dated keys and a selection reference")
    roles: dict[str, str] = {}
    for item in sorted(snapshots, key=lambda snapshot: snapshot.requirement.key):
        raw = {
            "provider": "upstox",
            "source": item.source,
            "record": json.loads(item.raw_json),
            "tick_conversion": (
                str(item.requirement.provider_tick_factor)
                if item.requirement.provider_tick_factor is not None
                else None
            ),
        }
        identity = {
            "provider_key": item.requirement.key,
            "snapshot_date": item.session_date,
            "content_hash": canonical_hash(raw),
        }
        row_id = session.scalar(
            insert(LiveInstrumentSnapshot)
            .values(
                id=uuid4(),
                **identity,
                created_at=item.fetched_at,
                raw_metadata=raw,
                segment=item.segment,
                instrument_type=item.requirement.instrument_type,
                expiry=item.requirement.expiry,
                tick_size=item.tick_size,
                lot_size=item.lot_size,
            )
            .on_conflict_do_nothing(constraint="uq_live_instrument_snapshot")
            .returning(LiveInstrumentSnapshot.id)
        )
        if row_id is None:
            row_id = session.execute(
                select(LiveInstrumentSnapshot.id).filter_by(**identity)
            ).scalar_one()
        roles[str(row_id)] = item.requirement.role
    body = {
        "instrument_snapshot_ids": sorted(roles),
        "roles": roles,
        "selection_reference": selection_reference,
        "fixture_only": fixture_only,
    }
    if model2_provisional:
        body["model2_provisional"] = True
    digest = canonical_hash(body)
    policy_id = session.scalar(
        insert(LivePolicy)
        .values(
            id=uuid4(),
            kind="INSTRUMENT_MANIFEST",
            version="1",
            body=body,
            body_hash=digest,
            fixture_only=fixture_only,
        )
        .on_conflict_do_nothing(constraint="uq_live_policy_hash")
        .returning(LivePolicy.id)
    )
    if policy_id is None:
        return session.execute(
            select(LivePolicy).filter_by(kind="INSTRUMENT_MANIFEST", body_hash=digest)
        ).scalar_one()
    session.add_all(
        LivePolicyInstrument(policy_id=policy_id, instrument_snapshot_id=UUID(instrument_id))
        for instrument_id in roles
    )
    session.flush()
    return session.execute(select(LivePolicy).where(LivePolicy.id == policy_id)).scalar_one()
