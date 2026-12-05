"""Export a bounded, read-only trial evidence snapshot from a local test database."""

import argparse
import os
import shutil
import sys
from collections.abc import Generator, Mapping
from tempfile import SpooledTemporaryFile
from typing import Any
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.application.live.evidence_export import EXPORT_FIELDS, MAX_EXPORT_ROWS, write_evidence
from app.db.models.live import LiveTrialSession
from app.domain.live.errors import LiveDomainError

_TABLES = {
    "account": ("paper_accounts", "session_id"),
    "decision": ("live_decisions", "source_sequence, ordinal"),
    "intent": ("paper_intents", "id"),
    "fill": ("paper_fills", "intent_id, leg_ordinal"),
    "position": ("paper_positions", "id"),
    "ledger": ("paper_ledger_entries", "sequence"),
    "mark": ("paper_marks", "input_sequence, position_id"),
}


def evidence_rows(
    session: Session, trial_id: UUID, start: int, end: int, max_rows: int
) -> Generator[tuple[str, Mapping[str, Any]], None, None]:
    trial = session.get(LiveTrialSession, trial_id)
    if trial is None or not 0 < start <= end <= trial.cursor:
        raise LiveDomainError("Select a range within an existing trial's journal cursor")
    yield "trial", {key: getattr(trial, key) for key in EXPORT_FIELDS["trial"]}
    for kind, policy in sorted(trial.definition.get("policies", {}).items()):
        yield "policy", policy | {"kind": kind}
    for instrument in trial.definition.get("instruments", ()):
        yield "instrument", instrument

    queries = {
        "input": f"""
            SELECT {", ".join("e." + col for col in EXPORT_FIELDS["input"])}
            FROM live_input_events e
            JOIN live_session_streams s ON s.stream_id=e.stream_id
            WHERE s.session_id=:trial AND e.created_at>=s.created_at
              AND e.sequence BETWEEN :start AND :end
            ORDER BY e.sequence LIMIT :limit
        """,
        "gap": f"""
            SELECT {", ".join("g." + col for col in EXPORT_FIELDS["gap"])}
            FROM live_quality_intervals g
            JOIN live_session_streams s ON s.stream_id=g.stream_id
            WHERE s.session_id=:trial AND (g.session_id IS NULL OR g.session_id=:trial)
             AND g.start_sequence<=:end AND (g.end_sequence IS NULL OR g.end_sequence>=:start)
            ORDER BY g.start_sequence,g.id LIMIT :limit
        """,
    }
    queries.update(
        {
            name: f"SELECT {', '.join(EXPORT_FIELDS[name])} FROM {table} "
            f"WHERE session_id=:trial ORDER BY {order} LIMIT :limit"
            for name, (table, order) in _TABLES.items()
        }
    )
    params = {"trial": trial_id, "start": start, "end": end, "limit": max_rows + 1}
    for name, query in queries.items():
        result = session.execute(text(query).execution_options(yield_per=100), params)
        try:
            for row in result.mappings():
                yield name, {key: row[key] for key in EXPORT_FIELDS[name]}
        finally:
            result.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial_id", type=UUID)
    parser.add_argument("start", type=int)
    parser.add_argument("end", type=int)
    parser.add_argument("--max-rows", type=int, default=MAX_EXPORT_ROWS)
    args = parser.parse_args()
    url = os.environ.get("STOCKBOT_TEST_DATABASE_URL")
    if (
        os.environ.get("STOCKBOT_ENV") != "test"
        or not url
        or make_url(url).host not in {"127.0.0.1", "localhost"}
    ):
        parser.error("A local PostgreSQL test database is required")
    engine = create_engine(url)
    try:
        with Session(engine) as session, SpooledTemporaryFile(max_size=128 * 1024) as buffer:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            rows = evidence_rows(session, args.trial_id, args.start, args.end, args.max_rows)
            try:
                write_evidence(buffer, rows, start=args.start, end=args.end, max_rows=args.max_rows)
            finally:
                rows.close()
            buffer.seek(0)
            shutil.copyfileobj(buffer, sys.stdout.buffer)
    except (LiveDomainError, SQLAlchemyError, ValueError, KeyError):
        parser.exit(1, "Unable to export trial evidence within the selected range and limits.\n")
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
