"""Import a reviewed official exchange price; the fenced runtime applies it once.

An explicit schema/notice review is required. No network request, broker order,
unverified `settle` field or provider last-price fallback is used here.
"""

import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.domain.live.option_settlement import (
    ReviewedSettlementMapping,
    SettlementEvidence,
    read_official_csv,
)
from app.infrastructure.live.option_settlement_store import save_publication


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mapping", type=Path, required=True)
    parser.add_argument("--source-file", type=Path, required=True)
    parser.add_argument("--notice-file", type=Path, required=True)
    parser.add_argument("--source-url", required=True)
    parser.add_argument("--published-at", type=datetime.fromisoformat, required=True)
    parser.add_argument("--method", choices=("VERIFIED_SOURCE", "MANUAL_OFFICIAL"), required=True)
    parser.add_argument("--fixture", action="store_true")
    args = parser.parse_args()
    try:
        mapping = ReviewedSettlementMapping.model_validate_json(args.mapping.read_bytes())
        raw = args.source_file.read_bytes()
        if hashlib.sha256(args.notice_file.read_bytes()).hexdigest() != mapping.notice_sha256:
            raise ValueError("Independent notice differs from the reviewed evidence")
        price = read_official_csv(raw, mapping)
        now = datetime.now(UTC)
        evidence = SettlementEvidence(
            index=mapping.index,
            expiry=mapping.expiry,
            price=price,
            source_url=args.source_url,
            source_reference=args.source_file.name,
            source_sha256=mapping.raw_sha256,
            source_field=mapping.price_field,
            notice_reference=mapping.notice_reference,
            notice_sha256=mapping.notice_sha256,
            verified_by=mapping.verified_by,
            verified_at=now,
            published_at=args.published_at,
            available_at=now,
            method=args.method,
            fixture_only=args.fixture,
        )
        engine = create_engine(get_settings().database_url)
        try:
            with Session(engine) as session, session.begin():
                row = save_publication(session, evidence)
                result = {
                    "status": "OFFICIAL_PRICE_IMPORTED",
                    "id": str(row.id),
                    "body_hash": row.body_hash,
                    "fixture_only": row.fixture_only,
                }
        finally:
            engine.dispose()
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, SQLAlchemyError):
        print(json.dumps({"status": "BLOCKED", "reason": "OFFICIAL_SETTLEMENT_IMPORT_FAILED"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
