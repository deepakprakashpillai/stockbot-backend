"""Authenticated control and inspection for live paper trials."""

from datetime import datetime, time
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.api.dependencies import get_db_session
from app.api.schemas.live_trials import LiveCommandBody, LiveTrialCreate, LiveVersionCreate
from app.application.live.algorithms import create_fixture_version
from app.application.live.commands import create_fixture_trial, create_once, fixture_preflight
from app.application.live.model2_admission import (
    ADAPTER,
    available_setups,
    create_model2_trial,
    model2_preflight,
    supported_version,
)
from app.application.live.paper import report_paper
from app.db.models.algorithms import AlgorithmVersion
from app.db.models.live import (
    LiveDecision,
    LiveInputEvent,
    LiveQualityInterval,
    LiveRuntimeControl,
    LiveSessionStream,
    LiveStream,
    LiveTrialCommand,
    LiveTrialSession,
)
from app.db.repositories.live import (
    CommandConflictError,
    accept_command,
    list_decisions,
    list_trial_events,
)
from app.domain.live.errors import LiveDomainError
from app.domain.live.fixture_algorithm import FixtureAlgorithm
from app.domain.live.values import canonical_hash
from app.domain.model2.execution import ALGORITHM_CODE_VERSION, ALGORITHM_KEY
from app.domain.model2.market import EXCHANGE_ZONE
from app.domain.model2.parameters import Model2Parameters
from app.infrastructure.live.model2_runtime import DECODER_DIGEST

router = APIRouter(tags=["live-trials"])
Db = Annotated[Session, Depends(get_db_session)]
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]
Limit = Annotated[int, Query(ge=1, le=200)]
_FIXTURE = FixtureAlgorithm.descriptor


def _headers(request: Request, *, mutate: bool = False) -> str:
    principal = getattr(request.state, "principal", None)
    if not principal:
        raise HTTPException(401, "A valid local session is required")
    if mutate and not request.app.state.settings.live_trials_enabled:
        raise HTTPException(409, "Live trials are disabled")
    return str(principal)


def _trial(session: Session, trial_id: UUID, principal: str) -> LiveTrialSession:
    trial = session.get(LiveTrialSession, trial_id)
    if trial is None or trial.definition.get("algorithm", {}).get("owner", principal) != principal:
        raise HTTPException(404, "Live trial was not found")
    return trial


def _summary(trial: LiveTrialSession, *, healthy: bool) -> dict[str, Any]:
    active = trial.state in {"STARTING", "WARMING", "RUNNING"}
    return {
        "id": str(trial.id),
        "mode": trial.mode,
        "state": trial.state,
        "effective_state": "PAUSED" if active and not healthy else trial.state,
        "reason": "RECOVERY_REQUIRED" if active and not healthy else trial.reason,
        "sequence": trial.cursor,
        "revision": trial.revision,
        "definition_hash": trial.definition_hash,
    }


def _healthy(session: Session) -> bool:
    control = session.get(LiveRuntimeControl, "primary")
    return bool(
        control
        and control.owner_uuid
        and control.lease_expires_at
        and control.lease_expires_at > session.execute(select(func.clock_timestamp())).scalar_one()
    )


