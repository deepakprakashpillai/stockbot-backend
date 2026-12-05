"""Authenticated owner-scoped inspection and asynchronously admitted paper commands."""

from datetime import date
from hashlib import sha256
from tempfile import SpooledTemporaryFile
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.dependencies import get_db_session
from app.api.option_catalogue import catalogue
from app.api.option_feed import read_feed
from app.api.option_inspection import trial_detail, trial_summary
from app.api.option_setups import inspect_preflight, setup_catalogue
from app.api.option_status import latest_decision, schedule_status
from app.api.schemas.option_trials import (
    OptionAssessment,
    OptionAssessmentBody,
    OptionAssessmentReport,
    OptionAuditEvent,
    OptionAuditPage,
    OptionCandlePage,
    OptionCatalogue,
    OptionCommandBody,
    OptionCommandReceipt,
    OptionComparisonBody,
    OptionComparisonReport,
    OptionDecision,
    OptionDecisionCursor,
    OptionDecisionPage,
    OptionDraftCreate,
    OptionDraftReceipt,
    OptionFeedStatus,
    OptionFillRecord,
    OptionFinancialReport,
    OptionLedgerRecord,
    OptionMeasurement,
    OptionMeasurementReport,
    OptionOpenMargin,
    OptionPeriodReport,
    OptionPositionRecord,
    OptionPreflightBody,
    OptionPreflightResult,
    OptionPreparationPage,
    OptionPreparationSummary,
    OptionSettlementRecord,
    OptionSetupPage,
    OptionStatusPanel,
    OptionTrialDetail,
    OptionTrialPage,
    OptionVersionCreate,
    OptionVersionView,
)
from app.application.live.commands import create_once
from app.application.live.option_assessment import AssessmentAccount, assess_accounts
from app.application.live.option_comparison import ComparisonAccount, compare_accounts
from app.application.live.option_creation import (
    create_expanded_draft,
    create_parameter_version,
    exact_version,
)
from app.application.live.option_daily_export import MAX_ROWS, write_daily_audit
from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint
from app.application.live.option_period_reporting import (
    Grouping,
    activity_period,
    expiry_period,
    period_bounds,
)
from app.application.live.option_reporting import ReportTotals
from app.db.models.algorithms import AlgorithmVersion
from app.db.models.live import (
    LiveDecision,
    LiveInputEvent,
    LivePolicy,
    LiveRuntimeControl,
    LiveTrialCommand,
    LiveTrialEvent,
    LiveTrialSession,
)
from app.db.models.option_market import OptionMarketPreparation
from app.db.models.option_strategy import OptionStrategyInstance
from app.db.repositories.live import CommandConflictError, accept_command
from app.db.repositories.option_strategy import restore_option_strategy
from app.domain.live.algorithm import State
from app.domain.live.errors import LiveDomainError
from app.domain.live.option_operator import FlattenCommand
from app.domain.live.option_strategy import (
    OptionCheckpoint,
    OptionIndex,
    OptionModel,
    StrategyBinding,
)
from app.domain.live.policies import PolicyKind
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.option_admission import bound_draft
from app.infrastructure.live.option_audit_store import daily_rows
from app.infrastructure.live.option_candles import read_candles
from app.infrastructure.live.option_diagnostics import read_measurement
from app.infrastructure.live.option_execution_store import OptionExecutionStore
from app.infrastructure.live.option_operator_store import (
    REQUEST,
    RESULT,
    pending_flatten,
    queue_paper_flatten,
)
from app.infrastructure.live.option_preparation_store import preparation_summary
from app.infrastructure.live.option_report_store import read_open_margin, read_report

router = APIRouter(
    prefix="/option-trials",
    tags=["expanded-paper-trials"],
    responses={
        401: {"description": "A valid local session is required"},
        404: {"description": "Owned expanded trial or command was not found"},
        409: {"description": "Saved state, revision, idempotency or feature gate conflict"},
    },
)
Db = Annotated[Session, Depends(get_db_session)]
Limit = Annotated[int, Query(ge=1, le=200)]
Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200, pattern=r"\S")]


def principal(request: Request, *, mutate: bool = False) -> str:
    owner = getattr(request.state, "principal", None)
    if not owner:
        raise HTTPException(401, "A valid local session is required")
    if mutate and not request.app.state.settings.live_trials_enabled:
        raise HTTPException(409, "Live trials are disabled")
    return str(owner)


def read_snapshot(session: Session) -> None:
    session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))


