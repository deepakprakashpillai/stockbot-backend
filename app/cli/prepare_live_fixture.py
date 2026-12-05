"""Stage explicit synthetic inputs in a disposable migrated test database."""

import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.application.live.algorithms import create_fixture_version
from app.core.config import get_settings
from app.db.models.live import LivePolicy
from app.domain.live.clock import EXCHANGE_ZONE
from app.domain.live.metadata import InstrumentRequirement, InstrumentType
from app.domain.live.values import canonical_hash, canonical_json
from app.infrastructure.live.upstox.instrument_store import stage_manifest
from app.infrastructure.live.upstox.metadata import DatedInstrument


def _policy(session: Session, kind: str, body: dict[str, object]) -> str:
    digest = canonical_hash(body)
    session.execute(
        insert(LivePolicy)
        .values(
            id=uuid4(),
            kind=kind,
            version="1",
            body=body,
            body_hash=digest,
            fixture_only=True,
        )
        .on_conflict_do_nothing(index_elements=[LivePolicy.body_hash])
    )
    return str(
        session.execute(select(LivePolicy.id).where(LivePolicy.body_hash == digest)).scalar_one()
    )


def main() -> int:
    database_url = os.environ.get("STOCKBOT_TEST_DATABASE_URL")
    if get_settings().environment != "test" or not database_url:
        print("Fixture preparation requires a migrated test database.")
        return 1
    engine = create_engine(database_url)
    try:
        with Session(engine) as session, session.begin():
            now = datetime.now(UTC)
            session_date = now.astimezone(EXCHANGE_ZONE).date()
            expiry = session_date + timedelta(days=1)
            contracts = []
            definitions: tuple[tuple[str, str, InstrumentType], ...] = (
                ("INDEX", "signal", "INDEX"),
                ("A", "buy", "CE"),
                ("B", "sell", "CE"),
            )
            for key, role, kind in definitions:
                requirement = InstrumentRequirement(
                    f"FIXTURE|{key}",
                    key,
                    "NSE",
                    kind,
                    role,
                    expiry if kind != "INDEX" else None,
                    "FIXTURE|INDEX" if kind != "INDEX" else None,
                    Decimal("1") if kind != "INDEX" else None,
                )
                contracts.append(
                    DatedInstrument(
                        requirement,
                        session_date,
                        now,
                        "FIXTURE",
                        10 if kind != "INDEX" else None,
                        Decimal("1") if kind != "INDEX" else None,
                        canonical_json({"fixture_only": True, "instrument_key": requirement.key}),
                    )
                )
            manifest = stage_manifest(
                session,
                tuple(contracts),
                selection_reference="worked-example",
                fixture_only=True,
            )
            version = create_fixture_version(
                session, name="Worked-example synthetic fixture", parameters={}
            )
            definition = {
                "name": "Worked-example synthetic fixture",
                "mode": "PAPER",
                "algorithm_version_id": str(version.id),
                "live_adapter_version": "1",
                "instrument_manifest_id": str(manifest.id),
                "feature_policy_id": _policy(session, "FEATURE", {"fixture": "features.v1"}),
                "calendar_snapshot_id": _policy(session, "CALENDAR", {"fixture": "calendar.v1"}),
                "paper_policy_id": _policy(
                    session,
                    "PAPER",
                    {
                        "activation_delay_ms": 0,
                        "max_quote_age_ms": 1000,
                        "max_cross_leg_skew_ms": 500,
                        "depth_participation": "1",
                        "adverse_slippage_bps": "0",
                        "intent_lifetime_ms": 10000,
                        "basket_fee": "5",
                        "maximum_reserved_loss": "400",
                    },
                ),
                "starting_capital": "10000",
                "approval_references": ["SYNTHETIC_WORKED_EXAMPLE"],
            }
        print(json.dumps(definition, sort_keys=True))
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
