"""Read-only owner-scoped daily CSV; emits only a complete bounded export."""

import argparse
import shutil
import sys
from datetime import date
from tempfile import SpooledTemporaryFile
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.application.live.option_daily_export import MAX_ROWS, write_daily_audit
from app.core.config import get_settings
from app.db.models.live import LiveTrialSession
from app.db.models.option_strategy import OptionStrategyInstance
from app.db.repositories.option_strategy import restore_option_strategy
from app.infrastructure.live.option_audit_store import daily_rows
from app.infrastructure.live.option_report_store import read_open_margin


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trial-id", required=True, type=UUID)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--day", required=True, type=date.fromisoformat)
    parser.add_argument("--max-rows", type=int, default=MAX_ROWS)
    args = parser.parse_args()
    if not 1 <= args.max_rows <= MAX_ROWS:
        parser.error("Choose a row bound between 1 and 50000")
    engine = create_engine(get_settings().database_url)
    try:
        with (
            Session(engine) as session,
            SpooledTemporaryFile(
                mode="w+", encoding="utf-8", newline="", max_size=128 * 1024
            ) as buffer,
        ):
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            trial = session.get_one(LiveTrialSession, args.trial_id)
            instance = session.get(OptionStrategyInstance, trial.id)
            if instance is None or instance.owner != args.owner:
                raise ValueError("Operator does not own this expanded paper session")
            binding, _ = restore_option_strategy(trial, instance)
            rows = daily_rows(session, trial.id, args.day, max_rows=args.max_rows)
            try:
                write_daily_audit(
                    buffer,
                    rows,
                    scope={
                        "trial_id": str(trial.id),
                        "fixture_only": binding.fixture_only,
                        **binding.scope.model_dump(mode="json"),
                    },
                    max_rows=args.max_rows,
                    open_margin=read_open_margin(session, args.owner, args.day),
                )
            finally:
                rows.close()
            buffer.seek(0)
            shutil.copyfileobj(buffer, sys.stdout)
    except (ValueError, SQLAlchemyError):
        parser.exit(1, "Unable to produce a complete owner-scoped daily export.\n")
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