def owned_trial(
    session: Session, trial_id: UUID, owner: str, *, lock: bool = False
) -> tuple[LiveTrialSession, OptionStrategyInstance]:
    statement = (
        select(LiveTrialSession, OptionStrategyInstance)
        .join(OptionStrategyInstance, OptionStrategyInstance.session_id == LiveTrialSession.id)
        .where(
            LiveTrialSession.id == trial_id,
            OptionStrategyInstance.owner == owner,
            LiveTrialSession.definition["algorithm"]["owner"].astext == owner,
        )
    )
    if lock:
        statement = statement.with_for_update(of=LiveTrialSession)
    row = session.execute(statement).one_or_none()
    if row is None:
        raise HTTPException(404, "Expanded paper trial was not found")
    return row[0], row[1]


@router.get("", response_model=OptionTrialPage)
def trials(
    request: Request,
    session: Db,
    *,
    model: OptionModel | None = None,
    index: OptionIndex | None = None,
    shadow: bool | None = None,
    expiry: date | None = None,
    after_id: UUID | None = None,
    limit: Limit = 50,
) -> OptionTrialPage:
    owner = principal(request)
    read_snapshot(session)
    statement = (
        select(LiveTrialSession, OptionStrategyInstance)
        .join(OptionStrategyInstance, OptionStrategyInstance.session_id == LiveTrialSession.id)
        .where(
            OptionStrategyInstance.owner == owner,
            LiveTrialSession.definition["algorithm"]["owner"].astext == owner,
        )
    )
    for column, value in (
        (OptionStrategyInstance.model, model),
        (OptionStrategyInstance.index_name, index),
        (OptionStrategyInstance.shadow, shadow),
        (OptionStrategyInstance.expiry, expiry),
    ):
        if value is not None:
            statement = statement.where(column == value)
    if after_id is not None:
        statement = statement.where(LiveTrialSession.id > after_id)
    rows = session.execute(statement.order_by(LiveTrialSession.id).limit(limit + 1)).all()
    try:
        items = [
            trial_summary(trial, restore_option_strategy(trial, instance)[0])
            for trial, instance in rows[:limit]
        ]
    except (LiveDomainError, ValueError) as exc:
        raise HTTPException(409, "Saved expanded state failed validation") from exc
    return OptionTrialPage(
        items=items, next_after_id=items[-1].trial_id if len(rows) > limit else None
    )


@router.get("/setups", response_model=OptionSetupPage)
def setups(request: Request, *, index: OptionIndex | None = None) -> OptionSetupPage:
    principal(request)
    return OptionSetupPage(
        items=[
            row
            for scope in ([index] if index else list(OptionIndex))
            for row in setup_catalogue(scope)
        ]
    )


@router.get("/catalogue", response_model=OptionCatalogue)
def reason_catalogue(request: Request) -> OptionCatalogue:
    principal(request)
    return catalogue()


@router.post("/preflight", response_model=OptionPreflightResult)
def preflight(body: OptionPreflightBody, request: Request, session: Db) -> OptionPreflightResult:
    owner = principal(request)
    read_snapshot(session)
    preparation = session.get(OptionMarketPreparation, body.preparation_id)
    if preparation is None or preparation.owner != owner:
        raise HTTPException(404, "Owned option preparation was not found")
    now = session.scalar(select(func.clock_timestamp()))
    assert now is not None
    control = session.get(LiveRuntimeControl, "primary")
    lease_valid = bool(
        control
        and control.owner_uuid
        and control.status == "OWNED"
        and control.lease_expires_at
        and control.lease_expires_at > now
    )
    try:
        return inspect_preflight(
            session,
            owner,
            body,
            preparation,
            now=now,
            enabled=request.app.state.settings.live_trials_enabled,
            lease_valid=lease_valid,
        )
    except (ValueError, KeyError, TypeError, LiveDomainError) as exc:
        raise HTTPException(409, "Saved option preparation failed validation") from exc