def _feed(session: Session, trial: LiveTrialSession) -> dict[str, Any]:
    model2 = trial.definition.get("algorithm", {}).get("model2_provisional") is True
    stream = trial.current_stream_id
    if model2 and trial.state == "PAUSED" and trial.reason != "MODEL2_SETTLEMENT_UNAVAILABLE":
        stream = (
            session.scalar(
                select(LiveStream.id)
                .where(
                    LiveStream.ended_at.is_(None),
                    LiveStream.decoder_digest == DECODER_DIGEST,
                )
                .limit(1)
            )
            or stream
        )
    events = select(LiveInputEvent).where(LiveInputEvent.stream_id == stream)
    if model2:
        keys = [item["provider_key"] for item in trial.definition["instruments"]]
        events = events.where(
            LiveInputEvent.instrument_key.in_(keys) | (LiveInputEvent.kind == "GAP")
        )
    latest = session.scalar(
        events.where(LiveInputEvent.kind.in_(("QUOTE_PATCH", "GAP")))
        .order_by(LiveInputEvent.sequence.desc())
        .limit(1)
    )
    update = session.scalar(
        events.where(LiveInputEvent.kind == "QUOTE_PATCH", LiveInputEvent.origin == "WS_UPDATE")
        .order_by(LiveInputEvent.sequence.desc())
        .limit(1)
    )
    now = session.execute(select(func.clock_timestamp())).scalar_one()
    status = "WAITING"
    if latest is not None:
        status = "STALE"
        if latest.kind == "GAP":
            status = "INTERRUPTED"
        elif (
            update
            and update.connection_generation == latest.connection_generation
            and (0 <= (now - update.received_at).total_seconds() <= 2 and _healthy(session))
        ):
            status = "RECEIVING"
    if model2:
        local = now.astimezone(EXCHANGE_ZONE)
        calendar = trial.definition["policies"]["CALENDAR"]["body"]
        if trial.state in {"STOPPED", "FAILED"}:
            status = "ENDED"
        elif status != "INTERRUPTED" and (
            local.date().isoformat() not in (calendar["entry_session"], calendar["expiry"])
            or not time(9, 15) <= local.time() < time(15, 30)
        ):
            status = "MARKET_CLOSED"
    return {
        "status": status,
        "last_update_at": update.received_at if update else None,
        "connection_generation": latest.connection_generation if latest else None,
    }


def _parse_key(key: str) -> None:
    if key not in {_FIXTURE.key, ALGORITHM_KEY}:
        raise HTTPException(404, "Live algorithm was not found")


def _version(row: AlgorithmVersion) -> dict[str, Any]:
    if row.algorithm_key == ALGORITHM_KEY:
        return {
            "id": str(row.id),
            "code_version": row.code_version,
            "adapter_version": ADAPTER,
            "name": row.name,
            "parameters": row.parameters,
            "schema_hash": canonical_hash(Model2Parameters.model_json_schema()),
            "fixture_only": False,
            "counted_trial": False,
        }
    return {
        "id": str(row.id),
        "code_version": row.code_version,
        "adapter_version": _FIXTURE.adapter_version,
        "schema_hash": canonical_hash({"schema": _FIXTURE.parameter_schema, "parameters": {}}),
        "name": row.name,
        "parameters": row.parameters,
        "fixture_only": True,
    }


@router.get("/live-algorithms")
def algorithms(request: Request) -> dict[str, Any]:
    _headers(request)
    return {
        "items": [
            {
                "key": _FIXTURE.key,
                "code_version": _FIXTURE.code_version,
                "adapter_version": _FIXTURE.adapter_version,
                "fixture_only": True,
                "modes": sorted(_FIXTURE.supported_modes),
            },
            {
                "key": ALGORITHM_KEY,
                "code_version": ALGORITHM_CODE_VERSION,
                "adapter_version": ADAPTER,
                "fixture_only": False,
                "modes": ["PAPER"],
                "counted_trial": False,
            },
        ]
    }


@router.get("/live-algorithms/{key}/schema")
def schema(key: str, request: Request) -> dict[str, Any]:
    _headers(request)
    _parse_key(key)
    if key == ALGORITHM_KEY:
        definition = Model2Parameters.model_json_schema()
        return {
            "key": key,
            "code_version": ALGORITHM_CODE_VERSION,
            "schema_id": ADAPTER,
            "schema_hash": canonical_hash(definition),
            "schema": definition,
            "fixture_only": False,
            "counted_trial": False,
        }
    return {
        "key": key,
        "code_version": _FIXTURE.code_version,
        "schema_id": _FIXTURE.parameter_schema,
        "schema_hash": canonical_hash({"schema": _FIXTURE.parameter_schema, "parameters": {}}),
        "schema": {"type": "object", "additionalProperties": False},
        "fixture_only": True,
    }


@router.get("/live-algorithms/{key}/versions")
def versions(key: str, request: Request, session: Db, limit: Limit = 50) -> dict[str, Any]:
    _headers(request)
    _parse_key(key)
    rows = session.scalars(
        select(AlgorithmVersion)
        .where(
            AlgorithmVersion.algorithm_key == key,
            AlgorithmVersion.archived.is_(False),
            AlgorithmVersion.code_version
            == (ALGORITHM_CODE_VERSION if key == ALGORITHM_KEY else _FIXTURE.code_version),
        )
        .order_by(AlgorithmVersion.version_number.desc())
        .limit(limit)
    )
    return {
        "items": [_version(row) for row in rows if key != ALGORITHM_KEY or supported_version(row)]
    }


