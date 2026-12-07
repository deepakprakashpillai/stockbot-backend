"""Fan out committed inputs to independent, explicitly registered paper reducers."""

import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import monotonic_ns
from types import MappingProxyType
from uuid import UUID

from sqlalchemy import String, func, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.application.live.ingestion import PendingInput
from app.application.live.ownership import RuntimeLease
from app.db.models.live import (
    LiveDecision,
    LiveInputEvent,
    LiveSessionStream,
    LiveTrialCommand,
    LiveTrialEvent,
    LiveTrialSession,
)
from app.db.models.option_strategy import OptionStrategyInstance
from app.db.repositories.live import apply_command, commit_transition, require_runtime_lease
from app.db.repositories.option_strategy import restore_option_strategy, unresolved_option_blocker
from app.domain.live.algorithm import State
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.expiry_condors import condor_input_deadline
from app.domain.live.model2_expanded import expanded_model2_input_deadline
from app.domain.live.model6 import model6_input_deadline
from app.domain.live.monthly_hedge import monthly_hedge_input_deadline
from app.domain.live.option_operator import FlattenCommand
from app.domain.live.option_recovery import restart_event_key
from app.domain.live.option_settlement import settlement_times
from app.domain.live.option_strategy import (
    CHECKPOINT_VERSION,
    OptionModel,
    OptionStrategy,
    OptionTransition,
    advance_checkpoint,
)
from app.domain.live.scaled_strategy import scaled_diagnostics, scaled_input_deadline
from app.domain.live.values import canonical_hash, canonical_json
from app.infrastructure.live.expiry_condor_adapters import (
    model4_partner_adapter,
    model5_adapter,
    model5_partner_adapter,
)
from app.infrastructure.live.input_store import as_envelope
from app.infrastructure.live.model2_expanded_adapter import expanded_model2_partner_adapter
from app.infrastructure.live.model6_adapter import model6_adapter, model6_partner_adapter
from app.infrastructure.live.monthly_hedge_adapter import (
    monthly_hedge_adapter,
    monthly_hedge_partner_adapter,
)
from app.infrastructure.live.option_admission import (
    AdmissionBlocked,
    admit_capture,
    capture_identity,
)
from app.infrastructure.live.option_execution_store import OptionExecutionStore
from app.infrastructure.live.option_market_runtime import OptionMarketRuntime
from app.infrastructure.live.option_operator_store import (
    RESULT,
    append_operator_event,
    operator_artifact_hash,
    pending_flatten,
    pending_flatten_sessions,
    record_operator_alerts,
)
from app.infrastructure.live.paper_store import cancel_outstanding

# Exact reducer registration permits controlled replay. Real starts still require
# the separate preflight/admission path below; registration is not activation.
_model6 = model6_adapter()
_hedge = monthly_hedge_adapter()
_model6_partner = model6_partner_adapter()
_hedge_partner = monthly_hedge_partner_adapter()
_model5 = model5_adapter()
_model5_partner = model5_partner_adapter()
_model4 = model4_partner_adapter()
_model2 = expanded_model2_partner_adapter()
EXPANDED_ADAPTERS: Mapping[tuple[OptionModel, str, str], OptionStrategy] = MappingProxyType(
    {
        _model6.adapter_identity: _model6,
        _hedge.adapter_identity: _hedge,
        _model6_partner.adapter_identity: _model6_partner,
        _hedge_partner.adapter_identity: _hedge_partner,
        _model5.adapter_identity: _model5,
        _model5_partner.adapter_identity: _model5_partner,
        _model4.adapter_identity: _model4,
        _model2.adapter_identity: _model2,
    }
)

_SELECTION_FIELDS = ("condor_selection", "selection", "hedge_selection")


def _strike_subs(body: bytes) -> list[object]:
    saved = json.loads(body)
    for field in _SELECTION_FIELDS:
        selection = saved.get(field)
        if isinstance(selection, dict) and selection.get("strike_subs"):
            return list(selection["strike_subs"])
    return []


def partner_diagnostics(
    adapter: object, prior: bytes, updated: bytes, scaled: Mapping[str, object]
) -> tuple[dict[str, object], tuple[str, ...]]:
    """NIFTY partner visibility: stop shadow and strike substitutions in decision outputs.

    Returns the extra outputs and the STRIKE_SUB reason the first time a selection shows one.
    Scaled chains keep their own diagnostics.
    """
    if scaled or getattr(adapter, "strike_rules", None) is None:
        return {}, ()
    saved = json.loads(updated)
    outputs: dict[str, object] = {}
    if saved.get("stop_shadow") is not None:
        outputs["stop_shadow"] = saved["stop_shadow"]
    subs = _strike_subs(updated)
    if subs:
        outputs["strike_subs"] = subs
    new = bool(subs) and not _strike_subs(prior)
    return outputs, ("STRIKE_SUB",) if new else ()


AUTOMATIC_RESTART_REASONS = (
    "RECOVERY_REQUIRED",
    "LEASE_LOST",
    "OVERLOADED",
    "CLOCK_DISCONTINUITY",
    "DATABASE_UNAVAILABLE",
    "CAPTURE_FAILED",
    "OPERATOR_SHUTDOWN",
)