@router.get("/preparations", response_model=OptionPreparationPage)
def preparations(
    request: Request, session: Db, *, day: date | None = None
) -> OptionPreparationPage:
    owner = principal(request)
    read_snapshot(session)
    now = session.scalar(select(func.clock_timestamp()))
    assert now is not None
    requested_day = day if day is not None else now.astimezone(EXCHANGE_ZONE).date()
    items = []
    try:
        for index in OptionIndex:
            row = session.scalar(
                select(OptionMarketPreparation)
                .where(
                    OptionMarketPreparation.owner == owner,
                    OptionMarketPreparation.index_name == index,
                    OptionMarketPreparation.session_date == requested_day,
                    OptionMarketPreparation.prepared_at <= now,
                )
                .order_by(OptionMarketPreparation.prepared_at.desc(), OptionMarketPreparation.id)
                .limit(1)
            )
            if row is not None:
                items.append(preparation_summary(row))
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(409, "Saved option preparation failed validation") from exc
    return OptionPreparationPage(
        as_of=now,
        day=requested_day,
        items=[OptionPreparationSummary.model_validate(row) for row in items],
    )


@router.post("/versions", response_model=OptionVersionView, status_code=201)
def create_version(
    body: OptionVersionCreate, request: Request, session: Db, key: Key
) -> OptionVersionView:
    owner = principal(request, mutate=True)
    try:
        result = create_once(
            session,
            principal=owner,
            scope="expanded-version-v1",
            key=key,
            request=body.model_dump(mode="json"),
            create=lambda: create_parameter_version(
                session, owner=owner, name=body.name, parameters=body.parameters
            ),
        )
        response = OptionVersionView.model_validate(result)
        session.commit()
        return response
    except (CommandConflictError, LiveDomainError, ValueError, IntegrityError) as exc:
        session.rollback()
        raise HTTPException(
            409, "Expanded version conflicts with its code, scope or retry key"
        ) from exc


@router.get("/versions/{version_id}", response_model=OptionVersionView)
def get_version(version_id: UUID, request: Request, session: Db) -> OptionVersionView:
    owner = principal(request)
    read_snapshot(session)
    version = session.get(AlgorithmVersion, version_id)
    if version is None or version.creator_context.get("owner") != owner:
        raise HTTPException(404, "Owned expanded version was not found")
    try:
        parameters, _ = exact_version(version, owner)
    except (ValueError, LiveDomainError) as exc:
        raise HTTPException(
            409, "Expanded version does not match the current code identity"
        ) from exc
    return OptionVersionView(
        id=version.id,
        version_number=version.version_number,
        name=version.name,
        parameters=parameters,
        code_version=version.code_version,
        identity=version.creator_context,
    )


@router.post("", response_model=OptionDraftReceipt, status_code=201)
def create_draft(
    body: OptionDraftCreate, request: Request, session: Db, key: Key
) -> OptionDraftReceipt:
    owner = principal(request, mutate=True)

    def persist() -> dict[str, Any]:
        version = session.get(AlgorithmVersion, body.algorithm_version_id)
        preparation = session.get(OptionMarketPreparation, body.preparation_id)
        if (
            version is None
            or version.creator_context.get("owner") != owner
            or preparation is None
            or preparation.owner != owner
        ):
            raise HTTPException(404, "Owned expanded version or preparation was not found")
        ids = {
            PolicyKind.FEATURE: body.feature_policy_id,
            PolicyKind.CALENDAR: body.calendar_policy_id,
            PolicyKind.INSTRUMENT_MANIFEST: body.instrument_manifest_id,
            PolicyKind.PAPER: body.paper_policy_id,
        }
        policies = {}
        for kind, identity in ids.items():
            policy = session.get(LivePolicy, identity)
            if policy is None:
                raise ValueError("Expanded policy is missing")
            policies[kind] = policy
        now = session.scalar(select(func.clock_timestamp()))
        assert now is not None
        return create_expanded_draft(
            session,
            owner=owner,
            version=version,
            preparation=preparation,
            expiry=body.expiry,
            policies=policies,
            capital=body.starting_capital,
            now=now,
        )

    try:
        result = create_once(
            session,
            principal=owner,
            scope="expanded-draft-v1",
            key=key,
            request=body.model_dump(mode="json"),
            create=persist,
        )
        response = OptionDraftReceipt.model_validate(result)
        session.commit()
        return response
    except (CommandConflictError, LiveDomainError, ValueError, KeyError, IntegrityError) as exc:
        session.rollback()
        raise HTTPException(
            409, "Expanded draft conflicts with its versions, policies, scope or retry key"
        ) from exc


