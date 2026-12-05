"""Capture-time paper admission for exact approved drafts, separate from quote fills."""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.application.live.option_creation import validate_draft_definition
from app.db.models.algorithms import AlgorithmVersion
from app.db.models.live import LivePolicy, LiveStream, LiveTrialSession
from app.db.models.option_market import OptionMarketPreparation
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.option_calendar import OptionCalendar, ScheduledKind
from app.domain.live.option_daily_history import DailyCloseHistory
from app.domain.live.option_strategy import OptionCheckpoint, OptionModel, StrategyBinding
from app.domain.live.policies import PolicyKind
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.model2_runtime import DECODER_DIGEST
from app.infrastructure.live.option_execution_store import OptionExecutionSettings
from app.infrastructure.live.option_preparation import restore_calendar
from app.infrastructure.live.option_preparation_store import preparation_summary

ADMISSION_VERSION = "stockbot.option-capture-admission.v1"
ADMISSION_ARTIFACT_HASH = canonical_hash(
    {
        name: (Path(__file__).resolve().parents[2] / name).read_bytes().hex()
        for name in (
            "infrastructure/live/option_admission.py",
            "application/live/option_creation.py",
            "infrastructure/live/option_preparation.py",
            "infrastructure/live/option_preparation_store.py",
        )
    }
)


class AdmissionBlocked(LiveDomainError):
    """Only fixed public codes are used in durable command results."""


def capture_identity(session: Session, event: InputEnvelope) -> None:
    stream = session.get(LiveStream, event.stream_id)
    now = session.scalar(select(func.clock_timestamp()))
    if (
        stream is None
        or stream.runtime_epoch != event.runtime_epoch
        or stream.ended_at is not None
        or stream.provider != "upstox"
        or stream.decoder_digest != DECODER_DIGEST
        or stream.config_hash != canonical_hash({"fixture_only": False})
        or stream.metadata_hash
        != canonical_hash({"fixture_only": False, "per_trial_manifest": True})
        or "FIXTURE_ONLY" in event.quality
        or event.available_at < stream.started_at
        or now is None
        or event.available_at > now
    ):
        raise AdmissionBlocked("EXPANDED_CAPTURE_IDENTITY_INVALID")


def bound_draft(
    session: Session,
    trial: LiveTrialSession,
    binding: StrategyBinding,
    *,
    at: datetime,
    allow_expired: bool = False,
) -> OptionMarketPreparation:
    if binding.fixture_only:
        raise AdmissionBlocked("EXPANDED_PUBLIC_FIXTURE_START_FORBIDDEN")
    try:
        version = session.get(AlgorithmVersion, binding.parameter_version_id, with_for_update=True)
        preparation = session.get(
            OptionMarketPreparation, UUID(trial.definition["algorithm"]["market_preparation_id"])
        )
        settings = OptionExecutionSettings.model_validate(
            trial.definition["algorithm"]["option_execution"]
        )
        if version is None or preparation is None or settings.fixture_window is not None:
            raise ValueError("Missing exact draft")
        if (
            version.created_at is None
            or version.created_at > at
            or trial.created_at is None
            or trial.created_at > at
        ):
            raise ValueError("Draft/version is not yet available")
        policies = {}
        for kind in PolicyKind:
            identity = (
                settings.policy_id
                if kind == PolicyKind.PAPER
                else UUID(trial.definition["policies"][kind.value]["id"])
            )
            policy = session.get(LivePolicy, identity)
            if policy is None:
                raise ValueError("Missing saved policy")
            if policy.created_at is None or policy.created_at > at:
                raise ValueError("Policy is not yet available")
            if kind.value in trial.definition["policies"]:
                saved = trial.definition["policies"][kind.value]
                if (
                    saved["hash"] != policy.body_hash
                    or saved["version"] != policy.version
                    or saved["body"] != policy.body
                    or saved["fixture_only"]
                ):
                    raise ValueError("Policy snapshot mismatch")
            policies[kind] = policy
        if policies[PolicyKind.PAPER].body_hash != settings.policy_hash:
            raise ValueError("Execution policy hash mismatch")
        if not binding.scope.shadow and (
            trial.paper_policy_id != settings.policy_id
            or trial.starting_capital != settings.capital
        ):
            raise ValueError("Draft account mismatch")
        expected, _ = validate_draft_definition(
            session,
            owner=binding.scope.owner,
            version=version,
            preparation=preparation,
            expiry=binding.scope.expiry,
            policies=policies,
            capital=settings.capital,
            now=at,
            allow_expired=allow_expired,
        )
        if expected != binding:
            raise ValueError("Saved binding differs from exact version")
        return preparation
    except (ValueError, KeyError, TypeError) as exc:
        raise AdmissionBlocked("EXPANDED_DRAFT_IDENTITY_INVALID") from exc


