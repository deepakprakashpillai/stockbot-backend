"""Route committed market events and due timers for an admitted Model 2 trial."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from time import monotonic_ns
from typing import Any
from uuid import UUID, uuid5

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.application.live.ingestion import PendingInput
from app.application.live.model2_checkpoint import (
    CHECKPOINT_VERSION,
    Model2Checkpoint,
    PendingModel2Intent,
)
from app.application.live.model2_execution import ExitPlan
from app.application.live.model2_paper import paper_legs
from app.application.live.model2_signals import (
    EntrySignal,
    decide_exit,
    entry_window_deadline,
    select_entry,
)
from app.application.live.model2_timers import (
    due_attempt_timer,
    due_session_timer,
    expiry_boundary_timer,
)
from app.application.live.ownership import RuntimeLease
from app.db.models.live import LiveDecision, LiveInputEvent, LiveTrialCommand, LiveTrialSession
from app.db.repositories.live import commit_transition
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.model2_basket import qualify_book
from app.domain.live.values import canonical_hash, canonical_json
from app.domain.model2.calendar import Model2Calendar, Model2Session
from app.domain.model2.clock import choose_exit_reason
from app.domain.model2.market import BAR_INTERVAL, EXCHANGE_ZONE, exchange_time
from app.domain.model2.selection import ContractLookup
from app.infrastructure.live.input_store import as_envelope
from app.infrastructure.live.model2_store import (
    advance_model2_intent,
    finish_model2_cycle,
    mark_model2_expiry_unresolved,
    model2_books,
    pause_model2_on_gap,
    resolve_model2_activation,
    stage_model2_intent,
)


@dataclass(frozen=True, slots=True)
class Model2EntryInputs:
    spot_key: str
    vix_key: str
    contracts: ContractLookup
    quote_age: timedelta


class Model2Dispatch:
    """Process one trial on an existing fenced stream and qualified calendar."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        lease: RuntimeLease,
        trial_id: UUID,
        calendar: Model2Calendar,
        segment: str,
        *,
        entry_inputs: Model2EntryInputs | None = None,
        provisional: bool = False,
    ) -> None:
        self.factory = factory
        self.lease = lease
        self.trial_id = trial_id
        self.calendar = calendar
        self.segment = segment
        self.entry_inputs = entry_inputs
        self.provisional = provisional
        self.quality = () if provisional else ("FIXTURE_ONLY",)

    def _running(self, session: Session) -> LiveTrialSession | None:
        trial = session.get(LiveTrialSession, self.trial_id)
        if (
            trial is None
            or trial.state != "RUNNING"
            or trial.mode != "PAPER"
            or trial.current_stream_id != self.lease.stream
            or trial.checkpoint_version != CHECKPOINT_VERSION
        ):
            return None
        if (
            session.scalar(
                select(LiveTrialCommand.id)
                .where(
                    LiveTrialCommand.session_id == trial.id,
                    LiveTrialCommand.status == "PENDING",
                    LiveTrialCommand.command.in_(("PAUSE", "STOP")),
                )
                .limit(1)
            )
            is not None
        ):
            return None
        return trial

    def stage_intent(
        self,
        cut: InputEnvelope,
        signal: EntrySignal | ExitPlan,
        *,
        quote_age: timedelta,
        expires_at: datetime,
    ) -> UUID | None:
        with self.factory.begin() as session:
            trial = self._running(session)
            if trial is None or cut.sequence <= trial.cursor:
                return None
            state = self._restore(session, trial)
            return self._stage(session, trial, state, cut, signal, quote_age, expires_at)

    def _stage(
        self,
        session: Session,
        trial: LiveTrialSession,
        state: Model2Checkpoint,
        cut: InputEnvelope,
        signal: EntrySignal | ExitPlan,
        quote_age: timedelta,
        expires_at: datetime,
    ) -> UUID:
        identifier = uuid5(trial.id, f"model2-intent:{cut.sequence}")
        stage_model2_intent(
            session,
            lease=self.lease,
            trial=trial,
            state=state,
            intent=PendingModel2Intent(identifier, cut, signal, quote_age, expires_at),
        )
        return identifier

    def due(self, *, now: datetime | None = None) -> tuple[PendingInput, ...]:
        with self.factory() as session:
            trial = self._running(session)
            if trial is None:
                return ()
            state = self._restore(session, trial)
            now = datetime.now(UTC) if now is None else now
            if state.pending is not None:
                pending = state.pending
                if now < pending.source.available_at:
                    return ()
                activation = PendingInput(
                    InputKind.INTENT_ACTIVATION,
                    InputOrigin.SYSTEM,
                    now,
                    monotonic_ns(),
                    pending.source.connection_generation,
                    canonical_json({"trial_id": str(trial.id), "intent_id": str(pending.id)}),
                    system_event_key=f"intent-activation:{pending.id}",
                    quality=pending.source.quality,
                )
                return self._if_unjournaled(session, activation)
            generation = session.scalar(
                select(LiveInputEvent.connection_generation)
                .where(
                    LiveInputEvent.stream_id == self.lease.stream,
                    LiveInputEvent.runtime_epoch == self.lease.epoch,
                    *(
                        (LiveInputEvent.origin == InputOrigin.WS_UPDATE,)
                        if self.provisional
                        else (LiveInputEvent.sequence <= trial.cursor,)
                    ),
                )
                .order_by(LiveInputEvent.sequence.desc())
                .limit(1)
            )
            close = self._expiry_close(trial, state)
            if close is not None and now >= close:
                return self._if_unjournaled(
                    session,
                    expiry_boundary_timer(
                        trial.id,
                        close=close,
                        now=now,
                        generation=generation or 0,
                        monotonic_ns=monotonic_ns(),
                        quality=self.quality,
                    ),
                )
            if generation is None or generation < 1:
                return ()
            cycle = state.account.risk.current_cycle
            day = self._day(now)
            attempt = state.attempt
            timer = (
                due_attempt_timer(
                    trial.id, attempt, now=now, generation=generation, monotonic_ns=monotonic_ns()
                )
                if attempt is not None
                else due_session_timer(
                    trial.id,
                    cycle,
                    day,
                    now=now,
                    generation=generation,
                    monotonic_ns=monotonic_ns(),
                    quality=self.quality,
                )
                if cycle is not None and day is not None
                else None
            )
            return self._if_unjournaled(session, timer) if timer is not None else ()

    def _if_unjournaled(self, session: Session, event: PendingInput) -> tuple[PendingInput, ...]:
        if self.provisional and event.kind == InputKind.TIMER:
            event = replace(event, system_event_key=f"{self.lease.stream}:{event.system_event_key}")
        exists = session.scalar(
            select(LiveInputEvent.sequence)
            .where(
                LiveInputEvent.stream_id == self.lease.stream,
                LiveInputEvent.system_event_key == event.system_event_key,
            )
            .limit(1)
        )
        return (event,) if exists is None else ()

    def evaluate(self, cut: InputEnvelope) -> bool:
        """Advance an active intent; return false when a strategy/control handler owns the cut."""
        if cut.kind not in {
            InputKind.QUOTE_PATCH,
            InputKind.MARKET_STATUS,
            InputKind.TIMER,
            InputKind.GAP,
            InputKind.INTENT_ACTIVATION,
            InputKind.BAR_FINAL,
        }:
            return False
        if cut.kind in {InputKind.TIMER, InputKind.INTENT_ACTIVATION} and cut.payload.get(
            "trial_id"
        ) != str(self.trial_id):
            return False
        with self.factory.begin() as session:
            trial = self._running(session)
            if trial is None or cut.sequence <= trial.cursor:
                return False
            state = self._restore(session, trial)
            if trial.definition["policies"]["PAPER"].get("fixture_only") is not (
                "FIXTURE_ONLY" in cut.quality
            ):
                return False
            close = self._expiry_close(trial, state)
            if close is not None and cut.available_at >= close:
                operation = (
                    mark_model2_expiry_unresolved if state.account.position else finish_model2_cycle
                )
                operation(session, lease=self.lease, trial=trial, state=state, cut=cut)
                return True
            if cut.kind == InputKind.GAP:
                pause_model2_on_gap(session, lease=self.lease, trial=trial, state=state, cut=cut)
                return True
            if state.pending is not None and cut.kind in {
                InputKind.INTENT_ACTIVATION,
                InputKind.GAP,
            }:
                resolve_model2_activation(
                    session, lease=self.lease, trial=trial, state=state, cut=cut
                )
                return True
            if cut.kind == InputKind.INTENT_ACTIVATION:
                return False
            if state.attempt is None:
                if state.account.position is not None:
                    if self.provisional:
                        return self._evaluate_live_exit(session, trial, state, cut)
                    return self._evaluate_time_exit(session, trial, state, cut)
                return self._evaluate_entry(session, trial, state, cut)
            if cut.kind == InputKind.BAR_FINAL:
                return False
            intent_id = UUID(str(state.attempt.basket.activation.payload["intent_id"]))
            day = self._day(cut.available_at)
            window = (
                (
                    datetime.combine(day.session_date, day.opens_at, EXCHANGE_ZONE),
                    datetime.combine(day.session_date, day.closes_at, EXCHANGE_ZONE),
                )
                if day is not None
                and day.kind == "NORMAL"
                and day.opens_at is not None
                and day.closes_at is not None
                else None
            )
            advance_model2_intent(
                session,
                lease=self.lease,
                trial=trial,
                intent_id=intent_id,
                cut=cut,
                market_window=window,
                segment=self.segment,
            )
            return True

    def _entry_enabled(self, trial: LiveTrialSession) -> bool:
        paper_policy = trial.definition.get("policies", {}).get("PAPER", {})
        return self.entry_inputs is not None and paper_policy.get("fixture_only") is (
            not self.provisional
        )

    def _matching_quality(self, quality: tuple[str, ...] | list[str]) -> bool:
        return ("FIXTURE_ONLY" in quality) is not self.provisional

    def _day(self, at: datetime) -> Model2Session | None:
        try:
            return self.calendar.session(exchange_time(at).date())
        except ValueError:
            return None

    def _expiry_close(self, trial: LiveTrialSession, state: Model2Checkpoint) -> datetime | None:
        position = state.account.position
        if not self._entry_enabled(trial) or (position is None and not self.provisional):
            return None
        day = self.calendar.session(
            position.selection.cycle.expiry if position else self.calendar.coverage_end
        )
        if day is None or day.kind != "NORMAL" or day.closes_at is None:
            return None
        return datetime.combine(day.session_date, day.closes_at, EXCHANGE_ZONE)

    def _evaluate_time_exit(
        self, session: Session, trial: LiveTrialSession, state: Model2Checkpoint, cut: InputEnvelope
    ) -> bool:
        inputs = self.entry_inputs
        position = state.account.position
        if (
            inputs is None
            or not self._entry_enabled(trial)
            or position is None
            or state.pending is not None
            or cut.kind != InputKind.TIMER
            or cut.origin != InputOrigin.SYSTEM
            or cut.payload.get("purpose") != "TIME_EXIT"
        ):
            return False
        day = self._day(cut.available_at)
        if (
            day is None
            or day.kind != "NORMAL"
            or day.closes_at is None
            or exchange_time(cut.available_at).time() >= day.closes_at
        ):
            return False
        reason = decide_exit(position, cut, liquidation_debit_points=None)
        if reason is None:
            return False
        self._stage(
            session,
            trial,
            state,
            cut,
            ExitPlan(cut.available_at, reason),
            inputs.quote_age,
            datetime.max.replace(tzinfo=UTC),
        )
        return True

    def _evaluate_live_exit(
        self, session: Session, trial: LiveTrialSession, state: Model2Checkpoint, cut: InputEnvelope
    ) -> bool:
        inputs, position = self.entry_inputs, state.account.position
        if inputs is None or position is None or state.pending is not None:
            return False
        plan = state.exit_plan
        cycle = position.selection.cycle
        at = exchange_time(cut.available_at)
        day = self._day(at)
        if day is None or day.opens_at is None or day.closes_at is None:
            return False
        purpose = cut.payload.get("purpose")
        if (
            cut.kind == InputKind.MARKET_STATUS
            and cut.payload.get("segment_status", {}).get(self.segment) == "HALTED"
        ):
            plan = ExitPlan(cut.available_at, "EMERGENCY")
        monitoring: dict[str, Any] = {}
        if cut.kind == InputKind.TIMER and purpose == "MONITOR_COMPLETE":
            plan, sequences, monitoring = self._monitor(session, trial, state, cut)
        else:
            sequences = []
        time_reason = (
            decide_exit(position, cut, liquidation_debit_points=None)
            if (
                cut.kind == InputKind.TIMER
                and cycle.expiry == at.date()
                and day.opens_at <= at.time() < day.closes_at
            )
            else None
        )
        if time_reason == "TIME" and (plan is None or plan.reason == "TARGET"):
            plan = ExitPlan(cut.available_at, time_reason)
        if plan is None:
            if cut.kind == InputKind.TIMER and purpose == "MONITOR_COMPLETE":
                self._save_observation(
                    session,
                    trial,
                    state,
                    cut,
                    "PAPER_MONITOR",
                    "VIX_GAP" if monitoring.get("vix_gap") else "MONITOR_COMPLETED",
                    sequences=sequences,
                    outputs=monitoring,
                )
                return True
            return False
        changes_session = (
            at.date() == cycle.entry_session
            and at.time() >= day.closes_at
            or at.date() == cycle.expiry
            and at.time() < day.opens_at
        )
        if changes_session:
            if plan == state.exit_plan:
                return False
            self._save_observation(
                session,
                trial,
                state,
                cut,
                "PAPER_EXIT_PENDING",
                plan.reason,
                sequences=sequences,
                plan=plan,
                outputs=monitoring | {"planned_exit_at": plan.planned_at.isoformat()},
            )
            return True
        if not day.opens_at <= at.time() < day.closes_at:
            return False
        if cut.kind not in {
            InputKind.TIMER,
            InputKind.BAR_FINAL,
            InputKind.MARKET_STATUS,
            InputKind.QUOTE_PATCH,
        }:
            return False
        self._stage(
            session, trial, state, cut, plan, inputs.quote_age, datetime.max.replace(tzinfo=UTC)
        )
        return True

    def _opening_check(
        self,
        session: Session,
        trial: LiveTrialSession,
        state: Model2Checkpoint,
        cut: InputEnvelope,
        day: Model2Session,
    ) -> bool:
        position, inputs = state.account.position, self.entry_inputs
        assert position and inputs and day.opens_at and day.closes_at
        opens, closes = (
            datetime.combine(day.session_date, clock, EXCHANGE_ZONE)
            for clock in (day.opens_at, day.closes_at)
        )
        legs = paper_legs(position.selection, closing=True)
        books, update, _ = model2_books(
            session, cut, legs, market_window=(opens, closes), segment=self.segment
        )
        if update is None or not timedelta(0) <= cut.available_at - update.received_at <= timedelta(
            seconds=2
        ):
            return False
        readings = [qualify_book(leg, books.get(leg.key), cut, inputs.quote_age) for leg in legs]
        if any(row is None or row.received_at < opens for row in readings):
            return False
        debit = sum(
            (
                row.price * (1 if leg.side.value == "BUY" else -1)
                for row, leg in zip(readings, legs, strict=True)
                if row is not None
            ),
            Decimal(0),
        )
        plan = state.exit_plan
        if decide_exit(position, cut, liquidation_debit_points=debit) == "STOP":
            plan = ExitPlan(
                cut.available_at,
                "STOP_GAP",
                original_reason=plan.reason if plan else None,
                original_at=plan.planned_at if plan else None,
                evidence_sequences=tuple(row.input_sequence for row in readings if row is not None),
            )
        self._save_observation(
            session,
            trial,
            state,
            cut,
            "PAPER_OPENING_CHECK",
            plan.reason if plan else "NO_OPENING_STOP",
            sequences=[row.input_sequence for row in readings if row is not None],
            plan=plan,
        )
        return True

    def _monitor(
        self, session: Session, trial: LiveTrialSession, state: Model2Checkpoint, cut: InputEnvelope
    ) -> tuple[ExitPlan | None, list[int], dict[str, Any]]:

        position, inputs = state.account.position, self.entry_inputs
        assert position is not None and inputs is not None and cut.source_at is not None
        end = exchange_time(cut.source_at)
        keys = [leg.contract.contract_id for leg in position.selection.legs]
        option_keys = tuple(keys)
        keys.extend((inputs.spot_key, inputs.vix_key))
        observations = session.scalars(
            select(LiveInputEvent)
            .where(
                LiveInputEvent.stream_id == cut.stream_id,
                LiveInputEvent.connection_generation == cut.connection_generation,
                LiveInputEvent.kind == InputKind.BAR_FINAL,
                LiveInputEvent.origin == InputOrigin.REST_HISTORY,
                LiveInputEvent.instrument_key.in_(keys),
                LiveInputEvent.source_at >= end - 7 * BAR_INTERVAL,
                LiveInputEvent.source_at <= end,
                LiveInputEvent.sequence <= cut.sequence,
            )
            .order_by(LiveInputEvent.sequence)
        )
        bars = {(item.instrument_key, item.source_at): item for item in observations}
        values = [bars.get((key, end)) for key in option_keys]
        priced = [item for item in values if item and item.payload.get("volume", 0) > 0]
        debit = None
        if len(priced) == 4:
            debit = sum(
                (
                    Decimal(item.payload["close"]) * (1 if leg.entry_side.value == "SELL" else -1)
                    for item, leg in zip(priced, position.selection.legs, strict=True)
                ),
                Decimal(0),
            )

        def vix_at(wanted: datetime) -> LiveInputEvent | None:
            for slot in (wanted, wanted - BAR_INTERVAL, wanted + BAR_INTERVAL):
                if slot <= end and slot.date() == end.date() and slot.time() >= time(9, 20):
                    if item := bars.get((inputs.vix_key, slot)):
                        return item
            return None

        current, previous = vix_at(end), vix_at(end - 6 * BAR_INTERVAL)
        spot = bars.get((inputs.spot_key, end))
        priced.extend(item for item in (spot, previous, current) if item is not None)
        evidence = [item.sequence for item in priced]
        vix_gap = (end - 6 * BAR_INTERVAL).time() >= time(9, 20) and (
            current is None or previous is None
        )
        spike = bool(
            current
            and previous
            and Decimal(current.payload["close"])
            >= Decimal(previous.payload["close"]) * Decimal("1.15")
        )
        missing = debit is None or spot is None or (inputs.vix_key, end) not in bars
        last = session.scalar(
            select(LiveDecision)
            .where(
                LiveDecision.session_id == trial.id,
                LiveDecision.decision_type == "PAPER_MONITOR",
            )
            .order_by(LiveDecision.source_sequence.desc())
            .limit(1)
        )
        prior_missing = (
            last.outputs.get("consecutive_missing", 0)
            if last and last.outputs.get("slot_end") == (end - BAR_INTERVAL).isoformat()
            else 0
        )
        missing_count = prior_missing + 1 if missing else 0
        reason = decide_exit(
            position,
            cut,
            liquidation_debit_points=debit,
            emergency=spike or missing_count > 2,
        )
        existing = state.exit_plan
        chosen = choose_exit_reason(
            tuple(item for item in (existing.reason if existing else None, reason) if item)
        )
        plan = existing
        if chosen and (existing is None or chosen != existing.reason):
            plan = ExitPlan(
                cut.available_at,
                chosen,
                original_reason=(existing.original_reason or existing.reason) if existing else None,
                original_at=(existing.original_at or existing.planned_at) if existing else None,
                evidence_sequences=tuple(evidence),
            )
        return (
            plan,
            evidence,
            {
                "slot_end": end.isoformat(),
                "liquidation_debit_points": str(debit) if debit is not None else None,
                "consecutive_missing": missing_count,
                "vix_gap": vix_gap,
                "vix_spike": spike,
            },
        )

    def _save_observation(
        self,
        session: Session,
        trial: LiveTrialSession,
        state: Model2Checkpoint,
        cut: InputEnvelope,
        kind: str,
        reason: str,
        *,
        sequences: list[int],
        plan: ExitPlan | None = None,
        outputs: dict[str, Any] | None = None,
    ) -> None:
        commit_transition(
            session,
            owner=self.lease.owner,
            fence=self.lease.fence,
            session_id=trial.id,
            stream_id=self.lease.stream,
            expected_revision=trial.revision,
            expected_cursor=trial.cursor,
            new_cursor=cut.sequence,
            checkpoint=Model2Checkpoint(state.account, None, exit_plan=plan).snapshot(),
            checkpoint_version=CHECKPOINT_VERSION,
            decisions=[
                LiveDecision(
                    session_id=trial.id,
                    stream_id=self.lease.stream,
                    source_sequence=cut.sequence,
                    ordinal=0,
                    decision_type=kind,
                    reason_codes=[reason],
                    input_references={"cut": cut.sequence},
                    feature_references={"bars": sequences},
                    outputs=outputs or {},
                    code_digest=trial.definition["algorithm"]["artifact_digest"],
                    origin="FORWARD",
                )
            ],
        )

    def _evaluate_entry(
        self, session: Session, trial: LiveTrialSession, state: Model2Checkpoint, cut: InputEnvelope
    ) -> bool:
        inputs = self.entry_inputs
        cycle = state.account.risk.current_cycle
        if (
            inputs is None
            or not self._entry_enabled(trial)
            or cycle is None
            or cycle.classification != "READY"
            or not state.account.risk.current_cycle_allowed
            or state.account.position is not None
            or state.pending is not None
        ):
            return False
        keys = (inputs.spot_key, inputs.vix_key)
        bar_end = datetime.combine(cycle.entry_session, time(15, 20), EXCHANGE_ZONE)
        timer_trigger = (
            cut.kind == InputKind.TIMER
            and cut.origin == InputOrigin.SYSTEM
            and cut.payload.get("purpose") == "ENTRY"
        )
        bar_trigger = (
            cut.kind == InputKind.BAR_FINAL
            and cut.origin == InputOrigin.REST_HISTORY
            and cut.source_at == bar_end
            and cut.instrument_key in keys
        )
        deadline = entry_window_deadline(cycle, cut.available_at)
        if deadline is None or not (timer_trigger or bar_trigger):
            return False
        last_gap = (
            select(func.coalesce(func.max(LiveInputEvent.sequence), 0))
            .where(
                LiveInputEvent.stream_id == cut.stream_id,
                LiveInputEvent.runtime_epoch == cut.runtime_epoch,
                LiveInputEvent.sequence <= cut.sequence,
                LiveInputEvent.kind == InputKind.GAP,
            )
            .correlate(None)
            .scalar_subquery()
        )
        bars = select(LiveInputEvent).where(
            LiveInputEvent.stream_id == cut.stream_id,
            LiveInputEvent.runtime_epoch == cut.runtime_epoch,
            LiveInputEvent.connection_generation == cut.connection_generation,
            LiveInputEvent.sequence > last_gap,
            LiveInputEvent.sequence <= cut.sequence,
            LiveInputEvent.available_at <= cut.available_at,
            LiveInputEvent.kind == InputKind.BAR_FINAL,
            LiveInputEvent.origin == InputOrigin.REST_HISTORY,
            LiveInputEvent.source_at == bar_end,
        )
        spot, vix = (
            session.scalar(
                bars.where(LiveInputEvent.instrument_key == key)
                .order_by(LiveInputEvent.sequence.desc())
                .limit(1)
            )
            for key in keys
        )
        if (
            spot is None
            or vix is None
            or any(not self._matching_quality(row.quality) for row in (spot, vix))
        ):
            return False
        signal = select_entry(
            cycle,
            cut,
            spot=as_envelope(spot),
            vix=as_envelope(vix),
            spot_key=inputs.spot_key,
            vix_key=inputs.vix_key,
            contracts=inputs.contracts,
        )
        if signal.decision.selection is None:
            if self.provisional:
                self._save_observation(
                    session,
                    trial,
                    state,
                    cut,
                    "PAPER_ENTRY_SKIPPED",
                    signal.decision.reason or "NO_SELECTION",
                    sequences=list(signal.bar_sequences),
                )
                return True
            return False
        if session.scalar(
            text("""
                SELECT EXISTS (
                    SELECT 1 FROM paper_intents
                    WHERE session_id=:trial AND action='ENTRY' AND expires_at=:deadline
                )
            """),
            {"trial": trial.id, "deadline": deadline},
        ):
            return False
        self._stage(session, trial, state, cut, signal, inputs.quote_age, deadline)
        return True

    @staticmethod
    def _restore(session: Session, trial: LiveTrialSession) -> Model2Checkpoint:
        if trial.checkpoint_hash != canonical_hash(trial.checkpoint):
            raise LiveDomainError("Model 2 checkpoint identity cannot be verified")

        def observation_at(sequence: int) -> InputEnvelope:
            row = session.get(LiveInputEvent, sequence)
            if row is None:
                raise LiveDomainError("Model 2 checkpoint input is unavailable")
            return as_envelope(row)

        return Model2Checkpoint.restore(trial.checkpoint, observation_at, cursor=trial.cursor)