logger = logging.getLogger(__name__)


def require_committed_option_input(session: Session, event: InputEnvelope) -> None:
    row = session.get(LiveInputEvent, event.sequence)
    if row is None or as_envelope(row) != event:
        raise LiveDomainError("Expanded evaluation requires the exact committed journal input")


class OptionRuntime:
    def __init__(
        self,
        factory: sessionmaker[Session],
        lease: RuntimeLease,
        *,
        adapters: Mapping[tuple[OptionModel, str, str], OptionStrategy] = EXPANDED_ADAPTERS,
        market: OptionMarketRuntime | None = None,
    ) -> None:
        self.factory = factory
        self.lease = lease
        self.adapters = MappingProxyType(dict(adapters))
        self.market = market

    def _finish_transaction(self, session: Session) -> None:
        # Flush ledger/projection/audit effects, then check the DB clock again.
        # A long write must not commit under a lease that expired after reduction.
        session.flush()
        require_runtime_lease(session, self.lease.owner, self.lease.fence)

    def due(self, *, now: datetime | None = None) -> tuple[PendingInput, ...]:
        now = datetime.now(UTC) if now is None else now
        pending: list[PendingInput] = []
        with self.factory() as session:
            restart_seen = (
                select(LiveInputEvent.sequence)
                .where(
                    LiveInputEvent.system_event_key
                    == func.concat(
                        "option-restart:",
                        LiveTrialSession.id.cast(String),
                        ":",
                        str(self.lease.epoch),
                    )
                )
                .exists()
            )
            abandoned = session.scalars(
                select(LiveTrialSession)
                .join(
                    OptionStrategyInstance, OptionStrategyInstance.session_id == LiveTrialSession.id
                )
                .where(
                    LiveTrialSession.state == "PAUSED",
                    or_(
                        LiveTrialSession.reason.in_(AUTOMATIC_RESTART_REASONS),
                        LiveTrialSession.checkpoint["position"]["id"].astext.is_not(None),
                        LiveTrialSession.id.in_(pending_flatten_sessions()),
                    ),
                    LiveTrialSession.current_stream_id != self.lease.stream,
                    or_(~restart_seen, LiveTrialSession.id.in_(pending_flatten_sessions())),
                )
                .order_by(LiveTrialSession.id)
                .limit(16)
            ).all()
            for trial in abandoned:
                operator = pending_flatten(session, trial.id)
                key = restart_event_key(
                    trial.id,
                    self.lease.epoch,
                    operator_id=UUID(operator.payload["command_id"]) if operator else None,
                )
                if (
                    session.scalar(
                        select(LiveInputEvent.sequence).where(
                            LiveInputEvent.system_event_key == key
                        )
                    )
                    is None
                ):
                    pending.append(
                        PendingInput(
                            InputKind.TIMER,
                            InputOrigin.SYSTEM,
                            now,
                            monotonic_ns(),
                            0,
                            canonical_json(
                                {"purpose": "OPTION_RESTART", "trial_id": str(trial.id)}
                            ),
                            system_event_key=key,
                            quality=("FIXTURE_ONLY",)
                            if trial.definition.get("algorithm", {}).get("fixture_only")
                            else (),
                        )
                    )
            rows = session.execute(
                select(LiveTrialSession, OptionStrategyInstance)
                .join(
                    OptionStrategyInstance, OptionStrategyInstance.session_id == LiveTrialSession.id
                )
                .where(
                    LiveTrialSession.current_stream_id == self.lease.stream,
                    LiveTrialSession.state.in_(("RUNNING", "PAUSED")),
                )
                .order_by(LiveTrialSession.id)
            ).all()
            generation = (
                session.scalar(
                    select(LiveInputEvent.connection_generation)
                    .where(
                        LiveInputEvent.stream_id == self.lease.stream,
                        LiveInputEvent.runtime_epoch == self.lease.epoch,
                        LiveInputEvent.origin == InputOrigin.WS_UPDATE,
                        LiveInputEvent.available_at <= now,
                    )
                    .order_by(LiveInputEvent.sequence.desc())
                    .limit(1)
                )
                or 0
            )
            for trial, instance in rows:
                if len(pending) >= 16:
                    break
                if trial.definition.get("algorithm", {}).get("option_execution") is None:
                    continue
                control = pending_flatten(session, trial.id)
                if control is not None:
                    command_id = control.payload["command_id"]
                    key = f"option-operator:{command_id}:{self.lease.epoch}"
                    if (
                        session.scalar(
                            select(LiveInputEvent.sequence).where(
                                LiveInputEvent.system_event_key == key
                            )
                        )
                        is None
                    ):
                        pending.append(
                            PendingInput(
                                InputKind.TIMER,
                                InputOrigin.SYSTEM,
                                now,
                                monotonic_ns(),
                                generation,
                                canonical_json(
                                    {
                                        "purpose": "OPTION_OPERATOR_CONTROL",
                                        "trial_id": str(trial.id),
                                        "command_id": command_id,
                                        "request_sequence": control.sequence,
                                    }
                                ),
                                system_event_key=key,
                                quality=("FIXTURE_ONLY",)
                                if instance.identity["fixture_only"]
                                else (),
                            )
                        )
                    continue
                try:
                    binding, checkpoint = restore_option_strategy(trial, instance)
                    execution = OptionExecutionStore(session, trial, binding, checkpoint)
                    state = execution.state
                    request = execution.request
                    execution_enabled = trial.state == "RUNNING" or (
                        state.operator_flatten is not None
                        and state.operator_flatten.status == "ACTIVE"
                    )
                    at, purpose = now, None
                    close = state.awaiting_since
                    if (
                        state.account.entry is not None
                        and close is None
                        and self.market is not None
                        and checkpoint.sequence > 0
                    ):
                        scheduling_cut = replace(
                            execution.observation(checkpoint.sequence),
                            available_at=now,
                            received_at=now,
                        )
                        _, calendar = self.market.strategy_inputs(
                            session, trial, instance, scheduling_cut
                        )
                        if calendar is not None:
                            close, _ = settlement_times(calendar, binding.scope.expiry)
                    if state.account.entry is not None and close is not None and now >= close:
                        # A durable minute cut also runs on quiet/closed feeds and
                        # while manually paused; only settlement bookkeeping runs then.
                        at = now.replace(second=0, microsecond=0)
                        purpose = f"SETTLEMENT_POLL:{at.isoformat()}"
                    if state.pending is not None and execution_enabled:
                        at = state.pending.source.available_at
                        purpose = "ACTIVATE"
                        if (
                            state.pending.request.action.value == "ENTRY"
                            and now >= state.pending.scheduled_at + timedelta(seconds=60)
                        ):
                            purpose, at = (
                                "ENTRY_DEADLINE",
                                state.pending.scheduled_at + timedelta(seconds=60),
                            )
                    elif state.attempt is not None and execution_enabled:
                        attempt = state.attempt
                        if attempt.initial is not None:
                            at = attempt.initial.cut.available_at + timedelta(seconds=1)
                            purpose = f"RECHECK:{attempt.initial.cut.sequence}"
                        if attempt.request.action.value == "ENTRY" and now >= attempt.deadline:
                            purpose, at = "ENTRY_DEADLINE", attempt.deadline
                        elif (
                            attempt.request.action.value == "EXIT"
                            and not attempt.exit_alerted
                            and now >= attempt.trigger_at + timedelta(minutes=5)
                        ):
                            purpose, at = "EXIT_ALERT", attempt.trigger_at + timedelta(minutes=5)
                    elif state.retry is not None and trial.state == "RUNNING":
                        at, purpose = state.retry.at, "ENTRY_RETRY"
                        if now >= state.retry.at + timedelta(seconds=60):
                            at, purpose = state.retry.at + timedelta(seconds=60), "RETRY_DEADLINE"
                    if purpose is None:
                        saved_state = State(checkpoint.state_schema, checkpoint.state_json)
                        deadline = (
                            model6_input_deadline(saved_state)
                            or monthly_hedge_input_deadline(saved_state)
                            or condor_input_deadline(saved_state)
                            or expanded_model2_input_deadline(saved_state)
                            or scaled_input_deadline(saved_state)
                        )
                        if deadline is not None:
                            label = binding.scope.model.value
                            at, purpose = deadline, f"{label}_INPUT_DEADLINE:{deadline.isoformat()}"
                    if purpose is None or now < at:
                        continue
                    identity = (
                        str(request.id)
                        if request
                        else str(state.retry.position_id)
                        if state.retry
                        else ""
                    )
                    key = f"option-execution:{trial.id}:{identity}:{purpose}:{self.lease.epoch}"
                    if purpose == "ACTIVATE":
                        assert request is not None
                        key = execution.activation_key(request)
                    if (
                        session.scalar(
                            select(LiveInputEvent.sequence).where(
                                LiveInputEvent.system_event_key == key
                            )
                        )
                        is not None
                    ):
                        continue
                    payload = {
                        "trial_id": str(trial.id),
                        "purpose": "OPTION_EXECUTION",
                        "action": purpose,
                        "scheduled_at": at,
                        "intent_id": identity,
                    }
                    if state.retry is not None:
                        payload.update({"position_id": str(state.retry.position_id), "attempt": 2})
                    pending.append(
                        PendingInput(
                            InputKind.INTENT_ACTIVATION
                            if purpose == "ACTIVATE"
                            else InputKind.TIMER,
                            InputOrigin.SYSTEM,
                            now,
                            monotonic_ns(),
                            generation,
                            canonical_json(payload),
                            source_at=at,
                            system_event_key=key,
                            quality=("FIXTURE_ONLY",) if binding.fixture_only else (),
                        )
                    )
                except (LiveDomainError, ValueError):
                    # The per-strategy evaluation lane records/preserves the
                    # invalid projection. A bad timer source cannot stop siblings.
                    continue
                if len(pending) >= 16:
                    break
        return tuple(pending)

    def evaluate(self, event: InputEnvelope) -> bool:
        if event.stream_id != self.lease.stream or event.runtime_epoch != self.lease.epoch:
            raise LiveDomainError("Expanded runtime cannot consume another capture stream")
        if event.kind == InputKind.COMMAND_BARRIER:
            return self._apply_barrier(event)
        if (
            event.kind == InputKind.TIMER
            and event.origin == InputOrigin.SYSTEM
            and event.payload.get("purpose") == "OPTION_OPERATOR_CONTROL"
        ):
            try:
                self._apply_operator_control(event)
            except (LiveDomainError, ValueError):
                self._reject_operator_control(event)
            return False
        if (
            event.kind == InputKind.TIMER
            and event.origin == InputOrigin.SYSTEM
            and event.payload.get("purpose") == "OPTION_RESTART"
        ):
            try:
                self._restart(event)
            except (LiveDomainError, ValueError):
                with self.factory.begin() as session:
                    require_runtime_lease(session, self.lease.owner, self.lease.fence)
                    trial = session.get_one(
                        LiveTrialSession, UUID(str(event.payload["trial_id"])), with_for_update=True
                    )
                    if trial.state == "PAUSED":
                        trial.reason = "EXPANDED_RECONCILIATION_FAILED"
                        trial.revision += 1
                        number = (
                            session.scalar(
                                select(func.max(LiveTrialEvent.sequence)).where(
                                    LiveTrialEvent.session_id == trial.id
                                )
                            )
                            or 0
                        )
                        session.add(
                            LiveTrialEvent(
                                session_id=trial.id,
                                sequence=number + 1,
                                event_type="OPTION_RESTART_REJECTED",
                                version=CHECKPOINT_VERSION,
                                payload={"source_sequence": event.sequence, "reason": trial.reason},
                            )
                        )
                        queued = pending_flatten(session, trial.id)
                        if queued is not None:
                            append_operator_event(
                                session,
                                trial,
                                RESULT,
                                {
                                    "command_id": queued.payload["command_id"],
                                    "status": "REJECTED",
                                    "reason": "OPERATOR_RESTART_RECONCILIATION_FAILED",
                                    "source_sequence": event.sequence,
                                },
                            )
                        record_operator_alerts(
                            session,
                            trial,
                            ["EXPANDED_STRATEGY_ERROR"],
                            source_sequence=event.sequence,
                            stream=event.stream_id,
                        )
                        self._finish_transaction(session)
            return False
        with self.factory() as session:
            require_committed_option_input(session, event)
            ids = tuple(
                session.scalars(
                    select(OptionStrategyInstance.session_id)
                    .join(
                        LiveTrialSession, LiveTrialSession.id == OptionStrategyInstance.session_id
                    )
                    .where(
                        LiveTrialSession.current_stream_id == self.lease.stream,
                        LiveTrialSession.state.in_(("RUNNING", "PAUSED")),
                        LiveTrialSession.cursor < event.sequence,
                    )
                    .order_by(OptionStrategyInstance.session_id)
                )
            )
        for trial_id in ids:
            try:
                # A separate transaction per strategy prevents a reducer failure
                # from rolling back a sibling's committed checkpoint/decisions.
                self._evaluate_one(trial_id, event)
            except (LiveDomainError, ValueError):
                self._pause_failed(trial_id, event)
            # Database errors and lost runtime leases are shared infrastructure
            # failures and must propagate to the existing capture supervisor.
        return False

    def _apply_operator_control(self, event: InputEnvelope) -> None:
        with self.factory.begin() as session:
            require_runtime_lease(session, self.lease.owner, self.lease.fence)
            require_committed_option_input(session, event)
            trial = session.get_one(
                LiveTrialSession, UUID(str(event.payload["trial_id"])), with_for_update=True
            )
            queued = pending_flatten(session, trial.id)
            if (
                queued is None
                or queued.sequence != event.payload.get("request_sequence")
                or queued.payload["command_id"] != event.payload.get("command_id")
            ):
                return
            binding, prior = restore_option_strategy(
                trial, session.get_one(OptionStrategyInstance, trial.id)
            )
            command = FlattenCommand.model_validate(queued.payload["command"])
            if (
                trial.current_stream_id != event.stream_id
                or trial.state not in {"RUNNING", "PAUSED"}
                or trial.cursor >= event.sequence
                or command.digest != queued.payload["command_hash"]
                or command.principal != binding.scope.owner
                or queued.payload["identity_hash"] != binding.digest
                or binding.fixture_only != ("FIXTURE_ONLY" in event.quality)
            ):
                raise LiveDomainError("Operator control does not match its bound session")
            held_id = str(prior.position.id) if prior.position else None
            if held_id is not None and held_id != queued.payload["target_position_id"]:
                raise LiveDomainError("Operator target position changed after acceptance")
            execution = OptionExecutionStore(session, trial, binding, prior)
            execution.reconcile()
            observations, market = (
                self.market.frame(
                    session, trial, session.get_one(OptionStrategyInstance, trial.id), event
                )
                if self.market
                else ((), None)
            )
            _, calendar = (
                self.market.strategy_inputs(
                    session, trial, session.get_one(OptionStrategyInstance, trial.id), event
                )
                if self.market
                else (None, None)
            )
            execution.advance(
                event, market, calendar=calendar, observations=observations, trading_enabled=False
            )
            projected = execution.project(prior)
            execution.flatten(
                command,
                UUID(queued.payload["command_id"]),
                event,
                requested_at=datetime.fromisoformat(queued.payload["requested_at"]),
                position_status=projected.position.status if projected.position else None,
            )
            updated = execution.project(projected).model_copy(
                update={
                    "sequence": event.sequence,
                    "stream_id": event.stream_id,
                    "runtime_epoch": event.runtime_epoch,
                    "available_at": event.available_at,
                }
            )
            decision = LiveDecision(
                session_id=trial.id,
                stream_id=event.stream_id,
                source_sequence=event.sequence,
                ordinal=0,
                decision_type="OPTION_OPERATOR_CONTROL",
                reason_codes=list(execution.notices),
                input_references={
                    "trigger": event.sequence,
                    "operator_request_sequence": queued.sequence,
                },
                feature_references={},
                outputs={
                    "operator_flatten": execution.state.operator_flatten.model_dump(mode="json")
                    if execution.state.operator_flatten
                    else None,
                    "paper_execution": execution.fill_outputs(),
                    "strategy_artifact_hash": binding.artifact_hash,
                },
                code_digest=operator_artifact_hash(),
                policy_digest=execution.settings.policy_hash,
                origin="FORWARD",
            )
            commit_transition(
                session,
                owner=self.lease.owner,
                fence=self.lease.fence,
                session_id=trial.id,
                stream_id=event.stream_id,
                expected_revision=trial.revision,
                expected_cursor=trial.cursor,
                new_cursor=event.sequence,
                checkpoint=updated.body(),
                checkpoint_version=CHECKPOINT_VERSION,
                decisions=[decision],
                allow_paused=True,
            )
            execution.persist(decision)
            trial.state, trial.reason = "PAUSED", "OPERATOR_PAPER_FLATTEN"
            trial.revision += 1
            session.flush()
            append_operator_event(
                session,
                trial,
                RESULT,
                {
                    "command_id": queued.payload["command_id"],
                    "status": "APPLIED",
                    "source_sequence": event.sequence,
                    "stream_id": str(event.stream_id),
                    "operator_flatten": execution.state.operator_flatten.model_dump(mode="json")
                    if execution.state.operator_flatten
                    else None,
                },
            )
            record_operator_alerts(
                session,
                trial,
                execution.notices,
                source_sequence=event.sequence,
                stream=event.stream_id,
            )
            self._finish_transaction(session)

    def _reject_operator_control(self, event: InputEnvelope) -> None:
        with self.factory.begin() as session:
            require_runtime_lease(session, self.lease.owner, self.lease.fence)
            require_committed_option_input(session, event)
            trial = session.get_one(
                LiveTrialSession, UUID(str(event.payload["trial_id"])), with_for_update=True
            )
            queued = pending_flatten(session, trial.id)
            if queued is None or queued.payload["command_id"] != event.payload.get("command_id"):
                return
            if trial.state in {"RUNNING", "PAUSED"}:
                trial.state, trial.reason = "PAUSED", "OPERATOR_FLATTEN_REJECTED"
                trial.revision += 1
                session.flush()
            append_operator_event(
                session,
                trial,
                RESULT,
                {
                    "command_id": queued.payload["command_id"],
                    "status": "REJECTED",
                    "reason": "OPERATOR_ACCOUNT_OR_CHECKPOINT_INVALID",
                    "source_sequence": event.sequence,
                },
            )
            record_operator_alerts(
                session,
                trial,
                ["OPERATOR_FLATTEN_REJECTED"],
                source_sequence=event.sequence,
                stream=event.stream_id,
            )
            self._finish_transaction(session)

    def _restart(self, event: InputEnvelope) -> None:
        with self.factory.begin() as session:
            require_runtime_lease(session, self.lease.owner, self.lease.fence)
            require_committed_option_input(session, event)
            trial = session.get_one(
                LiveTrialSession, UUID(str(event.payload["trial_id"])), with_for_update=True
            )
            if trial.state != "PAUSED" or trial.current_stream_id == event.stream_id:
                return
            instance = session.get_one(OptionStrategyInstance, trial.id)
            binding, checkpoint = restore_option_strategy(trial, instance)
            if not binding.fixture_only:
                capture_identity(session, event)
            # The database only lets an operator RESUME move a paused trial to a new
            # stream. If it refuses this automatic continuation, leave the trial
            # paused for the operator instead of failing the whole runtime.
            savepoint = session.begin_nested()
            try:
                manual = (
                    checkpoint.execution is not None
                    and checkpoint.execution.get("state", {}).get("operator_flatten") is not None
                )
                queued_operator = pending_flatten(session, trial.id) is not None
                preserve_paused = (
                    trial.reason not in AUTOMATIC_RESTART_REASONS or manual or queued_operator
                )
                if (
                    trial.reason not in AUTOMATIC_RESTART_REASONS
                    and checkpoint.position is None
                    and not queued_operator
                ):
                    return
                adapter = self.adapters.get(binding.adapter_identity)
                if (adapter is None and not preserve_paused) or binding.fixture_only != (
                    "FIXTURE_ONLY" in event.quality
                ):
                    raise LiveDomainError(
                        "Expanded restart adapter or capture provenance is invalid"
                    )
                # Revalidate current executable identity before authorizing continuation.
                if not preserve_paused:
                    assert adapter is not None
                    adapter.initialize(binding)
                execution = OptionExecutionStore(session, trial, binding, checkpoint)
                execution.reconcile()
                session.add(LiveSessionStream(session_id=trial.id, stream_id=event.stream_id))
                session.flush()
                execution.rebase(event)
                checkpoint = execution.project(checkpoint).model_copy(
                    update={
                        "sequence": event.sequence,
                        "stream_id": event.stream_id,
                        "runtime_epoch": event.runtime_epoch,
                        "available_at": event.available_at,
                    }
                )
                trial.current_stream_id = event.stream_id
                trial.cursor = event.sequence
                trial.checkpoint = checkpoint.body()
                trial.checkpoint_hash = canonical_hash(trial.checkpoint)
                trial.state = "PAUSED" if preserve_paused else "RUNNING"
                trial.reason = (
                    "OPERATOR_PAPER_FLATTEN"
                    if manual
                    else trial.reason
                    if preserve_paused
                    else "OPTION_RECOVERING"
                )
                trial.revision += 1
                number = (
                    session.scalar(
                        select(func.max(LiveTrialEvent.sequence)).where(
                            LiveTrialEvent.session_id == trial.id
                        )
                    )
                    or 0
                )
                session.add(
                    LiveTrialEvent(
                        session_id=trial.id,
                        sequence=number + 1,
                        event_type="OPTION_RESTART_RECONCILED",
                        version=CHECKPOINT_VERSION,
                        payload={
                            "source_sequence": event.sequence,
                            "stream_id": str(event.stream_id),
                            "recovery_policy": execution.state.recovery.version,
                            "strategy_paused": preserve_paused,
                        },
                    )
                )
                session.flush()
                self._finish_transaction(session)
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) != "23514":
                    raise
                savepoint.rollback()
                logger.warning(
                    "Expanded trial %s stays paused until an operator resumes it", trial.id
                )

    def _apply_barrier(self, event: InputEnvelope) -> bool:
        with self.factory.begin() as session:
            command = session.get_one(LiveTrialCommand, UUID(str(event.payload["command_id"])))
            instance = session.get(OptionStrategyInstance, command.session_id)
            if instance is None:
                return False
            require_runtime_lease(session, self.lease.owner, self.lease.fence)
            require_committed_option_input(session, event)
            if command.status != "PENDING":
                return True
            trial = session.get_one(LiveTrialSession, instance.session_id, with_for_update=True)
            try:
                binding, checkpoint = restore_option_strategy(trial, instance)
            except (LiveDomainError, ValueError):
                apply_command(
                    session,
                    owner=self.lease.owner,
                    fence=self.lease.fence,
                    command_id=command.id,
                    barrier_sequence=event.sequence,
                    reject_reason="INVALID_EXPANDED_CHECKPOINT",
                )
                return True
            reject = None
            admission = None
            if command.principal != binding.scope.owner:
                reject = "OWNER_MISMATCH"
            if command.command in {"START", "RESUME"}:
                if binding.adapter_identity not in self.adapters:
                    reject = reject or "EXPANDED_ADAPTER_NOT_REGISTERED"
                elif binding.fixture_only:
                    if "FIXTURE_ONLY" not in event.quality:
                        reject = reject or "EXPANDED_CAPTURE_PROVENANCE_MISMATCH"
                elif reject is None:
                    try:
                        admission = admit_capture(session, trial, binding, checkpoint, event)
                    except AdmissionBlocked as exc:
                        reject = str(exc)
                    except (LiveDomainError, ValueError, KeyError, TypeError):
                        reject = "EXPANDED_ADMISSION_EVIDENCE_INVALID"
                blocker = unresolved_option_blocker(session, binding)
                if blocker is not None and blocker != trial.id:
                    reject = reject or "SKIP_UNRESOLVED"
            recovery_execution = None
            if command.command == "RESUME" and reject is None:
                try:
                    recovery_execution = OptionExecutionStore(session, trial, binding, checkpoint)
                    recovery_execution.reconcile()
                except (LiveDomainError, ValueError):
                    reject = "EXPANDED_RECONCILIATION_FAILED"
            if command.command == "STOP" and checkpoint.position is not None:
                reject = reject or "OPEN_OR_UNRESOLVED_POSITION"
            if (
                command.command == "RESUME"
                and checkpoint.execution is not None
                and checkpoint.execution.get("state", {}).get("operator_flatten") is not None
            ):
                reject = reject or "OPERATOR_FLATTEN_SIGNAL_FINALIZED"
            applied = apply_command(
                session,
                owner=self.lease.owner,
                fence=self.lease.fence,
                command_id=command.id,
                barrier_sequence=event.sequence,
                reject_reason=reject,
                result_details={
                    "admission": admission,
                    "state": "RUNNING"
                    if command.command in {"START", "RESUME"}
                    else "STOPPED"
                    if command.command == "STOP"
                    else "PAUSED",
                },
            )
            if applied.status != "APPLIED":
                return True
            if recovery_execution is not None:
                recovery_execution.rebase(event)
                checkpoint = recovery_execution.project(checkpoint)
            if command.command == "STOP" and checkpoint.execution is not None:
                execution = OptionExecutionStore(session, trial, binding, checkpoint)
                execution.state = replace(
                    execution.state, pending=None, attempt=None, retry=None, outcome="STOPPED"
                )
                cancel_outstanding(session, trial.id, "OPERATOR_STOP")
                checkpoint = execution.project(checkpoint)
            if trial.state == "STARTING":
                trial.state = "WARMING"
                trial.revision += 1
                session.flush()
            # Move the projection to the command cut too; otherwise a restart
            # would see different trial/checkpoint cursors and reject recovery.
            if trial.current_stream_id == event.stream_id:
                checkpoint = checkpoint.model_copy(
                    update={
                        "sequence": event.sequence,
                        "stream_id": event.stream_id,
                        "runtime_epoch": event.runtime_epoch,
                        "available_at": event.available_at,
                        "pending_request": None
                        if command.command == "STOP"
                        else checkpoint.pending_request,
                    }
                )
            trial.checkpoint = checkpoint.body()
            trial.checkpoint_hash = canonical_hash(trial.checkpoint)
            if command.command in {"START", "RESUME"}:
                trial.state = "RUNNING"
            elif command.command == "STOP":
                trial.state = "STOPPED"
                trial.ended_at = event.available_at
            trial.reason = None
            trial.revision += 1
            session.flush()
            self._finish_transaction(session)
            return True

    def _evaluate_one(self, trial_id: UUID, event: InputEnvelope) -> None:
        with self.factory.begin() as session:
            require_runtime_lease(session, self.lease.owner, self.lease.fence)
            require_committed_option_input(session, event)
            trial = session.get_one(LiveTrialSession, trial_id, with_for_update=True)
            if trial.state not in {"RUNNING", "PAUSED"} or trial.cursor >= event.sequence:
                return
            if pending_flatten(session, trial_id) is not None:
                return
            if event.kind == InputKind.TIMER and event.payload.get("trial_id") not in (
                None,
                str(trial.id),
            ):
                return
            if (
                session.scalar(
                    select(LiveTrialCommand.id)
                    .where(
                        LiveTrialCommand.session_id == trial_id,
                        LiveTrialCommand.status == "PENDING",
                        LiveTrialCommand.command.in_(("PAUSE", "STOP")),
                    )
                    .limit(1)
                )
                is not None
            ):
                return
            instance = session.get_one(OptionStrategyInstance, trial_id)
            binding, prior = restore_option_strategy(trial, instance)
            adapter = self.adapters.get(binding.adapter_identity)
            manual_execution = (
                prior.execution is not None
                and prior.execution.get("state", {}).get("operator_flatten") is not None
            )
            if adapter is None and not manual_execution and trial.state != "PAUSED":
                raise LiveDomainError("Expanded adapter is not registered")
            if event.kind == InputKind.GAP and prior.execution is None:
                raise LiveDomainError("Expanded feed gap requires recovery")
            if (
                event.kind == InputKind.METADATA
                and event.payload.get("purpose") == "OPTION_SUBSCRIPTION_BLOCKED"
                and str(trial.id) in event.payload.get("trial_ids", ())
            ):
                raise LiveDomainError("Expanded subscription exceeds configured capacity")
            observations, market = (
                self.market.frame(session, trial, instance, event) if self.market else ((), None)
            )
            contracts, calendar = (
                self.market.strategy_inputs(session, trial, instance, event)
                if self.market is not None
                else (None, None)
            )
            execution = None
            if trial.definition.get("algorithm", {}).get("option_execution") is not None:
                execution = OptionExecutionStore(session, trial, binding, prior)
                execution.advance(
                    event,
                    market,
                    calendar=calendar,
                    observations=observations,
                    trading_enabled=trial.state == "RUNNING",
                )
                prior = execution.project(prior)
            suspended = (
                trial.state == "PAUSED"
                or manual_execution
                or (
                    execution is not None
                    and execution.state.recovery.blocked
                    and execution.state.awaiting_since is None
                )
            )
            if suspended:
                updated = prior.model_copy(
                    update={
                        "sequence": event.sequence,
                        "stream_id": event.stream_id,
                        "runtime_epoch": event.runtime_epoch,
                        "available_at": event.available_at,
                    }
                )
                output = OptionTransition(state_json=prior.state_json)
            else:
                assert adapter is not None
                updated, output = advance_checkpoint(
                    binding,
                    adapter,
                    prior,
                    event,
                    observations=observations,
                    market=market,
                    execution=execution.context() if execution else None,
                    contracts=contracts,
                    calendar=calendar,
                )
            scaled = scaled_diagnostics(State(updated.state_schema, updated.state_json))
            extra, extra_reasons = (
                partner_diagnostics(adapter, prior.state_json, updated.state_json, scaled)
                if not suspended
                else ({}, ())
            )
            reasons = [
                *output.reasons,
                *(code for code in extra_reasons if code not in output.reasons),
            ]
            if execution is not None:
                if output.request is not None:
                    execution.stage(output.request, event, market)
                updated = execution.project(updated)
            decision = LiveDecision(
                session_id=trial_id,
                stream_id=event.stream_id,
                source_sequence=event.sequence,
                ordinal=0,
                decision_type="OPTION_STRATEGY_EVALUATION",
                reason_codes=reasons,
                input_references={"trigger": event.sequence},
                feature_references={
                    "observations": [row.sequence for row in observations],
                    "market_context_hash": market.digest if market else None,
                },
                outputs={
                    **scaled,
                    **extra,
                    "identity_hash": binding.digest,
                    "scope": binding.scope.model_dump(mode="json"),
                    "fixture_only": binding.fixture_only,
                    "basket_request": output.request.model_dump(mode="json")
                    if output.request
                    else None,
                },
                code_digest=binding.artifact_hash,
                policy_digest=binding.policy_hash,
                origin="FORWARD",
            )
            decisions = [decision] if reasons or output.request is not None else []
            if execution is not None and execution.notices:
                decisions.append(
                    LiveDecision(
                        session_id=trial_id,
                        stream_id=event.stream_id,
                        source_sequence=event.sequence,
                        ordinal=1,
                        decision_type="OPTION_PAPER_EXECUTION",
                        reason_codes=execution.notices,
                        input_references={"trigger": event.sequence},
                        feature_references={},
                        outputs={
                            **execution.fill_outputs(),
                            "strategy_artifact_hash": binding.artifact_hash,
                        },
                        code_digest=operator_artifact_hash()
                        if execution.state.operator_flatten is not None
                        else binding.artifact_hash,
                        policy_digest=execution.settings.policy_hash,
                        origin="FORWARD",
                    )
                )
            commit_transition(
                session,
                owner=self.lease.owner,
                fence=self.lease.fence,
                session_id=trial_id,
                stream_id=event.stream_id,
                expected_revision=trial.revision,
                expected_cursor=trial.cursor,
                new_cursor=event.sequence,
                checkpoint=updated.body(),
                checkpoint_version=CHECKPOINT_VERSION,
                decisions=decisions,
                allow_paused=True,
            )
            if execution is not None:
                execution.persist(decision if output.request is not None else None)
                # Strategy transition reasons that are operator alerts (for example the
                # 3-loss pause ending) are queued with the execution notices.
                record_operator_alerts(
                    session,
                    trial,
                    [*reasons, *execution.notices],
                    source_sequence=event.sequence,
                    stream=event.stream_id,
                )
                if trial.state == "RUNNING":
                    reason = "OPTION_RECOVERING" if execution.state.recovery.blocked else None
                    if trial.reason != reason:
                        trial.reason = reason
                        trial.revision += 1
                        session.flush()
            self._finish_transaction(session)

    def _pause_failed(self, trial_id: UUID, event: InputEnvelope) -> None:
        with self.factory.begin() as session:
            require_runtime_lease(session, self.lease.owner, self.lease.fence)
            trial = session.get_one(LiveTrialSession, trial_id, with_for_update=True)
            if trial.state not in {"RUNNING", "PAUSED"} or trial.cursor >= event.sequence:
                return
            if (
                session.scalar(
                    select(LiveTrialEvent.sequence)
                    .where(
                        LiveTrialEvent.session_id == trial_id,
                        LiveTrialEvent.event_type == "OPTION_STRATEGY_PAUSED",
                        LiveTrialEvent.payload["source_sequence"].astext == str(event.sequence),
                    )
                    .limit(1)
                )
                is not None
            ):
                return
            # Preserve the last valid checkpoint and position. No fabricated fill,
            # cursor advancement or exception text containing private data.
            trial.state = "PAUSED"
            trial.reason = (
                "EXPANDED_FEED_GAP" if event.kind == InputKind.GAP else "EXPANDED_STRATEGY_ERROR"
            )
            trial.revision += 1
            sequence = (
                session.scalar(
                    select(func.max(LiveTrialEvent.sequence)).where(
                        LiveTrialEvent.session_id == trial_id,
                    )
                )
                or 0
            )
            session.add(
                LiveTrialEvent(
                    session_id=trial_id,
                    sequence=sequence + 1,
                    event_type="OPTION_STRATEGY_PAUSED",
                    version=CHECKPOINT_VERSION,
                    payload={
                        "reason": trial.reason,
                        "source_sequence": event.sequence,
                        "stream_id": str(event.stream_id),
                    },
                )
            )
            record_operator_alerts(
                session,
                trial,
                ["EXPANDED_STRATEGY_ERROR"],
                source_sequence=event.sequence,
                stream=event.stream_id,
            )
            session.flush()
            self._finish_transaction(session)
