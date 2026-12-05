"""Read projections; no signal evaluation, quote matching or real-order path."""

from typing import Any
from uuid import UUID

from app.api.schemas.option_trials import OptionTrialDetail, OptionTrialSummary
from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint
from app.db.models.live import LiveTrialSession
from app.domain.live.algorithm import IntentAction
from app.domain.live.option_strategy import OptionCheckpoint, PositionStatus, StrategyBinding


def trial_summary(trial: LiveTrialSession, binding: StrategyBinding) -> OptionTrialSummary:
    return OptionTrialSummary(
        trial_id=trial.id,
        scope=binding.scope,
        fixture_only=binding.fixture_only,
        provenance="SYNTHETIC" if binding.fixture_only else "REAL_FEED",
        state=trial.state,
        reason=trial.reason,
        revision=trial.revision,
        sequence=trial.cursor,
        definition_hash=trial.definition_hash,
    )


def trial_detail(
    trial: LiveTrialSession,
    binding: StrategyBinding,
    checkpoint: OptionCheckpoint,
    execution: OptionExecutionCheckpoint | None,
    *,
    pending_id: UUID | None = None,
    latest_result: dict[str, Any] | None = None,
) -> OptionTrialDetail:
    request = checkpoint.pending_request
    status: Any = "WAITING"
    if checkpoint.position is not None:
        status = checkpoint.position.status.value
    if request is not None:
        if request.action == IntentAction.EXIT and status not in {
            PositionStatus.AWAITING_SETTLEMENT,
            PositionStatus.UNRESOLVED,
        }:
            status = "EXIT_PENDING"
        elif checkpoint.position is None:
            status = "ENTRY_PENDING"
    outcome = execution.outcome if execution else None
    if execution and checkpoint.position is None and request is None:
        if execution.retry:
            status = "ENTRY_PENDING"
        elif outcome and outcome.startswith("SKIP_"):
            status = "SKIPPED"
        elif execution.account.trades or execution.account.settlements:
            status = "CLOSED"
    next_at = None
    if execution:
        if execution.pending:
            next_at = execution.pending.scheduled_at
        elif execution.retry:
            next_at = execution.retry.at
    return OptionTrialDetail(
        trial=trial_summary(trial, binding),
        binding=binding,
        checkpoint_at=checkpoint.available_at,
        position=checkpoint.position,
        execution_status=status,
        outcome=outcome,
        recovery_blocked=execution.recovery.blocked if execution else False,
        outstanding_request=request,
        pending_activation_or_retry_at=next_at,
        entry_deadline_at=execution.attempt.deadline
        if execution
        and execution.attempt
        and execution.attempt.request.action == IntentAction.ENTRY
        else None,
        pending_flatten_command_id=pending_id,
        latest_flatten_result=latest_result,
        operator_flatten=checkpoint.execution.get("state", {}).get("operator_flatten")
        if checkpoint.execution
        else None,
    )
