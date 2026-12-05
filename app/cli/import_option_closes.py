"""Attach reviewed official daily-close CSV files to a new preparation revision."""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.domain.live.option_reference_import import OfficialCloseManifest
from app.infrastructure.live.option_preparation_store import (
    attach_official_history,
    preparation_summary,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preparation-id", required=True, type=UUID)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--manifest", required=True, type=Path)
    args = parser.parse_args()
    try:
        manifest = OfficialCloseManifest.model_validate_json(args.manifest.read_bytes())
        directory = args.manifest.resolve().parent
        files = {item.filename: (directory / item.filename).read_bytes() for item in manifest.files}
        engine = create_engine(get_settings().database_url)
        try:
            with Session(engine) as session, session.begin():
                row = attach_official_history(
                    session,
                    args.preparation_id,
                    owner=args.owner,
                    manifest=manifest,
                    files=files,
                    imported_at=datetime.now(UTC),
                )
                result = {"status": "OFFICIAL_CLOSE_HISTORY_IMPORTED", **preparation_summary(row)}
        finally:
            engine.dispose()
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, SQLAlchemyError):
        print(json.dumps({"status": "BLOCKED", "reason": "OFFICIAL_CLOSE_IMPORT_FAILED"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
