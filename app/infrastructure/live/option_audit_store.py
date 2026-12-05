"""Bounded daily audit reads shared by HTTP and the local CLI."""

from collections.abc import Generator, Mapping
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.application.live.option_period_reporting import period_bounds


def daily_rows(
    session: Session, trial_id: UUID, day: date, *, max_rows: int
) -> Generator[tuple[str, Mapping[str, Any]], None, None]:
    start, end = period_bounds(day, day)
    params = {
        "sid": trial_id,
        "start": start,
        "end": end,
        "limit": max_rows + 1,
    }
    queries = {
        "operator_or_alert": """SELECT e.sequence,e.event_type,e.version,e.payload,e.created_at,
            e.command_id,c.command,c.principal,c.request_body,
            coalesce((e.payload->>'requested_at')::timestamptz,i.available_at,e.created_at) event_time
            FROM live_trial_events e LEFT JOIN live_trial_commands c
              ON (c.session_id,c.id)=(e.session_id,e.command_id)
            LEFT JOIN live_input_events i ON i.sequence=coalesce(
              CASE WHEN e.payload->>'source_sequence' ~ '^[0-9]+$' THEN (e.payload->>'source_sequence')::bigint END,
              c.barrier_sequence)
            WHERE e.session_id=:sid AND (e.event_type LIKE 'OPTION_%' OR e.event_type IN ('COMMAND_APPLIED','COMMAND_REJECTED'))
              AND coalesce((e.payload->>'requested_at')::timestamptz,i.available_at,e.created_at)>=:start
              AND coalesce((e.payload->>'requested_at')::timestamptz,i.available_at,e.created_at)<:end
            ORDER BY e.sequence LIMIT :limit""",
        "decision": """SELECT d.*,i.available_at event_time FROM live_decisions d
            JOIN live_input_events i ON i.sequence=d.source_sequence
            WHERE d.session_id=:sid AND i.available_at>=:start AND i.available_at<:end
            ORDER BY d.source_sequence,d.ordinal LIMIT :limit""",
        "fill": """SELECT *,filled_at event_time FROM paper_fills WHERE session_id=:sid
            AND filled_at>=:start AND filled_at<:end ORDER BY filled_at,intent_id,leg_ordinal LIMIT :limit""",
        "settlement": """SELECT *,applied_at event_time FROM option_paper_settlements WHERE session_id=:sid
            AND applied_at>=:start AND applied_at<:end ORDER BY applied_at,id LIMIT :limit""",
        "ledger": """SELECT l.*,coalesce(s.applied_at,f.at) event_time FROM paper_ledger_entries l
            LEFT JOIN option_paper_settlements s ON (l.session_id,l.settlement_id)=(s.session_id,s.id)
            LEFT JOIN (SELECT session_id,intent_id,min(filled_at) at FROM paper_fills
              WHERE session_id=:sid GROUP BY session_id,intent_id) f
              ON (l.session_id,l.intent_id)=(f.session_id,f.intent_id)
            WHERE l.session_id=:sid AND coalesce(s.applied_at,f.at)>=:start
              AND coalesce(s.applied_at,f.at)<:end ORDER BY l.sequence LIMIT :limit""",
    }
    for kind, sql in queries.items():
        result = session.execute(text(sql).execution_options(yield_per=100), params)
        try:
            for row in result.mappings():
                yield kind, {str(key): value for key, value in row.items()}
        finally:
            result.close()
