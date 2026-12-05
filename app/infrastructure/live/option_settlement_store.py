"""Official settlement publications and atomic, fill-free ledger resolution."""

from uuid import UUID, uuid5

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db.models.option_settlement import OptionSettlementPublication
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope
from app.domain.live.option_settlement import SettlementEvidence, SettlementResult
from app.domain.live.option_strategy import StrategyBinding
from app.domain.live.values import canonical_json


def save_publication(session: Session, evidence: SettlementEvidence) -> OptionSettlementPublication:
    old = session.scalar(
        select(OptionSettlementPublication).where(
            OptionSettlementPublication.body_hash == evidence.digest
        )
    )
    if old is not None:
        return old
    row = OptionSettlementPublication(
        index_name=evidence.index.value,
        expiry=evidence.expiry,
        fixture_only=evidence.fixture_only,
        available_at=evidence.available_at,
        body=evidence.model_dump(mode="json"),
        body_hash=evidence.digest,
    )
    session.add(row)
    session.flush()
    return row


def visible_publication(
    session: Session, binding: StrategyBinding, cut: InputEnvelope
) -> tuple[UUID, SettlementEvidence] | None:
    rows = session.scalars(
        select(OptionSettlementPublication)
        .where(
            OptionSettlementPublication.index_name == binding.scope.index.value,
            OptionSettlementPublication.expiry == binding.scope.expiry,
            OptionSettlementPublication.fixture_only == binding.fixture_only,
            OptionSettlementPublication.available_at <= cut.available_at,
        )
        .order_by(OptionSettlementPublication.available_at, OptionSettlementPublication.id)
    ).all()
    candidates = []
    for row in rows:
        evidence = SettlementEvidence.model_validate(row.body)
        if evidence.digest != row.body_hash or (
            evidence.index.value,
            evidence.expiry,
            evidence.fixture_only,
            evidence.available_at,
        ) != (row.index_name, row.expiry, row.fixture_only, row.available_at):
            raise LiveDomainError("Official settlement publication identity is invalid")
        candidates.append((row.id, evidence))
    manual = [
        (identity, evidence)
        for identity, evidence in candidates
        if evidence.method == "MANUAL_OFFICIAL"
    ]
    if manual:
        latest = max(evidence.available_at for _, evidence in manual)
        resolutions = [
            (identity, evidence) for identity, evidence in manual if evidence.available_at == latest
        ]
        if len({evidence.price for _, evidence in resolutions}) == 1:
            return resolutions[0]
    if len({evidence.price for _, evidence in candidates}) > 1:
        raise LiveDomainError("Conflicting verified settlement prices require operator review")
    return candidates[0] if candidates else None


def persist_settlement(
    session: Session,
    trial_id: UUID,
    publication_id: UUID,
    result: SettlementResult,
    cut: InputEnvelope,
) -> None:
    identity = uuid5(result.position_id, "official-settlement")
    held = session.execute(
        text("""SELECT status FROM paper_positions
        WHERE session_id=:sid AND id=:position FOR UPDATE"""),
        {"sid": trial_id, "position": result.position_id},
    ).scalar_one()
    if held not in {"OPEN", "UNRESOLVED"}:
        raise LiveDomainError("Settlement ledger position is already resolved")
    session.execute(
        text("""INSERT INTO option_paper_settlements
        (session_id,id,position_id,publication_id,stream_id,input_sequence,applied_at,result)
        VALUES(:sid,:id,:position,:publication,:stream,:sequence,:at,CAST(:result AS jsonb))"""),
        {
            "sid": trial_id,
            "id": identity,
            "position": result.position_id,
            "publication": publication_id,
            "stream": cut.stream_id,
            "sequence": cut.sequence,
            "at": result.applied_at,
            "result": canonical_json(result.model_dump(mode="json")).decode(),
        },
    )
    for ordinal, amount in enumerate((*result.leg_cash_flows, -result.fees)):
        session.execute(
            text("""INSERT INTO paper_ledger_entries
            (session_id,settlement_id,ordinal,kind,amount) VALUES(:sid,:id,:ordinal,:kind,:amount)"""),
            {
                "sid": trial_id,
                "id": identity,
                "ordinal": ordinal,
                "kind": "FEE" if ordinal == len(result.leg_cash_flows) else "CASH_FLOW",
                "amount": amount,
            },
        )
    session.execute(
        text("""UPDATE paper_positions SET status='CLOSED',settlement_id=:id,
        realized_gross=:gross,realized_net=:net WHERE session_id=:sid AND id=:position"""),
        {
            "sid": trial_id,
            "position": result.position_id,
            "id": identity,
            "gross": result.net_pnl + result.fees,
            "net": result.net_pnl,
        },
    )
    session.execute(
        text("""UPDATE paper_accounts SET cash=cash+:amount,revision=revision+1
        WHERE session_id=:sid"""),
        {"sid": trial_id, "amount": result.cash_flow - result.fees},
    )
    session.execute(
        text("""UPDATE paper_intents SET state='CANCELLED',reason='OFFICIAL_SETTLEMENT'
        WHERE session_id=:sid AND position_id=:position AND state IN ('ACTIVE','PENDING_ACTIVATION')"""),
        {"sid": trial_id, "position": result.position_id},
    )
