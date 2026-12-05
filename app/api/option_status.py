"""Saved decision and schedule projections; no runtime execution or admission."""

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.schemas.option_trials import (
    OptionCycleAction,
    OptionLatestDecision,
    OptionScheduleStatus,
    OptionStatusTimer,
)
from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint
from app.db.models.live import LiveDecision, LiveInputEvent, LiveTrialSession
from app.domain.live.algorithm import IntentAction, State
from app.domain.live.expiry_condors import condor_input_deadline
from app.domain.live.model2_expanded import expanded_model2_input_deadline
from app.domain.live.model6 import model6_input_deadline
from app.domain.live.monthly_hedge import monthly_hedge_input_deadline
from app.domain.live.option_calendar import ScheduledKind
from app.domain.live.option_strategy import OptionCheckpoint, OptionModel, StrategyBinding
from app.domain.live.scaled_strategy import scaled_input_deadline
from app.domain.live.values import canonical_hash
from app.infrastructure.live.option_preparation import restore_calendar


def latest_decision(session: Session, trial: LiveTrialSession) -> OptionLatestDecision | None:
    row = session.execute(
        select(LiveDecision, LiveInputEvent.available_at)
        .join(LiveInputEvent, LiveInputEvent.sequence == LiveDecision.source_sequence)
        .where(LiveDecision.session_id == trial.id, LiveDecision.source_sequence <= trial.cursor)
        .order_by(LiveDecision.source_sequence.desc(), LiveDecision.ordinal.desc())
        .limit(1)
    ).one_or_none()
    if row is None:
        return None
    decision, at = row
    return OptionLatestDecision(
        id=decision.id,
        source_sequence=decision.source_sequence,
        ordinal=decision.ordinal,
        available_at=at,
        type=decision.decision_type,
        reasons=decision.reason_codes,
        outputs=decision.outputs,
        input_references=decision.input_references,
        feature_references=decision.feature_references,
        code_digest=decision.code_digest,
        policy_digest=decision.policy_digest,
    )


def schedule_status(
    trial: LiveTrialSession,
    binding: StrategyBinding,
    checkpoint: OptionCheckpoint,
    execution: OptionExecutionCheckpoint | None,
    *,
    now: datetime,
) -> OptionScheduleStatus:
    timers: list[OptionStatusTimer] = []
    running = trial.state == "RUNNING"
    enabled = running or bool(
        execution and execution.operator_flatten and execution.operator_flatten.status == "ACTIVE"
    )

    def timer(kind: str, at: datetime, active: bool) -> None:
        timers.append(
            OptionStatusTimer(kind=kind, at=at, overdue=at < now, lifecycle_enabled=active)
        )

    if execution:
        if execution.pending:
            timer("ACTIVATION", execution.pending.source.available_at, enabled)
            if execution.pending.request.action == IntentAction.ENTRY:
                timer(
                    "ENTRY_DEADLINE",
                    execution.pending.scheduled_at + timedelta(seconds=60),
                    enabled,
                )
        if execution.attempt:
            attempt = execution.attempt
            if attempt.initial:
                timer(
                    "QUOTE_RECHECK",
                    attempt.initial.cut.available_at + timedelta(seconds=1),
                    enabled,
                )
            if attempt.request.action == IntentAction.ENTRY:
                timer("ENTRY_DEADLINE", attempt.deadline, enabled)
            elif not attempt.exit_alerted:
                timer("EXIT_ALERT", attempt.trigger_at + timedelta(minutes=5), enabled)
        if execution.retry:
            timer("ENTRY_RETRY", execution.retry.at, running)
            timer("RETRY_DEADLINE", execution.retry.at + timedelta(seconds=60), running)
        if execution.account.entry and execution.awaiting_since:
            timer("SETTLEMENT_ELIGIBILITY", execution.awaiting_since, True)
    state = State(checkpoint.state_schema, checkpoint.state_json)
    deadline = (
        model6_input_deadline(state)
        or monthly_hedge_input_deadline(state)
        or condor_input_deadline(state)
        or expanded_model2_input_deadline(state)
        or scaled_input_deadline(state)
    )
    if deadline:
        timer("STRATEGY_INPUT_DEADLINE", deadline, running)
    timers.sort(key=lambda row: (row.at, row.kind))

    policy = trial.definition.get("policies", {}).get("CALENDAR")
    if policy is None or (binding.fixture_only and "fixture" in policy.get("body", {})):
        return OptionScheduleStatus(
            calendar_hash=None,
            availability="UNAVAILABLE",
            reason="PINNED_CALENDAR_UNAVAILABLE",
            actions=[],
            next_calendar_action_at=None,
            timers=timers,
        )
    if canonical_hash(policy["body"]) != policy["hash"]:
        raise ValueError("Pinned calendar hash mismatch")
    calendar = restore_calendar(policy["body"])
    if calendar.index != binding.scope.index:
        raise ValueError("Calendar index differs from binding")
    expiry = binding.scope.expiry
    if expiry not in calendar.calendar.weekly_expiries:
        raise ValueError("Bound expiry is not listed")
    day = (
        calendar.hedge_entry_day(expiry)
        if binding.scope.model == OptionModel.MONTHLY_HEDGE
        else expiry
        if binding.scope.model in {OptionModel.MODEL4, OptionModel.MODEL5}
        else calendar.calendar.previous_session(expiry).session_date
    )
    actions = sorted(
        (
            row
            for day in sorted({day, expiry})
            for row in calendar.events_on(day)
            if row.model == binding.scope.model and row.expiry == expiry
        ),
        key=lambda row: (row.at, row.kind, row.attempt),
    )
    closed = bool(
        execution
        and (execution.account.trades or execution.account.settlements)
        and execution.account.entry is None
    )
    held = checkpoint.position is not None
    if held and execution and execution.account.entry and execution.awaiting_since is None:
        for action in actions:
            if action.kind == ScheduledKind.SETTLEMENT:
                timer("SETTLEMENT_ELIGIBILITY", action.at, True)
        timers.sort(key=lambda row: (row.at, row.kind))
    future = [
        row.at
        for row in actions
        if row.at >= now
        and row.skip_reason is None
        and not closed
        and (row.kind != ScheduledKind.ENTRY or not held)
    ]
    return OptionScheduleStatus(
        calendar_hash=policy["hash"],
        availability="AVAILABLE",
        reason=None,
        actions=[
            OptionCycleAction(
                kind=row.kind.value, at=row.at, attempt=row.attempt, skip_reason=row.skip_reason
            )
            for row in actions
        ],
        next_calendar_action_at=min(future, default=None),
        timers=timers,
    )