def entry_actions(calendar: OptionCalendar, binding: StrategyBinding) -> list[Any]:
    expiry, model = binding.scope.expiry, binding.scope.model
    day = (
        expiry
        if model == OptionModel.MODEL5
        else calendar.hedge_entry_day(expiry)
        if model == OptionModel.MONTHLY_HEDGE
        else calendar.calendar.previous_session(expiry).session_date
    )
    return [
        row
        for row in calendar.events_on(day)
        if row.model == model and row.expiry == expiry and row.kind == ScheduledKind.ENTRY
    ]


def cycle_signature(calendar: OptionCalendar, binding: StrategyBinding) -> list[tuple[Any, ...]]:
    entries = entry_actions(calendar, binding)
    days = {row.at.astimezone(EXCHANGE_ZONE).date() for row in entries} | {binding.scope.expiry}
    return sorted(
        (row.kind.value, row.at, row.attempt, row.skip_reason or "")
        for day in days
        for row in calendar.events_on(day)
        if row.model == binding.scope.model and row.expiry == binding.scope.expiry
    )


def admit_capture(
    session: Session,
    trial: LiveTrialSession,
    binding: StrategyBinding,
    checkpoint: OptionCheckpoint,
    event: InputEnvelope,
) -> dict[str, Any]:
    capture_identity(session, event)
    if event.kind != InputKind.COMMAND_BARRIER or event.origin != InputOrigin.OPERATOR:
        raise AdmissionBlocked("EXPANDED_COMMAND_PROVENANCE_INVALID")
    held = checkpoint.position is not None
    pinned = bound_draft(session, trial, binding, at=event.available_at, allow_expired=held)
    current: OptionMarketPreparation | None
    if held:
        # Resume of an existing position must keep independent exit/settlement
        # paths; stale preparation is already handled by exit-only subscriptions.
        current = pinned
    else:
        current = session.scalar(
            select(OptionMarketPreparation)
            .where(
                OptionMarketPreparation.owner == binding.scope.owner,
                OptionMarketPreparation.index_name == binding.scope.index.value,
                OptionMarketPreparation.session_date
                == event.available_at.astimezone(EXCHANGE_ZONE).date(),
                OptionMarketPreparation.body["profile"] == pinned.body["profile"],
                OptionMarketPreparation.prepared_at <= event.available_at,
            )
            .order_by(OptionMarketPreparation.prepared_at.desc(), OptionMarketPreparation.id)
            .limit(1)
        )
        if current is None:
            raise AdmissionBlocked("EXPANDED_CURRENT_PREPARATION_REQUIRED")
        if (
            current.owner != binding.scope.owner
            or current.index_name != binding.scope.index.value
            or current.prepared_at > event.available_at
            or current.session_date != event.available_at.astimezone(EXCHANGE_ZONE).date()
            or current.body["profile"] != pinned.body["profile"]
        ):
            raise AdmissionBlocked("EXPANDED_PREPARATION_SCOPE_INVALID")
        summary = preparation_summary(current)
        if summary["blockers"]:
            raise AdmissionBlocked("EXPANDED_PREPARATION_BLOCKED")
        calendar = restore_calendar(current.body["calendar"])
        original = restore_calendar(pinned.body["calendar"])
        actions = entry_actions(calendar, binding)
        if calendar.index != binding.scope.index or cycle_signature(
            calendar, binding
        ) != cycle_signature(original, binding):
            raise AdmissionBlocked("EXPANDED_CALENDAR_CYCLE_CHANGED")
        if not actions or any(row.skip_reason for row in actions):
            raise AdmissionBlocked("EXPANDED_ENTRY_SESSION_INELIGIBLE")
        if all(row.at + timedelta(seconds=60) <= event.available_at for row in actions):
            raise AdmissionBlocked("EXPANDED_ENTRY_WINDOWS_PASSED")
        if binding.scope.model == OptionModel.MODEL5 and binding.scope.configuration == "5A-v0.2":
            if current.body.get("official_close_import") is None:
                raise AdmissionBlocked("MODEL5_OFFICIAL_HISTORY_REQUIRED")
            history = DailyCloseHistory.model_validate(current.body["daily_close_history"])
            if any(row.fixture_only for row in history.observations):
                raise AdmissionBlocked("MODEL5_OFFICIAL_HISTORY_REQUIRED")
    return {
        "version": ADMISSION_VERSION,
        "artifact_hash": ADMISSION_ARTIFACT_HASH,
        "preparation_id": str(current.id),
        "preparation_hash": current.body_hash,
        "source_sequence": event.sequence,
        "stream_id": str(event.stream_id),
        "held_position_resume": held,
        "counted_trial": False,
        "quote_qualification": "DEFERRED_TO_EXECUTOR",
    }
