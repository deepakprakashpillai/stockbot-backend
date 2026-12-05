"""Current code catalogue and read-only preflight, never a start authorization."""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.schemas.option_trials import (
    OptionPolicyCandidate,
    OptionPolicyCandidates,
    OptionPreflightBody,
    OptionPreflightReadiness,
    OptionPreflightResult,
    OptionScheduledAction,
    OptionSetup,
    OptionSetupConfiguration,
)
from app.application.live.option_creation import approved_policy_candidates
from app.db.models.live import LivePolicy
from app.db.models.option_market import OptionMarketPreparation
from app.db.models.option_strategy import OptionStrategyInstance
from app.db.repositories.option_strategy import unresolved_option_scope_blocker
from app.domain.live.option_calendar import ScheduledKind
from app.domain.live.option_strategy import OptionIndex, OptionModel, StrategyScope
from app.domain.live.policies import PolicyKind
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.option_preparation import restore_calendar
from app.infrastructure.live.option_preparation_store import preparation_summary
from app.infrastructure.live.option_runtime import EXPANDED_ADAPTERS

# Always present: preflight is read-only and these checks run only at draft/start admission.
DEFERRED_TO_START = (
    "DRAFT_VERSION_AND_APPROVED_POLICIES_REQUIRED",
    "CAPTURE_TIME_ADMISSION_REQUIRED",
    "OPTION_BOOKS_NOT_EVALUATED",
)
SELECTION_FIELDS = {
    PolicyKind.FEATURE: "feature_policy_id",
    PolicyKind.CALENDAR: "calendar_policy_id",
    PolicyKind.INSTRUMENT_MANIFEST: "instrument_manifest_id",
    PolicyKind.PAPER: "paper_policy_id",
}


def policy_candidates(
    session: Session,
    setup: OptionSetup,
    preparation: OptionMarketPreparation,
    *,
    now: datetime,
) -> tuple[OptionPolicyCandidates, list[str]]:
    found = approved_policy_candidates(
        session, strategy_policy_hash=setup.policy_hash, preparation=preparation, now=now
    )

    def view(policy: LivePolicy) -> OptionPolicyCandidate:
        assert policy.approval_identity is not None and policy.approval_at is not None
        return OptionPolicyCandidate(
            id=policy.id,
            version=policy.version,
            body_hash=policy.body_hash,
            approval_identity=policy.approval_identity,
            approval_at=policy.approval_at,
        )

    missing = [f"NO_APPROVED_{kind.value}_POLICY" for kind in PolicyKind if not found[kind]]
    selection = (
        {SELECTION_FIELDS[kind]: found[kind][0].id for kind in PolicyKind}
        if all(len(found[kind]) == 1 for kind in PolicyKind)
        else None
    )
    views = {kind: [view(row) for row in found[kind]] for kind in PolicyKind}
    return (
        OptionPolicyCandidates(
            feature=views[PolicyKind.FEATURE],
            calendar=views[PolicyKind.CALENDAR],
            instrument_manifest=views[PolicyKind.INSTRUMENT_MANIFEST],
            paper=views[PolicyKind.PAPER],
            selection=selection,
        ),
        missing,
    )


def setup_catalogue(index: OptionIndex) -> list[OptionSetup]:
    result = []
    for model in OptionModel:
        matches = [
            adapter
            for identity, adapter in EXPANDED_ADAPTERS.items()
            if identity[0] == model and index in getattr(adapter, "indices", ())
        ]
        # Older versions stay registered so saved sessions replay; new sessions use the
        # partner-approved (2026-12-05) version. Never silently pick among several.
        current = [adapter for adapter in matches if getattr(adapter, "current_policy", False)]
        chosen = current or matches
        adapter: Any = chosen[0] if len(chosen) == 1 else None
        # D01–D06 were answered on 2026-12-05 (docs/partner-review); none remain open.
        decisions: list[str] = []
        result.append(
            OptionSetup(
                model=model,
                index=index,
                adapter_registered=adapter is not None,
                code_version=adapter.adapter_identity[1] if adapter else None,
                adapter_version=adapter.adapter_identity[2] if adapter else None,
                policy_version=adapter.policy_version if adapter else None,
                policy_hash=adapter.policy_hash if adapter else None,
                artifact_hash=adapter.artifact_hash if adapter else None,
                configurations=[
                    OptionSetupConfiguration(
                        configuration=name,
                        shadow_required=name in adapter.shadow_configurations,
                    )
                    for name in adapter.configurations
                ]
                if adapter
                else [],
                pending_decisions=decisions,
                public_start_supported=adapter is not None,
            )
        )
    return result