def detail_context(
    session: Session, trial: LiveTrialSession, instance: OptionStrategyInstance
) -> tuple[StrategyBinding, OptionCheckpoint, OptionExecutionCheckpoint | None, OptionTrialDetail]:
    binding, checkpoint = restore_option_strategy(trial, instance)
    execution = (
        OptionExecutionStore(session, trial, binding, checkpoint).state
        if trial.definition["algorithm"].get("option_execution")
        else None
    )
    queued = pending_flatten(session, trial.id)
    latest = session.scalar(
        select(LiveTrialEvent)
        .where(LiveTrialEvent.session_id == trial.id, LiveTrialEvent.event_type == RESULT)
        .order_by(LiveTrialEvent.sequence.desc())
        .limit(1)
    )
    view = trial_detail(
        trial,
        binding,
        checkpoint,
        execution,
        pending_id=UUID(queued.payload["command_id"]) if queued else None,
        latest_result=latest.payload if latest else None,
    )
    return binding, checkpoint, execution, view


@router.get("/{trial_id}", response_model=OptionTrialDetail)
def detail(trial_id: UUID, request: Request, session: Db) -> OptionTrialDetail:
    owner = principal(request)
    read_snapshot(session)
    trial, instance = owned_trial(session, trial_id, owner)
    try:
        return detail_context(session, trial, instance)[3]
    except (LiveDomainError, ValueError, KeyError) as exc:
        raise HTTPException(409, "Saved expanded state failed validation") from exc