@router.post("/live-algorithms/{key}/versions", status_code=201)
def save_version(
    key: str, body: LiveVersionCreate, request: Request, session: Db, idem: Key
) -> dict[str, Any]:
    principal = _headers(request, mutate=True)
    _parse_key(key)
    if key == ALGORITHM_KEY:
        raise HTTPException(422, "Model 2 paper uses the fixed primary version")
    if body.code_version != _FIXTURE.code_version or body.parameters:
        raise HTTPException(422, "The exact fixture version requires empty parameters")

    def create() -> dict[str, Any]:
        row = create_fixture_version(
            session,
            name=body.name,
            parameters=body.parameters,
            parent_id=body.parent_version_id,
            notes=body.notes,
        )
        return _version(row)

    try:
        result = create_once(
            session,
            principal=principal,
            scope=f"algorithm:{key}",
            key=idem,
            request=body.model_dump(mode="json"),
            create=create,
        )
        session.commit()
    except CommandConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except LiveDomainError:
        raise HTTPException(422, "Invalid fixture version") from None
    return result


@router.get("/live-algorithms/{key}/paper-setups")
def paper_setups(key: str, request: Request, session: Db) -> dict[str, Any]:
    _headers(request)
    if key != ALGORITHM_KEY:
        raise HTTPException(404, "Paper setup was not found")
    return {"items": available_setups(session, datetime.now(EXCHANGE_ZONE).date())}


@router.post("/live-trials/preflight")
def preflight(body: LiveTrialCreate, request: Request, session: Db) -> dict[str, Any]:
    _headers(request)
    version = session.get(AlgorithmVersion, body.algorithm_version_id)
    model2 = version is not None and version.algorithm_key == ALGORITHM_KEY
    blockers = (model2_preflight if model2 else fixture_preflight)(session, body.model_dump())
    settings = request.app.state.settings
    if not settings.live_trials_enabled or (
        body.mode == "PAPER" and not settings.live_paper_enabled
    ):
        blockers.append("LIVE_TRIALS_DISABLED")
    if not _healthy(session) or (
        model2
        and session.scalar(
            select(LiveStream.id)
            .where(
                LiveStream.ended_at.is_(None),
                LiveStream.decoder_digest == DECODER_DIGEST,
            )
            .limit(1)
        )
        is None
    ):
        blockers.append("RUNTIME_UNAVAILABLE")
    if (
        model2
        and session.execute(
            text("""
        SELECT EXISTS (SELECT 1 FROM paper_positions WHERE status IN ('OPEN','UNRESOLVED'))
    """)
        ).scalar_one()
    ):
        blockers.append("OPEN_OR_UNRESOLVED_POSITION")
    active = (
        session.scalar(
            select(func.count())
            .select_from(LiveTrialSession)
            .where(LiveTrialSession.state.in_(("STARTING", "WARMING", "RUNNING", "STOPPING")))
        )
        or 0
    )
    if active >= 1:
        blockers.append("CAPACITY_REACHED")
    return {
        "ready": not blockers,
        "blockers": blockers,
        "warnings": ["PROVISIONAL_QUOTE_AGE", "NOT_A_COUNTED_TRIAL"]
        if model2
        else ["FIXTURE_ONLY"],
        "capacity": {"active": active, "maximum": 1},
        "required_capabilities": ["UPSTOX_MARKET_DATA"] if model2 else ["SYNTHETIC_JOURNAL"],
        "request_hash": canonical_hash(body.model_dump(mode="json")),
        "actual_execution": False,
    }


