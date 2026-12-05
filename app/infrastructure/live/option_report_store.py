"""Bounded read-only evidence retrieval; caller owns one consistent snapshot."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.application.live.option_reporting import ReportTotals, reconcile_report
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