@router.get("/{trial_id}/status", response_model=OptionStatusPanel)
def status_panel(trial_id: UUID, request: Request, session: Db) -> OptionStatusPanel:
    owner = principal(request)
    read_snapshot(session)
    trial, instance = owned_trial(session, trial_id, owner)
    try:
        binding, checkpoint, execution, view = detail_context(session, trial, instance)
        now = session.scalar(select(func.clock_timestamp()))
        if now is None:
            raise ValueError("Database clock unavailable")
        return OptionStatusPanel(
            as_of=now,
            detail=view,
            feed=read_feed(
                session,
                trial,
                binding,
                checkpoint,
                recovering=execution.recovery.blocked if execution else False,
            ),
            latest_decision=latest_decision(session, trial),
            schedule=schedule_status(trial, binding, checkpoint, execution, now=now),
        )
    except (LiveDomainError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(409, "Saved expanded status failed validation") from exc


@router.get("/{trial_id}/events", response_model=OptionAuditPage)
def events(
    trial_id: UUID,
    request: Request,
    session: Db,
    *,
    after_sequence: Annotated[int, Query(ge=0)] = 0,
    limit: Limit = 50,
) -> OptionAuditPage:
    owner = principal(request)
    read_snapshot(session)
    owned_trial(session, trial_id, owner)
    rows = session.scalars(
        select(LiveTrialEvent)
        .where(
            LiveTrialEvent.session_id == trial_id,
            LiveTrialEvent.sequence > after_sequence,
        )
        .order_by(LiveTrialEvent.sequence)
        .limit(limit + 1)
    ).all()
    return OptionAuditPage(
        items=[
            OptionAuditEvent(
                sequence=row.sequence,
                type=row.event_type,
                version=row.version,
                payload=row.payload,
                created_at=row.created_at,
            )
            for row in rows[:limit]
        ],
        next_after_sequence=rows[limit - 1].sequence if len(rows) > limit else None,
    )


def report_context(
    session: Session, trial: LiveTrialSession, instance: OptionStrategyInstance
) -> tuple[
    StrategyBinding,
    OptionCheckpoint,
    OptionExecutionStore,
    ReportTotals,
    dict[str, list[dict[str, Any]]],
]:
    binding, checkpoint = restore_option_strategy(trial, instance)
    if not trial.definition["algorithm"].get("option_execution"):
        raise LiveDomainError("Expanded session has no execution account")
    execution = OptionExecutionStore(session, trial, binding, checkpoint)
    totals, records = read_report(session, trial.id, checkpoint, execution)
    return binding, checkpoint, execution, totals, records


@router.get("/{trial_id}/report", response_model=OptionFinancialReport)
def financial_report(trial_id: UUID, request: Request, session: Db) -> OptionFinancialReport:
    owner = principal(request)
    read_snapshot(session)
    trial, instance = owned_trial(session, trial_id, owner)
    try:
        binding, checkpoint, execution, totals, records = report_context(session, trial, instance)
        return OptionFinancialReport(
            trial=trial_summary(trial, binding),
            checkpoint_at=checkpoint.available_at,
            account_initialized=totals.initialized,
            reconciliation="MATCHED" if totals.initialized else "NOT_STARTED",
            starting_capital=execution.settings.capital,
            cash=totals.cash,
            realized_gross=totals.realized_gross,
            realized_fees=totals.realized_fees,
            realized_net=totals.realized_net,
            held_entry_cash=totals.held_entry_cash,
            quote_closed_count=len(execution.state.account.trades),
            official_settlement_count=len(execution.state.account.settlements),
            fills=[OptionFillRecord.model_validate(row) for row in records["fills"]],
            positions=[OptionPositionRecord.model_validate(row) for row in records["positions"]],
            settlements=[
                OptionSettlementRecord.model_validate(row) for row in records["settlements"]
            ],
            ledger=[OptionLedgerRecord.model_validate(row) for row in records["ledger"]],
            # D06: owner-wide margin of open simulated positions at the checkpoint's day.
            open_margin=OptionOpenMargin.model_validate(
                read_open_margin(
                    session, owner, checkpoint.available_at.astimezone(EXCHANGE_ZONE).date()
                )
            )
            if checkpoint.available_at is not None
            else None,
        )
    except (LiveDomainError, ValueError, KeyError) as exc:
        raise HTTPException(409, "Expanded report evidence failed reconciliation") from exc


@router.post("/reports/assessment", response_model=OptionAssessmentReport)
def assessment_report(
    body: OptionAssessmentBody, request: Request, session: Db
) -> OptionAssessmentReport:
    owner = principal(request)
    read_snapshot(session)
    selected = [owned_trial(session, identity, owner) for identity in body.trial_ids]
    try:
        members, trials = [], []
        for trial, instance in selected:
            binding, checkpoint, execution, _, _ = report_context(session, trial, instance)
            saved = State(checkpoint.state_schema, checkpoint.state_json).read()
            signal = (
                UUID(saved["signal_id"])
                if saved.get("signal_id") and saved.get("phase") != "WAITING"
                else None
            )
            members.append(
                AssessmentAccount(
                    trial.id,
                    binding,
                    execution.state,
                    signal,
                    saved.get("reason") if saved.get("phase") == "SKIPPED" else None,
                )
            )
            trials.append(trial_summary(trial, binding))
        return OptionAssessmentReport(
            trials=trials,
            assessment=OptionAssessment.model_validate(assess_accounts(members, body.baselines)),
        )
    except (LiveDomainError, ValueError, KeyError) as exc:
        raise HTTPException(409, "Assessment scope or reconciled evidence is inconsistent") from exc


@router.get("/{trial_id}/report/measurement", response_model=OptionMeasurementReport)
def measurement_report(
    trial_id: UUID, request: Request, session: Db, *, from_day: date, to_day: date
) -> OptionMeasurementReport:
    owner = principal(request)
    read_snapshot(session)
    trial, instance = owned_trial(session, trial_id, owner)
    try:
        period_bounds(from_day, to_day)
    except ValueError as exc:
        raise HTTPException(422, "Select an ordered period of at most 366 days") from exc
    try:
        binding, checkpoint, execution, _, _ = report_context(session, trial, instance)
        return OptionMeasurementReport(
            trial=trial_summary(trial, binding),
            checkpoint_at=checkpoint.available_at,
            from_day=from_day,
            to_day=to_day,
            measurement=OptionMeasurement.model_validate(
                read_measurement(
                    session, trial, binding, checkpoint, execution.state, from_day, to_day
                )
            ),
        )
    except (LiveDomainError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(409, "Measurement scope or bounded evidence is inconsistent") from exc


@router.post("/reports/compare", response_model=OptionComparisonReport)
def comparison_report(
    body: OptionComparisonBody, request: Request, session: Db
) -> OptionComparisonReport:
    owner = principal(request)
    read_snapshot(session)
    # Resolve every owner boundary before touching any selected financial evidence.
    selected = [owned_trial(session, identity, owner) for identity in body.trial_ids]
    try:
        period_bounds(body.from_day, body.to_day)
    except ValueError as exc:
        raise HTTPException(422, "Select an ordered period of at most 366 days") from exc
    try:
        members, items, fixtures = [], [], set()
        for trial, instance in selected:
            binding, checkpoint, execution, totals, _ = report_context(session, trial, instance)
            fixtures.add(binding.fixture_only)
            members.append(ComparisonAccount(trial.id, binding.scope, execution.state.account))
            items.append(
                {
                    "trial": trial_summary(trial, binding),
                    "checkpoint_at": checkpoint.available_at,
                    "account_initialized": totals.initialized,
                    "current_position_status": checkpoint.position.status.value
                    if checkpoint.position
                    else None,
                }
            )
        if len(fixtures) != 1:
            raise ValueError("Mixed controlled and normal captures")
        combined = compare_accounts(members, body.from_day, body.to_day, grouping=body.group_by)
        reports = combined.pop("reports")
        for item, member in zip(items, members, strict=True):
            item.update(
                totals=reports[member.trial_id]["totals"],
                buckets=reports[member.trial_id]["buckets"],
            )
        now = session.scalar(select(func.clock_timestamp()))
        if now is None:
            raise ValueError("Database clock unavailable")
        return OptionComparisonReport.model_validate(
            {
                "as_of": now,
                "from_day": body.from_day,
                "to_day": body.to_day,
                "group_by": body.group_by,
                "fixture_only": fixtures.pop(),
                "items": items,
                **combined,
            }
        )
    except (LiveDomainError, ValueError, KeyError) as exc:
        raise HTTPException(
            409, "Selected reports differ in index/provenance or failed reconciliation"
        ) from exc


def period_response(
    trial: LiveTrialSession,
    binding: StrategyBinding,
    checkpoint: OptionCheckpoint,
    execution: OptionExecutionStore,
    totals: ReportTotals,
    first: date,
    last: date,
    grouping: Grouping,
    *,
    expiry: bool,
) -> OptionPeriodReport:
    return OptionPeriodReport.model_validate(
        {
            "trial": trial_summary(trial, binding),
            "checkpoint_at": checkpoint.available_at,
            "report_kind": "EXPIRY_CYCLE" if expiry else "DATE_RANGE",
            "account_initialized": totals.initialized,
            "reconciliation": "MATCHED" if totals.initialized else "NOT_STARTED",
            "current_position_status": checkpoint.position.status.value
            if checkpoint.position
            else None,
            **activity_period(execution.state.account, first, last, grouping=grouping),
        }
    )


@router.get("/{trial_id}/report/period", response_model=OptionPeriodReport)
def period_report(
    trial_id: UUID,
    request: Request,
    session: Db,
    *,
    from_day: date,
    to_day: date,
    group_by: Grouping = "DAY",
) -> OptionPeriodReport:
    owner = principal(request)
    read_snapshot(session)
    trial, instance = owned_trial(session, trial_id, owner)
    try:
        period_bounds(from_day, to_day)
    except ValueError as exc:
        raise HTTPException(422, "Select an ordered period of at most 366 days") from exc
    try:
        binding, checkpoint, execution, totals, _ = report_context(session, trial, instance)
        return period_response(
            trial, binding, checkpoint, execution, totals, from_day, to_day, group_by, expiry=False
        )
    except (ValueError, KeyError, LiveDomainError) as exc:
        raise HTTPException(409, "Period report failed evidence reconciliation") from exc


@router.get("/{trial_id}/report/expiry", response_model=OptionPeriodReport)
def expiry_report(
    trial_id: UUID, request: Request, session: Db, *, group_by: Grouping = "DAY"
) -> OptionPeriodReport:
    owner = principal(request)
    read_snapshot(session)
    trial, instance = owned_trial(session, trial_id, owner)
    try:
        binding, checkpoint, execution, totals, _ = report_context(session, trial, instance)
        first, last = expiry_period(execution.state.account, binding.scope.expiry)
        return period_response(
            trial, binding, checkpoint, execution, totals, first, last, group_by, expiry=True
        )
    except (ValueError, KeyError, LiveDomainError) as exc:
        raise HTTPException(
            409, "Expiry report exceeds bounds or failed evidence reconciliation"
        ) from exc


@router.get(
    "/{trial_id}/audit.csv",
    response_class=Response,
    responses={200: {"content": {"text/csv": {"schema": {"type": "string", "format": "binary"}}}}},
)
def daily_csv(
    trial_id: UUID,
    request: Request,
    session: Db,
    *,
    day: date,
    max_rows: Annotated[int, Query(ge=1, le=MAX_ROWS)] = MAX_ROWS,
) -> Response:
    owner = principal(request)
    read_snapshot(session)
    trial, instance = owned_trial(session, trial_id, owner)
    try:
        binding, _ = restore_option_strategy(trial, instance)
        with SpooledTemporaryFile(
            mode="w+", encoding="utf-8", newline="", max_size=128 * 1024
        ) as buffer:
            rows = daily_rows(session, trial_id, day, max_rows=max_rows)
            try:
                count = write_daily_audit(
                    buffer,
                    rows,
                    scope={
                        "trial_id": str(trial_id),
                        "fixture_only": binding.fixture_only,
                        **binding.scope.model_dump(mode="json"),
                    },
                    max_rows=max_rows,
                    open_margin=read_open_margin(session, owner, day),
                )
            finally:
                rows.close()
            buffer.seek(0)
            content = buffer.read().encode("utf-8")
        return Response(
            content,
            media_type="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="option-paper-{trial_id}-{day.isoformat()}.csv"',
                "Cache-Control": "no-store",
                "X-Export-Rows": str(count),
                "X-Content-SHA256": sha256(content).hexdigest(),
                "Access-Control-Expose-Headers": "Content-Disposition, X-Export-Rows, X-Content-SHA256",
            },
        )
    except (ValueError, KeyError, LiveDomainError) as exc:
        raise HTTPException(409, "Unable to produce a complete bounded daily audit") from exc


@router.get("/{trial_id}/feed", response_model=OptionFeedStatus)
def feed_status(trial_id: UUID, request: Request, session: Db) -> OptionFeedStatus:
    owner = principal(request)
    read_snapshot(session)
    trial, instance = owned_trial(session, trial_id, owner)
    try:
        binding, checkpoint = restore_option_strategy(trial, instance)
        execution = (
            OptionExecutionStore(session, trial, binding, checkpoint).state
            if trial.definition["algorithm"].get("option_execution")
            else None
        )
        return read_feed(
            session,
            trial,
            binding,
            checkpoint,
            recovering=execution.recovery.blocked if execution else False,
        )
    except (LiveDomainError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(409, "Expanded feed scope failed validation") from exc


@router.get("/{trial_id}/candles", response_model=OptionCandlePage)
def candles(
    trial_id: UUID,
    request: Request,
    session: Db,
    *,
    from_day: date,
    to_day: date,
    series: Literal["SPOT", "VIX"] = "SPOT",
) -> OptionCandlePage:
    owner = principal(request)
    read_snapshot(session)
    trial, instance = owned_trial(session, trial_id, owner)
    if to_day < from_day or (to_day - from_day).days >= 31:
        raise HTTPException(422, "Select an ordered period of at most 31 days")
    try:
        binding, _ = restore_option_strategy(trial, instance)
        key, items, truncated, incomplete = read_candles(
            session, trial, binding, series, from_day, to_day
        )
        return OptionCandlePage(
            trial_id=trial.id,
            series=series,
            instrument_key=key,
            from_day=from_day,
            to_day=to_day,
            provenance="SYNTHETIC" if binding.fixture_only else "REAL_FEED",
            items=items,  # type: ignore[arg-type]
            truncated=truncated,
            incomplete_bars_skipped=incomplete,
        )
    except (LiveDomainError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(409, "Expanded candle scope failed validation") from exc


@router.get("/{trial_id}/decisions", response_model=OptionDecisionPage)
def decisions(
    trial_id: UUID,
    request: Request,
    session: Db,
    *,
    after_sequence: Annotated[int, Query(ge=0)] = 0,
    after_ordinal: Annotated[int, Query(ge=-1)] = -1,
    limit: Limit = 50,
) -> OptionDecisionPage:
    owner = principal(request)
    read_snapshot(session)
    owned_trial(session, trial_id, owner)
    rows = session.execute(
        select(LiveDecision, LiveInputEvent.available_at)
        .join(
            LiveInputEvent,
            (LiveInputEvent.stream_id == LiveDecision.stream_id)
            & (LiveInputEvent.sequence == LiveDecision.source_sequence),
        )
        .where(
            LiveDecision.session_id == trial_id,
            or_(
                LiveDecision.source_sequence > after_sequence,
                (LiveDecision.source_sequence == after_sequence)
                & (LiveDecision.ordinal > after_ordinal),
            ),
        )
        .order_by(LiveDecision.source_sequence, LiveDecision.ordinal)
        .limit(limit + 1)
    ).all()
    return OptionDecisionPage(
        items=[
            OptionDecision(
                id=row.id,
                source_sequence=row.source_sequence,
                ordinal=row.ordinal,
                available_at=available_at,
                type=row.decision_type,
                reasons=row.reason_codes,
                outputs=row.outputs,
                input_references=row.input_references,
                feature_references=row.feature_references,
                code_digest=row.code_digest,
                policy_digest=row.policy_digest,
            )
            for row, available_at in rows[:limit]
        ],
        next_cursor=OptionDecisionCursor(
            after_sequence=rows[limit - 1][0].source_sequence,
            after_ordinal=rows[limit - 1][0].ordinal,
        )
        if len(rows) > limit
        else None,
    )


@router.get("/{trial_id}/commands/{command_id}", response_model=OptionCommandReceipt)
def command_status(
    trial_id: UUID, command_id: UUID, request: Request, session: Db
) -> OptionCommandReceipt:
    owner = principal(request)
    read_snapshot(session)
    owned_trial(session, trial_id, owner)
    row = session.scalar(
        select(LiveTrialCommand).where(
            LiveTrialCommand.id == command_id,
            LiveTrialCommand.session_id == trial_id,
            LiveTrialCommand.principal == owner,
        )
    )
    if row is not None:
        return OptionCommandReceipt(
            trial_id=trial_id,
            command_id=row.id,
            action=row.command,
            status=row.status,
            result=row.result,
        )
    event = session.scalar(
        select(LiveTrialEvent)
        .where(
            LiveTrialEvent.session_id == trial_id,
            LiveTrialEvent.event_type.in_(("OPTION_FLATTEN_REQUESTED", RESULT)),
            LiveTrialEvent.payload["command_id"].astext == str(command_id),
        )
        .order_by(LiveTrialEvent.sequence.desc())
        .limit(1)
    )
    if event is None:
        raise HTTPException(404, "Paper command was not found")
    return OptionCommandReceipt(
        trial_id=trial_id,
        command_id=command_id,
        action="FLATTEN",
        status=event.payload.get("status", "ACCEPTED"),
        result=event.payload if event.event_type == RESULT else None,
    )


@router.post("/{trial_id}/commands", response_model=OptionCommandReceipt, status_code=202)
def command(
    trial_id: UUID, body: OptionCommandBody, request: Request, session: Db, key: Key
) -> OptionCommandReceipt:
    owner = principal(request, mutate=True)
    trial, instance = owned_trial(session, trial_id, owner, lock=True)
    try:
        restored = restore_option_strategy(trial, instance)
        if body.action == "FLATTEN":
            previous = session.scalar(
                select(LiveTrialCommand.id)
                .where(
                    LiveTrialCommand.principal == owner,
                    LiveTrialCommand.idempotency_key == key,
                )
                .limit(1)
            )
            if previous is not None:
                raise CommandConflictError("Key already identifies a lifecycle command")
            row = queue_paper_flatten(
                session,
                trial_id,
                FlattenCommand(
                    principal=owner,
                    expected_revision=body.expected_revision,
                    idempotency_key=key,
                    reason=body.reason,
                ),
            )
            result = OptionCommandReceipt(
                trial_id=trial_id,
                command_id=UUID(row.payload["command_id"]),
                action=body.action,
                status="ACCEPTED",
            )
        else:
            previous_flatten = session.scalar(
                select(LiveTrialEvent.sequence)
                .where(
                    LiveTrialEvent.session_id == trial_id,
                    LiveTrialEvent.event_type == REQUEST,
                    LiveTrialEvent.payload["command"]["idempotency_key"].astext == key,
                )
                .limit(1)
            )
            if previous_flatten is not None:
                raise CommandConflictError("Key already identifies a flatten command")
            if body.action == "START":
                known = session.scalar(
                    select(LiveTrialCommand.id)
                    .where(
                        LiveTrialCommand.principal == owner,
                        LiveTrialCommand.idempotency_key == key,
                    )
                    .limit(1)
                )
                if known is None:
                    binding, checkpoint = restored
                    if (
                        trial.state != "CREATED"
                        or checkpoint.sequence != 0
                        or checkpoint.position is not None
                        or checkpoint.pending_request is not None
                        or checkpoint.execution is not None
                    ):
                        raise ValueError("START requires a fresh expanded draft")
                    now = session.scalar(select(func.clock_timestamp()))
                    assert now is not None
                    bound_draft(session, trial, binding, at=now)
            control = accept_command(
                session,
                session_id=trial_id,
                principal=owner,
                idempotency_key=key,
                command=body.action,
                expected_revision=body.expected_revision,
                request_body={"reason": body.reason},
            )
            result = OptionCommandReceipt(
                trial_id=trial_id,
                command_id=control.id,
                action=body.action,
                status=control.status,
                result=control.result,
            )
        session.commit()
        return result
    except (CommandConflictError, LiveDomainError, ValueError) as exc:
        session.rollback()
        raise HTTPException(
            409, "Paper command conflicts with saved state or idempotency key"
        ) from exc