def inspect_preflight(
    session: Session,
    owner: str,
    body: OptionPreflightBody,
    preparation: OptionMarketPreparation,
    *,
    now: datetime,
    enabled: bool,
    lease_valid: bool,
) -> OptionPreflightResult:
    if preparation.owner != owner:
        raise ValueError("Preparation belongs to another owner")
    summary = preparation_summary(preparation)
    index = OptionIndex(preparation.index_name)
    setup = next(row for row in setup_catalogue(index) if row.model == body.model)
    scope = StrategyScope(
        owner=owner,
        model=body.model,
        index=index,
        configuration=body.configuration,
        expiry=body.expiry,
        shadow=body.shadow,
    )
    blockers = ["DRAFT_VERSION_AND_APPROVED_POLICIES_REQUIRED", "CAPTURE_TIME_ADMISSION_REQUIRED"]
    if not enabled:
        blockers.append("LIVE_TRIALS_DISABLED")
    if not lease_valid:
        blockers.append("RUNTIME_LEASE_UNAVAILABLE")
    if not setup.adapter_registered:
        blockers.append("EXPANDED_ADAPTER_NOT_REGISTERED")
    configuration = next(
        (row for row in setup.configurations if row.configuration == body.configuration), None
    )
    if configuration is None:
        blockers.append("CONFIGURATION_NOT_AVAILABLE")
    elif configuration.shadow_required and not body.shadow:
        blockers.append("CONFIGURATION_REQUIRES_SHADOW")
    blockers.extend(f"{code}_UNRESOLVED" for code in setup.pending_decisions)
    if index != OptionIndex.NIFTY:
        # Not a partner decision: BSE access and scaled-index data checks are outstanding.
        blockers.append("SCALED_REAL_FEED_ADMISSION_PENDING_ACCESS_AND_DATA")
    current = (
        preparation.prepared_at <= now
        and preparation.session_date == now.astimezone(EXCHANGE_ZONE).date()
    )
    if preparation.prepared_at > now:
        blockers.append("PREPARATION_NOT_YET_AVAILABLE")
    if preparation.session_date != now.astimezone(EXCHANGE_ZONE).date():
        blockers.append("PREPARATION_DATE_MISMATCH")
    blockers.extend(summary["blockers"])
    calendar = restore_calendar(preparation.body["calendar"])
    if calendar.index != index:
        raise ValueError("Preparation calendar belongs to another index")
    if body.expiry not in calendar.calendar.weekly_expiries:
        blockers.append("EXPIRY_NOT_LISTED")
    if body.model == OptionModel.MONTHLY_HEDGE and body.expiry not in calendar.monthly_expiries:
        blockers.append("EXPIRY_NOT_MONTHLY")
    actions = [
        row
        for row in calendar.events_on(preparation.session_date)
        if row.model == body.model and row.expiry == body.expiry
    ]
    entries = [row for row in actions if row.kind == ScheduledKind.ENTRY]
    if not entries:
        blockers.append("NO_ENTRY_SCHEDULE_ON_PREPARATION_DAY")
    elif any(row.skip_reason is not None for row in entries):
        blockers.append("SCHEDULE_REQUIRES_SKIP")
    elif all(row.at + timedelta(seconds=60) <= now for row in entries):
        blockers.append("ENTRY_WINDOWS_PASSED")
    # Quote/depth checks require the actual capture and committed basket cuts.
    blockers.append("OPTION_BOOKS_NOT_EVALUATED")
    existing = select(OptionStrategyInstance.session_id).where(
        OptionStrategyInstance.owner == owner,
        OptionStrategyInstance.model == body.model,
        OptionStrategyInstance.index_name == index,
        OptionStrategyInstance.expiry == body.expiry,
        OptionStrategyInstance.shadow == body.shadow,
    )
    if body.shadow:
        existing = existing.where(OptionStrategyInstance.configuration == body.configuration)
    existing_id: UUID | None = session.scalar(existing.limit(1))
    unresolved_id = unresolved_option_scope_blocker(session, scope)
    if existing_id is not None:
        blockers.append("STRATEGY_CYCLE_ALREADY_EXISTS")
    if unresolved_id is not None:
        blockers.append("SKIP_UNRESOLVED")
    blockers = list(dict.fromkeys(blockers))
    candidates, missing_policies = policy_candidates(session, setup, preparation, now=now)
    blocking = [code for code in blockers if code not in DEFERRED_TO_START] + missing_policies
    return OptionPreflightResult(
        as_of=now,
        scope=scope,
        setup=setup,
        preparation_id=preparation.id,
        preparation_hash=preparation.body_hash,
        preparation_day=preparation.session_date,
        preparation_current=current,
        scheduled_actions=[
            OptionScheduledAction(
                kind=row.kind.value, at=row.at, attempt=row.attempt, skip_reason=row.skip_reason
            )
            for row in actions
        ],
        next_entry_at=min(
            (row.at for row in entries if row.at >= now and row.skip_reason is None), default=None
        ),
        existing_cycle_trial_id=existing_id,
        unresolved_trial_id=unresolved_id,
        blockers=blockers,
        readiness=OptionPreflightReadiness(
            eligible=not blocking,
            blocking=blocking,
            deferred_to_start=[code for code in DEFERRED_TO_START if code in blockers],
        ),
        policy_candidates=candidates,
    )
