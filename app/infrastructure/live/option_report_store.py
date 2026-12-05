"""Bounded read-only evidence retrieval; caller owns one consistent snapshot."""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.application.live.option_period_reporting import period_bounds
from app.application.live.option_reporting import (
    ReportTotals,
    open_margin_report,
    reconcile_report,
)
from app.domain.live.errors import LiveDomainError
from app.domain.live.option_settlement import SettlementEvidence
from app.domain.live.option_strategy import OptionCheckpoint
from app.infrastructure.live.option_execution_store import OptionExecutionStore

MAX_REPORT_ROWS = 10_000


def read_report(
    session: Session,
    trial_id: UUID,
    checkpoint: OptionCheckpoint,
    execution: OptionExecutionStore,
) -> tuple[ReportTotals, dict[str, list[dict[str, Any]]]]:
    records = {}
    # These names are fixed source constants, never client input.
    for kind, table, order in (
        ("fills", "paper_fills", "filled_at,intent_id,leg_ordinal"),
        ("ledger", "paper_ledger_entries", "sequence"),
        ("positions", "paper_positions", "id"),
        ("settlements", "option_paper_settlements", "applied_at,id"),
    ):
        rows = (
            session.execute(
                text(f"SELECT * FROM {table} WHERE session_id=:sid ORDER BY {order} LIMIT :limit"),
                {"sid": trial_id, "limit": MAX_REPORT_ROWS + 1},
            )
            .mappings()
            .all()
        )
        if len(rows) > MAX_REPORT_ROWS:
            raise LiveDomainError("Report exceeds its evidence bound")
        records[kind] = [dict(row) for row in rows]
    for row in records["settlements"]:
        publication = (
            session.execute(
                text(
                    "SELECT body,body_hash,index_name,expiry,fixture_only,available_at "
                    "FROM option_settlement_publications WHERE id=:id"
                ),
                {"id": row["publication_id"]},
            )
            .mappings()
            .one_or_none()
        )
        if publication is None:
            raise LiveDomainError("Report settlement publication is missing")
        evidence = SettlementEvidence.model_validate(publication["body"])
        if (
            evidence.digest != publication["body_hash"]
            or evidence.model_dump(mode="json") != row["result"]["evidence"]
            or (evidence.index.value, evidence.expiry, evidence.fixture_only, evidence.available_at)
            != (
                publication["index_name"],
                publication["expiry"],
                publication["fixture_only"],
                publication["available_at"],
            )
            or evidence.index != execution.binding.scope.index
            or evidence.expiry != execution.binding.scope.expiry
            or evidence.fixture_only != execution.binding.fixture_only
            or row["input_sequence"] > checkpoint.sequence
        ):
            raise LiveDomainError("Report settlement publication differs from its result")
    account = (
        session.execute(
            text("SELECT currency,starting_capital,cash FROM paper_accounts WHERE session_id=:sid"),
            {"sid": trial_id},
        )
        .mappings()
        .one_or_none()
    )
    totals = reconcile_report(
        execution.state.account,
        checkpoint.position,
        execution.settings.capital,
        dict(account) if account is not None else None,
        records,
        pending_request=checkpoint.pending_request is not None,
    )
    return totals, records


_OPEN_POSITIONS = """
SELECT i.session_id AS trial_id, i.model, i.index_name AS index, p.id AS position_id,
       i.shadow, d.outputs
FROM option_strategy_instances i
JOIN paper_positions p ON p.session_id = i.session_id
JOIN (SELECT session_id, intent_id, min(filled_at) AS at FROM paper_fills
      GROUP BY session_id, intent_id) ef
  ON (ef.session_id, ef.intent_id) = (p.session_id, p.entry_intent_id)
LEFT JOIN (SELECT session_id, intent_id, min(filled_at) AS at FROM paper_fills
           GROUP BY session_id, intent_id) xf
  ON (xf.session_id, xf.intent_id) = (p.session_id, p.exit_intent_id)
LEFT JOIN option_paper_settlements s ON (s.session_id, s.id) = (p.session_id, p.settlement_id)
LEFT JOIN LATERAL (
    SELECT outputs FROM live_decisions
    WHERE session_id = p.session_id AND outputs->>'intent_id' = p.entry_intent_id::text
      AND outputs->>'filled' = 'true' AND outputs ? 'maximum_loss'
    ORDER BY source_sequence, ordinal LIMIT 1) d ON true
WHERE i.owner = :owner AND ef.at < :end
  AND (coalesce(xf.at, s.applied_at) IS NULL OR coalesce(xf.at, s.applied_at) >= :end)
ORDER BY i.model, i.index_name, p.id
LIMIT :limit
"""


def read_open_margin(session: Session, owner: str, day: date) -> dict[str, Any]:
    """Owner-wide D06 margin total over positions open at the end of ``day`` (IST).

    Read-only; spans every model and index (and shadow configurations, flagged per row) the
    owner has. Bounded like the other report reads.
    """
    _, end = period_bounds(day, day)
    rows = (
        session.execute(
            text(_OPEN_POSITIONS), {"owner": owner, "end": end, "limit": MAX_REPORT_ROWS + 1}
        )
        .mappings()
        .all()
    )
    if len(rows) > MAX_REPORT_ROWS:
        raise LiveDomainError("Open-margin report exceeds its evidence bound")
    report = open_margin_report([dict(row) for row in rows])
    shadow = {str(row["position_id"]) for row in rows if row["shadow"]}
    for position in report["positions"]:
        position["shadow"] = str(position["position_id"]) in shadow
    report["as_of_day"] = day
    return report