@router.post("/live-trials", status_code=201)
def create(body: LiveTrialCreate, request: Request, session: Db, idem: Key) -> dict[str, Any]:
    principal = _headers(request, mutate=True)
    if body.mode == "PAPER" and not request.app.state.settings.live_paper_enabled:
        raise HTTPException(409, "Paper trials are disabled")
    version = session.get(AlgorithmVersion, body.algorithm_version_id)
    model2 = version is not None and version.algorithm_key == ALGORITHM_KEY

    def create_trial() -> dict[str, Any]:
        if model2:
            return create_model2_trial(session, body.model_dump(), principal)
        return create_fixture_trial(session, body.model_dump())

    try:
        result = create_once(
            session,
            principal=principal,
            scope="trial",
            key=idem,
            request=body.model_dump(mode="json"),
            create=create_trial,
        )
        session.commit()
    except CommandConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    except LiveDomainError as exc:
        raise HTTPException(422, str(exc)) from None
    return result


@router.get("/live-trials")
def trials(
    request: Request, session: Db, limit: Limit = 50, after: UUID | None = None
) -> dict[str, Any]:
    principal = _headers(request)
    owner = LiveTrialSession.definition["algorithm"]["owner"].astext
    query = select(LiveTrialSession).where(owner.is_(None) | (owner == principal))
    if after is not None:
        marker = _trial(session, after, principal)
        query = query.where(
            (LiveTrialSession.created_at > marker.created_at)
            | (
                (LiveTrialSession.created_at == marker.created_at)
                & (LiveTrialSession.id > marker.id)
            )
        )
    rows = session.scalars(
        query.order_by(LiveTrialSession.created_at, LiveTrialSession.id).limit(limit + 1)
    ).all()
    healthy = _healthy(session)
    return {
        "items": [_summary(trial, healthy=healthy) for trial in rows[:limit]],
        "next_cursor": str(rows[limit - 1].id) if len(rows) > limit else None,
    }


@router.get("/live-trials/{trial_id}")
def trial_detail(trial_id: UUID, request: Request, session: Db) -> dict[str, Any]:
    principal = _headers(request)
    trial = _trial(session, trial_id, principal)
    gaps = session.scalars(
        select(LiveQualityInterval)
        .where(
            LiveQualityInterval.stream_id.in_(
                select(LiveSessionStream.stream_id).where(LiveSessionStream.session_id == trial_id)
            ),
            (
                LiveQualityInterval.session_id.is_(None)
                | (LiveQualityInterval.session_id == trial_id)
            ),
        )
        .order_by(LiveQualityInterval.start_sequence.desc())
        .limit(32)
    )
    return _summary(trial, healthy=_healthy(session)) | {
        "definition": trial.definition,
        "feed": _feed(session, trial),
        "latest_decision": (
            _decision(latest)
            if (
                latest := session.scalar(
                    select(LiveDecision)
                    .where(LiveDecision.session_id == trial.id)
                    .order_by(LiveDecision.source_sequence.desc(), LiveDecision.ordinal.desc())
                    .limit(1)
                )
            )
            else None
        ),
        "gaps": [
            {
                "id": str(gap.id),
                "cause": gap.cause,
                "start_sequence": gap.start_sequence,
                "started_at": gap.started_at,
                "ended_at": gap.ended_at,
                "acknowledged": gap.acknowledgement is not None,
            }
            for gap in gaps
        ],
    }


@router.post("/live-trials/{trial_id}/commands", status_code=202)
def command(
    trial_id: UUID, body: LiveCommandBody, request: Request, session: Db, idem: Key
) -> dict[str, Any]:
    principal = _headers(request, mutate=True)
    trial = _trial(session, trial_id, principal)
    if (
        body.command in {"START", "RESUME"}
        and trial.mode == "PAPER"
        and not request.app.state.settings.live_paper_enabled
    ):
        raise HTTPException(409, "Paper trials are disabled")
    try:
        accepted = accept_command(
            session,
            session_id=trial_id,
            principal=principal,
            idempotency_key=idem,
            command=body.command,
            expected_revision=body.expected_revision,
            request_body={
                "acknowledged_gap_ids": [str(item) for item in body.acknowledged_gap_ids]
            },
        )
        session.commit()
    except CommandConflictError as exc:
        raise HTTPException(409, str(exc)) from None
    return _command(accepted)


def _command(row: LiveTrialCommand) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "session_id": str(row.session_id),
        "command": row.command,
        "status": row.status,
        "barrier_sequence": row.barrier_sequence,
        "result": row.result,
    }


@router.get("/live-trial-commands/{command_id}")
def command_status(command_id: UUID, request: Request, session: Db) -> dict[str, Any]:
    principal = _headers(request)
    row = session.get(LiveTrialCommand, command_id)
    if row is None or row.principal != principal:
        raise HTTPException(404, "Live command was not found")
    return _command(row)


@router.get("/live-trials/{trial_id}/events")
def events(
    trial_id: UUID,
    request: Request,
    session: Db,
    limit: Limit = 50,
    after: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    _trial(session, trial_id, _headers(request))
    rows = list_trial_events(session, session_id=trial_id, after=after, limit=limit + 1)
    return {
        "items": [
            {"sequence": row.sequence, "event_type": row.event_type, "payload": row.payload}
            for row in rows[:limit]
        ],
        "next_cursor": rows[limit - 1].sequence if len(rows) > limit else None,
    }


def _decision(row: LiveDecision) -> dict[str, Any]:
    return {
        "sequence": row.source_sequence,
        "ordinal": row.ordinal,
        "type": row.decision_type,
        "reasons": row.reason_codes,
        "inputs": row.input_references,
        "features": row.feature_references,
        "outputs": row.outputs,
    }


@router.get("/live-trials/{trial_id}/decisions")
def decisions(
    trial_id: UUID,
    request: Request,
    session: Db,
    limit: Limit = 50,
    after_sequence: Annotated[int, Query(ge=0)] = 0,
    after_ordinal: Annotated[int, Query(ge=-1)] = -1,
) -> dict[str, Any]:
    _trial(session, trial_id, _headers(request))
    rows = list_decisions(
        session,
        session_id=trial_id,
        after_sequence=after_sequence,
        after_ordinal=after_ordinal,
        limit=limit + 1,
    )
    return {
        "items": [_decision(row) for row in rows[:limit]],
        "next_cursor": [rows[limit - 1].source_sequence, rows[limit - 1].ordinal]
        if len(rows) > limit
        else None,
    }


_PAPER_COLLECTIONS = {
    "intents": (
        "paper_intents",
        "id",
        "id,position_id,action,state,legs,activation_sequence,expires_at,reason",
    ),
    "positions": (
        "paper_positions",
        "id",
        "id,status,entry_intent_id,exit_intent_id,realized_gross,realized_net",
    ),
    "ledger": ("paper_ledger_entries", "sequence", "sequence,intent_id,ordinal,kind,amount"),
}


@router.get("/live-trials/{trial_id}/report")
def report(trial_id: UUID, request: Request, session: Db) -> dict[str, Any]:
    principal = _headers(request)
    if not session.in_transaction():
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    trial = _trial(session, trial_id, principal)
    summary = _summary(trial, healthy=_healthy(session))
    info = summary | {
        "definition": trial.definition,
        "fixture_only": trial.definition.get("algorithm", {}).get("fixture_only", True),
        "counted_trial": False,
        "actual_execution": False,
    }
    if trial.mode != "PAPER":
        return info | {"paper": None}
    account = (
        session.execute(text("SELECT * FROM paper_accounts WHERE session_id=:id"), {"id": trial_id})
        .mappings()
        .one_or_none()
    )
    if account is None:
        return info | {"paper": None}
    positions = (
        session.execute(
            text("""
        SELECT count(*) FILTER (WHERE status='OPEN') AS opened,
               count(*) FILTER (WHERE status='UNRESOLVED') AS unresolved,
               count(*) FILTER (WHERE status='CLOSED') AS closed,
                       COALESCE(sum(realized_gross),0) AS gross, COALESCE(sum(realized_net),0) AS net,
                       count(*) FILTER (WHERE status='CLOSED' AND realized_net>0) AS wins,
                       COALESCE(sum(realized_net) FILTER (WHERE realized_net>0),0) AS gains,
                       COALESCE(-sum(realized_net) FILTER (WHERE realized_net<0),0) AS losses
        FROM paper_positions WHERE session_id=:id
    """),
            {"id": trial_id},
        )
        .mappings()
        .one()
    )
    ledger_totals = (
        session.execute(
            text("""
        SELECT COALESCE(sum(amount),0) AS total,
               COALESCE(-sum(amount) FILTER (WHERE kind='FEE'),0) AS fees
        FROM paper_ledger_entries WHERE session_id=:id
    """),
            {"id": trial_id},
        )
        .mappings()
        .one()
    )
    current_mark = None
    last_valid = (
        session.execute(
            text("""
        SELECT m.gross,m.net_estimate,m.input_sequence,e.available_at,
               (SELECT min(q.received_at) FROM jsonb_each_text(m.evidence) AS reference
                JOIN live_input_events q ON q.sequence=CAST(reference.value AS bigint))
                   AS oldest_quote
        FROM paper_marks m JOIN paper_positions p ON (p.session_id,p.id)=(m.session_id,m.position_id)
        JOIN live_input_events e ON e.sequence=m.input_sequence
        WHERE m.session_id=:id AND p.status='OPEN' AND m.gross IS NOT NULL
        ORDER BY m.input_sequence DESC LIMIT 1
    """),
            {"id": trial_id},
        )
        .mappings()
        .one_or_none()
    )
    if (
        last_valid
        and summary["effective_state"] == "RUNNING"
        and last_valid["input_sequence"] == trial.cursor
        and last_valid["oldest_quote"] is not None
        and positions["opened"] == 1
        and positions["unresolved"] == 0
    ):
        now = session.execute(select(func.clock_timestamp())).scalar_one()
        age_limit = trial.definition["policies"]["PAPER"]["body"]["max_quote_age_ms"]
        if 0 <= (now - last_valid["oldest_quote"]).total_seconds() * 1000 <= age_limit:
            current_mark = last_valid["gross"]
    closed = positions["closed"]
    return info | {
        "paper": report_paper(
            account["starting_capital"],
            account["cash"],
            ledger_totals["total"],
            realized_gross=positions["gross"],
            realized_net=positions["net"],
            opened=positions["opened"],
            closed=positions["closed"],
            unresolved=positions["unresolved"],
            liquidation=current_mark,
        )
        | {
            "costs": str(ledger_totals["fees"]),
            "win_rate": str(Decimal(positions["wins"]) / closed) if closed else None,
            "profit_factor": str(positions["gains"] / positions["losses"])
            if positions["losses"]
            else None,
            "last_valid_mark": jsonable_encoder(dict(last_valid), custom_encoder={Decimal: str})
            if last_valid
            else None,
        },
    }


def _paper_rows(
    trial_id: UUID,
    collection: Literal["intents", "positions", "ledger"],
    request: Request,
    session: Db,
    limit: Limit = 50,
    after: str | None = None,
) -> dict[str, Any]:
    _trial(session, trial_id, _headers(request))
    table, column, fields = _PAPER_COLLECTIONS[collection]
    parameters: dict[str, object] = {"id": trial_id, "limit": limit + 1}
    clause = ""
    if after is not None:
        try:
            marker = int(after) if column == "sequence" else UUID(after)
            if isinstance(marker, int) and not 0 < marker < 2**63:
                raise ValueError
        except ValueError:
            raise HTTPException(422, "Invalid collection cursor") from None
        parameters["after"] = marker
        clause = f"AND {column}>:after"
    rows = (
        session.execute(
            text(
                f"SELECT {fields} FROM {table} WHERE session_id=:id {clause} ORDER BY {column} LIMIT :limit"
            ),
            parameters,
        )
        .mappings()
        .all()
    )
    return {
        "items": jsonable_encoder(
            [dict(row) for row in rows[:limit]], custom_encoder={Decimal: str}
        ),
        "next_cursor": str(rows[limit - 1][column]) if len(rows) > limit else None,
    }


@router.get("/live-trials/{trial_id}/intents")
def intents(
    trial_id: UUID, request: Request, session: Db, limit: Limit = 50, after: str | None = None
) -> dict[str, Any]:
    return _paper_rows(trial_id, "intents", request, session, limit, after)


@router.get("/live-trials/{trial_id}/positions")
def positions(
    trial_id: UUID, request: Request, session: Db, limit: Limit = 50, after: str | None = None
) -> dict[str, Any]:
    return _paper_rows(trial_id, "positions", request, session, limit, after)


@router.get("/live-trials/{trial_id}/ledger")
def ledger(
    trial_id: UUID, request: Request, session: Db, limit: Limit = 50, after: str | None = None
) -> dict[str, Any]:
    return _paper_rows(trial_id, "ledger", request, session, limit, after)
