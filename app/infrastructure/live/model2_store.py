"""Fenced Model 2 fill and checkpoint persistence in the existing paper ledger."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid5

from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from app.application.live.model2_checkpoint import (
    CHECKPOINT_VERSION,
    Model2Checkpoint,
    PendingModel2Intent,
)
from app.application.live.model2_execution import (
    EXIT_ALERT_DELAY,
    AttemptResult,
    ExitPlan,
    PaperAttempt,
)
from app.application.live.model2_paper import paper_legs
from app.application.live.model2_signals import EntrySignal
from app.application.live.ownership import RuntimeLease
from app.db.models.algorithms import AlgorithmVersion
from app.db.models.live import LiveDecision, LiveInputEvent, LiveQualityInterval, LiveTrialSession
from app.db.repositories.live import commit_transition
from app.domain.live.algorithm import IntentAction
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.model2_basket import BasketLeg, qualify_book
from app.domain.live.paper import Fill, Intent, Leg, Side
from app.domain.live.quality import session_is_open
from app.domain.live.quotes import QuoteField, QuotePatch, QuoteView
from app.domain.live.values import canonical_hash, canonical_json
from app.domain.model2.execution import ALGORITHM_CODE_VERSION, ALGORITHM_KEY
from app.infrastructure.live.input_store import as_envelope
from app.infrastructure.live.paper_store import cancel_outstanding, persist_paper_fill

SIMULATOR_VERSION = "stockbot.model2-paper.v1"


def _require_model2_trial(session: Session, trial: LiveTrialSession, cut: InputEnvelope) -> str:
    version = session.get(AlgorithmVersion, trial.algorithm_version_id)
    digest = trial.definition.get("algorithm", {}).get("artifact_digest")
    policy = trial.definition.get("policies", {}).get("PAPER", {})
    if (
        version is None
        or version.algorithm_key != ALGORITHM_KEY
        or version.code_version != ALGORITHM_CODE_VERSION
        or trial.mode != "PAPER"
        or trial.paper_policy_id is None
        or trial.current_stream_id != cut.stream_id
        or policy.get("fixture_only") is not ("FIXTURE_ONLY" in cut.quality)
        or not isinstance(digest, str)
        or len(digest) != 64
    ):
        raise LiveDomainError("Model 2 persistence requires a pinned paper trial")
    return digest


def _require_committed_cut(
    session: Session, lease: RuntimeLease, trial: LiveTrialSession, cut: InputEnvelope
) -> None:
    committed = session.get(LiveInputEvent, cut.sequence)
    if (
        committed is None
        or as_envelope(committed) != cut
        or cut.stream_id != lease.stream
        or cut.runtime_epoch != lease.epoch
        or cut.sequence <= trial.cursor
    ):
        raise LiveDomainError("Model 2 requires an advancing committed input")


def stage_model2_intent(
    session: Session,
    *,
    lease: RuntimeLease,
    trial: LiveTrialSession,
    state: Model2Checkpoint,
    intent: PendingModel2Intent,
) -> None:
    cut, signal = intent.source, intent.signal
    if isinstance(signal, ExitPlan):
        # The shared ledger requires a timestamp even for an intent with no deadline.
        intent = replace(intent, expires_at=datetime.max.replace(tzinfo=UTC))
    digest = _require_model2_trial(session, trial, cut)
    if (
        "FIXTURE_ONLY" not in cut.quality
        and trial.definition["policies"]["PAPER"]["body"].get("model2_provisional") is not True
    ):
        raise LiveDomainError("A provider intent requires the provisional Model 2 policy")
    _require_committed_cut(session, lease, trial, cut)
    if (
        state.attempt is not None
        or state.pending is not None
        or intent.expires_at.utcoffset() is None
        or cut.connection_generation < 1
        or not (intent.expires_at > cut.available_at and intent.quote_age.total_seconds() > 0)
    ):
        raise LiveDomainError(
            "Model 2 staging requires an idle checkpoint and a valid intent window"
        )
    closing = isinstance(signal, ExitPlan)
    held = state.account.position
    if isinstance(signal, EntrySignal):
        selection = signal.decision.selection
        if (
            held is not None
            or selection is None
            or signal.cut != cut
            or len(set(signal.bar_sequences)) != 2
        ):
            raise LiveDomainError("Model 2 staging requires a qualified entry signal")
        bars = session.scalars(
            select(LiveInputEvent).where(
                LiveInputEvent.sequence.in_(signal.bar_sequences),
                LiveInputEvent.sequence <= cut.sequence,
                LiveInputEvent.stream_id == lease.stream,
                LiveInputEvent.runtime_epoch == lease.epoch,
                LiveInputEvent.connection_generation == cut.connection_generation,
                LiveInputEvent.kind == InputKind.BAR_FINAL,
                LiveInputEvent.origin == InputOrigin.REST_HISTORY,
                LiveInputEvent.available_at <= cut.available_at,
            )
        ).all()
        if len(bars) != 2 or any(
            ("FIXTURE_ONLY" in bar.quality) != ("FIXTURE_ONLY" in cut.quality) for bar in bars
        ):
            raise LiveDomainError("Model 2 staging requires both committed entry bars")
        position_id = uuid5(intent.id, "position")
    else:
        if held is None or signal.planned_at > cut.available_at:
            raise LiveDomainError(
                "Model 2 staging requires an open position and an available exit plan"
            )
        selection = held.selection
        stored_position = session.execute(
            text("""
            SELECT id FROM paper_positions WHERE session_id=:trial AND status='OPEN'
        """),
            {"trial": trial.id},
        ).scalar_one_or_none()
        if not isinstance(stored_position, UUID):
            raise LiveDomainError("Model 2 exit has no matching stored open position")
        position_id = stored_position
    legs = [
        {"key": leg.key, "side": leg.side.value, "units": leg.units}
        for leg in paper_legs(selection, closing=closing)
    ]
    manifest_keys = {item["provider_key"] for item in trial.definition["instruments"]}
    if not {leg["key"] for leg in legs} <= manifest_keys:
        raise LiveDomainError("Model 2 staging requires legs in the pinned manifest")
    action = IntentAction.EXIT if closing else IntentAction.ENTRY
    decision = LiveDecision(
        session_id=trial.id,
        stream_id=lease.stream,
        source_sequence=cut.sequence,
        ordinal=0,
        decision_type="PAPER_INTENT_STAGED",
        reason_codes=[] if isinstance(signal, EntrySignal) else [signal.reason],
        input_references={"signal": cut.sequence},
        feature_references={"bars": list(signal.bar_sequences)}
        if isinstance(signal, EntrySignal)
        else {"trigger_evidence": list(signal.evidence_sequences)},
        outputs={
            "intent_id": str(intent.id),
            "action": action.value,
            "fixture_only": "FIXTURE_ONLY" in cut.quality,
        }
        | (
            {
                "planned_exit_at": signal.planned_at.isoformat(),
                "original_reason": signal.original_reason,
                "original_at": signal.original_at.isoformat() if signal.original_at else None,
            }
            if isinstance(signal, ExitPlan)
            else {}
        ),
        code_digest=digest,
        origin="FORWARD",
    )
    commit_transition(
        session,
        owner=lease.owner,
        fence=lease.fence,
        session_id=trial.id,
        stream_id=lease.stream,
        expected_revision=trial.revision,
        expected_cursor=trial.cursor,
        new_cursor=cut.sequence,
        checkpoint=Model2Checkpoint(state.account, None, intent).snapshot(),
        checkpoint_version=CHECKPOINT_VERSION,
        decisions=[decision],
    )
    session.execute(
        text("""
        INSERT INTO paper_intents (session_id,id,decision_id,policy_id,position_id,action,state,
            stream_id,expires_at,legs,legs_hash)
        VALUES (:trial,:id,:decision,:policy,:position,:action,'PENDING_ACTIVATION',:stream,
            :expires,CAST(:legs AS jsonb),:legs_hash)
    """),
        {
            "trial": trial.id,
            "id": intent.id,
            "decision": decision.id,
            "policy": trial.paper_policy_id,
            "position": position_id,
            "action": action.value,
            "stream": lease.stream,
            "expires": intent.expires_at,
            "legs": canonical_json(legs).decode(),
            "legs_hash": canonical_hash(legs),
        },
    )


def resolve_model2_activation(
    session: Session,
    *,
    lease: RuntimeLease,
    trial: LiveTrialSession,
    state: Model2Checkpoint,
    cut: InputEnvelope,
) -> None:
    _require_model2_trial(session, trial, cut)
    _require_committed_cut(session, lease, trial, cut)
    intent = state.pending
    if intent is None:
        raise LiveDomainError("Model 2 has no saved intent to activate")
    attempt = None
    if cut.kind == InputKind.GAP:
        status, reason = "CANCELLED", "ACTIVATION_INTERRUPTED"
    else:
        if (
            cut.origin != InputOrigin.SYSTEM
            or cut.system_event_key != f"intent-activation:{intent.id}"
            or cut.payload.get("intent_id") != str(intent.id)
            or cut.available_at < intent.source.available_at
        ):
            raise LiveDomainError("Model 2 activation does not match its saved intent")
        interrupted = session.scalar(
            select(LiveInputEvent.sequence)
            .where(
                LiveInputEvent.stream_id == lease.stream,
                LiveInputEvent.runtime_epoch == lease.epoch,
                LiveInputEvent.sequence > intent.source.sequence,
                LiveInputEvent.sequence < cut.sequence,
                or_(
                    LiveInputEvent.kind == InputKind.GAP,
                    LiveInputEvent.origin.in_(
                        (InputOrigin.WS_UPDATE, InputOrigin.WS_INITIAL_SNAPSHOT)
                    )
                    & (LiveInputEvent.connection_generation != intent.source.connection_generation),
                ),
            )
            .limit(1)
        )
        if (
            interrupted is not None
            or cut.connection_generation != intent.source.connection_generation
        ):
            status, reason = "CANCELLED", "ACTIVATION_INTERRUPTED"
        elif isinstance(intent.signal, EntrySignal) and cut.available_at >= intent.expires_at:
            status, reason = "EXPIRED", "ACTIVATION_WINDOW_ELAPSED"
        else:
            status, reason = "ACTIVE", None
            signal = intent.signal
            attempt = (
                PaperAttempt.entry(signal, cut, intent.quote_age, intent.expires_at)
                if isinstance(signal, EntrySignal)
                else PaperAttempt.exit(state.account, signal, cut, intent.quote_age)
            )
    commit_transition(
        session,
        owner=lease.owner,
        fence=lease.fence,
        session_id=trial.id,
        stream_id=lease.stream,
        expected_revision=trial.revision,
        expected_cursor=trial.cursor,
        new_cursor=cut.sequence,
        checkpoint=Model2Checkpoint(state.account, attempt).snapshot(),
        checkpoint_version=CHECKPOINT_VERSION,
        decisions=[],
    )
    changed = session.execute(
        text("""
        UPDATE paper_intents SET state=:state,reason=:reason,activation_sequence=:activation
        WHERE session_id=:trial AND id=:id AND stream_id=:stream AND policy_id=:policy
          AND expires_at=:expires AND state='PENDING_ACTIVATION' RETURNING id
    """),
        {
            "state": status,
            "reason": reason,
            "activation": cut.sequence if attempt else None,
            "trial": trial.id,
            "id": intent.id,
            "stream": lease.stream,
            "policy": trial.paper_policy_id,
            "expires": intent.expires_at,
        },
    ).scalar_one_or_none()
    if changed is None:
        raise LiveDomainError("The saved Model 2 intent could not be resolved")


def pause_model2_on_gap(
    session: Session,
    *,
    lease: RuntimeLease,
    trial: LiveTrialSession,
    state: Model2Checkpoint,
    cut: InputEnvelope,
) -> None:
    """Pause at a committed gap while retaining the position and account state."""
    if cut.kind != InputKind.GAP:
        raise LiveDomainError("Model 2 gap pause requires a gap input")
    _pause_model2(
        session, lease=lease, trial=trial, state=state, cut=cut, reason="MODEL2_CAPTURE_GAP"
    )
    session.add(
        LiveQualityInterval(
            session_id=trial.id,
            stream_id=lease.stream,
            start_sequence=cut.sequence,
            started_at=cut.available_at,
            cause="MODEL2_CAPTURE_GAP",
            continuity_impact="CAPTURE_INTERRUPTED",
        )
    )


def mark_model2_expiry_unresolved(
    session: Session,
    *,
    lease: RuntimeLease,
    trial: LiveTrialSession,
    state: Model2Checkpoint,
    cut: InputEnvelope,
) -> None:
    """Record the absence of a settlement without synthesizing a fill or cash movement."""
    if state.account.position is None:
        raise LiveDomainError("There is no Model 2 position to mark unresolved")
    _pause_model2(
        session,
        lease=lease,
        trial=trial,
        state=state,
        cut=cut,
        reason="MODEL2_SETTLEMENT_UNAVAILABLE",
    )
    position = session.execute(
        text("""
            UPDATE paper_positions SET status='UNRESOLVED'
            WHERE session_id=:trial AND status='OPEN' RETURNING id
        """),
        {"trial": trial.id},
    ).scalar_one_or_none()
    if position is None:
        raise LiveDomainError("Model 2 expiry has no matching stored position")


def _pause_model2(
    session: Session,
    *,
    lease: RuntimeLease,
    trial: LiveTrialSession,
    state: Model2Checkpoint,
    cut: InputEnvelope,
    reason: str,
) -> None:
    _require_model2_trial(session, trial, cut)
    _require_committed_cut(session, lease, trial, cut)
    paused = commit_transition(
        session,
        owner=lease.owner,
        fence=lease.fence,
        session_id=trial.id,
        stream_id=lease.stream,
        expected_revision=trial.revision,
        expected_cursor=trial.cursor,
        new_cursor=cut.sequence,
        checkpoint=Model2Checkpoint(state.account, None).snapshot(),
        checkpoint_version=CHECKPOINT_VERSION,
        decisions=[],
    )
    cancel_outstanding(session, trial.id, reason)
    paused.revision += 1
    paused.state = "PAUSED"
    paused.reason = reason


def finish_model2_cycle(
    session: Session,
    *,
    lease: RuntimeLease,
    trial: LiveTrialSession,
    state: Model2Checkpoint,
    cut: InputEnvelope,
) -> None:
    digest = _require_model2_trial(session, trial, cut)
    _require_committed_cut(session, lease, trial, cut)
    finished = commit_transition(
        session,
        owner=lease.owner,
        fence=lease.fence,
        session_id=trial.id,
        stream_id=lease.stream,
        expected_revision=trial.revision,
        expected_cursor=trial.cursor,
        new_cursor=cut.sequence,
        checkpoint=Model2Checkpoint(state.account, None).snapshot(),
        checkpoint_version=CHECKPOINT_VERSION,
        decisions=[
            LiveDecision(
                session_id=trial.id,
                stream_id=lease.stream,
                source_sequence=cut.sequence,
                ordinal=0,
                decision_type="PAPER_CYCLE_ENDED",
                reason_codes=[],
                input_references={},
                feature_references={},
                outputs={},
                code_digest=digest,
                origin="FORWARD",
            )
        ],
    )
    cancel_outstanding(session, trial.id, "PINNED_CYCLE_ENDED")
    finished.state, finished.reason = "STOPPING", "PINNED_CYCLE_ENDED"
    finished.revision += 1
    session.flush()
    finished.state = "STOPPED"
    finished.ended_at = cut.available_at
    finished.revision += 1


def model2_books(
    session: Session,
    cut: InputEnvelope,
    legs: tuple[BasketLeg, ...],
    *,
    market_window: tuple[datetime, datetime] | None,
    segment: str,
) -> tuple[dict[str, QuoteView], InputEnvelope | None, int]:
    inputs = select(LiveInputEvent).where(
        LiveInputEvent.stream_id == cut.stream_id,
        LiveInputEvent.runtime_epoch == cut.runtime_epoch,
        LiveInputEvent.connection_generation == cut.connection_generation,
        LiveInputEvent.sequence <= cut.sequence,
        LiveInputEvent.available_at <= cut.available_at,
    )
    gap = session.scalar(
        inputs.where(LiveInputEvent.kind == InputKind.GAP)
        .order_by(LiveInputEvent.sequence.desc())
        .limit(1)
    )
    after_gap = inputs.where(LiveInputEvent.sequence > (gap.sequence if gap else 0))
    status = session.scalar(
        after_gap.where(
            LiveInputEvent.kind == InputKind.MARKET_STATUS,
            LiveInputEvent.origin == InputOrigin.WS_UPDATE,
            LiveInputEvent.payload["segment_status"][segment].astext.is_not(None),
        )
        .order_by(LiveInputEvent.sequence.desc())
        .limit(1)
    )
    last_update = session.scalar(
        after_gap.where(
            LiveInputEvent.kind == InputKind.QUOTE_PATCH,
            LiveInputEvent.origin == InputOrigin.WS_UPDATE,
            LiveInputEvent.instrument_key.is_not(None),
        )
        .order_by(LiveInputEvent.sequence.desc())
        .limit(1)
    )
    session_ready = last_update is not None and session_is_open(
        cut.available_at,
        exchange_open=status is not None
        and status.payload["segment_status"][segment] == "NORMAL_OPEN",
        qualified_window=market_window,
    )
    books: dict[str, QuoteView] = {}
    if session_ready:
        for leg in legs:
            row = session.scalar(
                after_gap.where(
                    LiveInputEvent.kind == InputKind.QUOTE_PATCH,
                    LiveInputEvent.instrument_key == leg.key,
                    text(
                        "(payload -> 'fields') ?| ARRAY['bid_price','ask_price','bid_units','ask_units']"
                    ),
                )
                .order_by(LiveInputEvent.sequence.desc())
                .limit(1)
            )
            if row is None:
                continue
            fields = row.payload["fields"]
            values = {
                field: Decimal(fields[field])
                if field in {QuoteField.BID_PRICE, QuoteField.ASK_PRICE}
                and fields.get(field) is not None
                else fields.get(field)
                for field in (
                    QuoteField.BID_PRICE,
                    QuoteField.ASK_PRICE,
                    QuoteField.BID_UNITS,
                    QuoteField.ASK_UNITS,
                )
            }
            books[leg.key] = QuoteView(leg.key).apply(
                QuotePatch(leg.key, row.received_at, InputOrigin(row.origin), values), row.sequence
            )

    return (
        books,
        as_envelope(last_update) if session_ready and last_update is not None else None,
        gap.sequence if gap else 0,
    )


def advance_model2_intent(
    session: Session,
    *,
    lease: RuntimeLease,
    trial: LiveTrialSession,
    intent_id: UUID,
    cut: InputEnvelope,
    market_window: tuple[datetime, datetime] | None,
    segment: str,
) -> AttemptResult:
    """Evaluate one committed input and stage the fill and checkpoint in one transaction."""
    code_digest = _require_model2_trial(session, trial, cut)
    _require_committed_cut(session, lease, trial, cut)
    if trial.checkpoint_version != CHECKPOINT_VERSION or trial.checkpoint_hash != canonical_hash(
        trial.checkpoint
    ):
        raise LiveDomainError("Model 2 checkpoint identity cannot be verified")

    def observation_at(sequence: int) -> InputEnvelope:
        row = session.get(LiveInputEvent, sequence)
        if row is None:
            raise LiveDomainError("Model 2 checkpoint input is unavailable")
        return as_envelope(row)

    state = Model2Checkpoint.restore(trial.checkpoint, observation_at, cursor=trial.cursor)
    account, attempt = state.account, state.attempt
    if attempt is None or attempt.basket.activation.payload.get("intent_id") != str(intent_id):
        raise LiveDomainError("Model 2 checkpoint has no matching active intent")

    books, last_update, gap_sequence = model2_books(
        session, cut, attempt.basket.legs, market_window=market_window, segment=segment
    )
    result = attempt.advance(
        account,
        cut,
        books,
        last_update or cut,
        session_ready=last_update is not None and gap_sequence < attempt.basket.activation.sequence,
    )
    if result.outcome in {"PAPER_OPENED", "PAPER_CLOSED"}:
        commit_model2_fill(
            session,
            lease=lease,
            trial=trial,
            intent_id=intent_id,
            result=result,
        )
    else:
        decisions = []
        if result.outcome is not None:
            wings = [leg for leg in attempt.basket.legs if leg.side == Side.BUY]
            decisions.append(
                LiveDecision(
                    session_id=trial.id,
                    stream_id=lease.stream,
                    source_sequence=cut.sequence,
                    ordinal=0,
                    decision_type="PAPER_ATTEMPT_ENDED",
                    reason_codes=[result.outcome],
                    input_references={"activation": attempt.basket.activation.sequence},
                    feature_references={},
                    outputs={
                        "intent_id": str(intent_id),
                        "action": "EXIT" if attempt.exit_plan else "ENTRY",
                        "wings_observed": bool(
                            not attempt.exit_plan
                            and all(
                                qualify_book(
                                    leg, books.get(leg.key), cut, attempt.basket.max_quote_age
                                )
                                is not None
                                for leg in wings
                            )
                        ),
                    },
                    code_digest=code_digest,
                    origin="FORWARD",
                )
            )
        alert_after = attempt.exit_alert_after
        if alert_after is not None and cut.available_at > alert_after:
            if result.attempt is not None:
                result = replace(result, attempt=replace(result.attempt, exit_alerted=True))
            decisions.append(
                LiveDecision(
                    session_id=trial.id,
                    stream_id=lease.stream,
                    source_sequence=cut.sequence,
                    ordinal=len(decisions),
                    decision_type="PAPER_EXIT_DELAY_ALERT",
                    reason_codes=["EXIT_DELAY_EXCEEDED"],
                    input_references={"activation": attempt.basket.activation.sequence},
                    feature_references={},
                    outputs={
                        "intent_id": str(intent_id),
                        "alert_after": alert_after.isoformat(),
                        "observed_at": cut.available_at.isoformat(),
                    },
                    code_digest=code_digest,
                    origin="FORWARD",
                )
            )
        commit_transition(
            session,
            owner=lease.owner,
            fence=lease.fence,
            session_id=trial.id,
            stream_id=lease.stream,
            expected_revision=trial.revision,
            expected_cursor=trial.cursor,
            new_cursor=cut.sequence,
            checkpoint=Model2Checkpoint(
                result.account,
                result.attempt,
                exit_plan=attempt.exit_plan if result.outcome == "INTENT_INTERRUPTED" else None,
            ).snapshot(),
            checkpoint_version=CHECKPOINT_VERSION,
            decisions=decisions,
        )
        if result.outcome is not None:
            changed = session.execute(
                text("""
                UPDATE paper_intents SET state=:state,reason=:reason
                WHERE session_id=:sid AND id=:intent AND stream_id=:stream
                  AND state='ACTIVE' AND activation_sequence=:activation RETURNING id
                """),
                {
                    "sid": trial.id,
                    "intent": intent_id,
                    "stream": lease.stream,
                    "state": (
                        "CANCELLED"
                        if result.outcome == "INTENT_INTERRUPTED"
                        else "EXPIRED"
                        if result.outcome in {"SKIP_LEGS", "SKIP_WINDOW", "ENTRY_RETRY_PENDING"}
                        else "REJECTED"
                    ),
                    "reason": result.outcome,
                    "activation": attempt.basket.activation.sequence,
                },
            ).scalar_one_or_none()
            if changed is None:
                raise LiveDomainError("Model 2 attempt outcome requires the active paper intent")
    return result


def commit_model2_fill(
    session: Session,
    *,
    lease: RuntimeLease,
    trial: LiveTrialSession,
    intent_id: UUID,
    result: AttemptResult,
) -> LiveTrialSession:
    """Commit a priced entry or exit with its journal evidence and new checkpoint."""
    closed = result.closed
    position = result.account.position
    if result.outcome == "PAPER_OPENED" and result.attempt is None and position and not closed:
        fill = position.entry
        action = IntentAction.ENTRY
        fee = Decimal(0)  # The round-trip charge is booked once at close.
        gross = net = None
        outputs: dict[str, Any] = {
            "maximum_loss": position.budget.maximum_loss,
            "assumed_margin": position.budget.assumed_margin,
            "entry_credit_points": fill.cash_flow() / position.selection.quantity,
        }
    elif result.outcome == "PAPER_CLOSED" and result.attempt is None and not position and closed:
        fill = closed.exit
        action = IntentAction.EXIT
        fee = closed.fees
        gross, net = closed.net_pnl + fee, closed.net_pnl
        exit_delay = fill.at - closed.planned_exit_at
        outputs = {
            "planned_exit_at": closed.planned_exit_at,
            "exit_reason": closed.exit_reason,
            "exit_debit_points": -fill.cash_flow() / closed.position.selection.quantity,
            "exit_delay_seconds": Decimal(exit_delay // timedelta(microseconds=1)).scaleb(-6),
            "exit_within_one_minute": exit_delay <= timedelta(minutes=1),
            "exit_delay_incident": exit_delay > EXIT_ALERT_DELAY,
            "comparison_net_pnl": closed.comparison_net_pnl,
            "realized_net": net,
        }
    else:
        raise LiveDomainError("Model 2 fill persistence requires a completed basket")

    cut = fill.recheck.cut
    activation = fill.initial.basket.activation
    code_digest = _require_model2_trial(session, trial, cut)
    if (
        trial.starting_capital != result.account.risk.starting_capital
        or cut.stream_id != lease.stream
        or cut.runtime_epoch != lease.epoch
        or activation.payload.get("intent_id") != str(intent_id)
        or activation.system_event_key != f"intent-activation:{intent_id}"
    ):
        raise LiveDomainError("Model 2 fill does not match its trial or committed activation")

    observations = {
        reading.input_sequence for row in fill.legs for reading in (row.initial, row.recheck)
    }
    records = {
        row.sequence: as_envelope(row)
        for row in session.scalars(
            select(LiveInputEvent).where(
                LiveInputEvent.stream_id == lease.stream,
                LiveInputEvent.runtime_epoch == lease.epoch,
                LiveInputEvent.connection_generation == cut.connection_generation,
                LiveInputEvent.sequence.in_(
                    observations | {activation.sequence, fill.initial.cut.sequence, cut.sequence}
                ),
            )
        )
    }
    if any(records.get(row.sequence) != row for row in (activation, fill.initial.cut, cut)):
        raise LiveDomainError("Model 2 fill requires committed journal cuts")

    evidence = []
    fills = []
    for row in fill.legs:
        side = Side(row.leg.side.value)
        field = "ask_price" if side == Side.BUY else "bid_price"
        for reading, check in ((row.initial, fill.initial), (row.recheck, fill.recheck)):
            observed = records.get(reading.input_sequence)
            if (
                observed is None
                or observed.instrument_key != row.leg.key
                or observed.origin != InputOrigin.WS_UPDATE
                or observed.sequence > check.cut.sequence
                or observed.available_at > check.cut.available_at
                or observed.received_at != reading.received_at
                or str(observed.payload.get("fields", {}).get(field)) != str(reading.price)
            ):
                raise LiveDomainError("Model 2 fill book evidence does not match the journal")
        initial_worse = (
            row.initial.price >= row.recheck.price
            if side == Side.BUY
            else row.initial.price <= row.recheck.price
        )
        source = row.initial if initial_worse else row.recheck
        fills.append(
            Fill(
                Leg(row.leg.key, side, row.leg.units),
                row.price,
                source.input_sequence,
                source.received_at,
            )
        )
        evidence.append(
            {
                "instrument_key": row.leg.key,
                "initial_sequence": row.initial.input_sequence,
                "recheck_sequence": row.recheck.input_sequence,
                "main_price": row.price,
                "comparison_price": row.comparison_price,
            }
        )

    pending = (
        session.execute(
            text("""
        SELECT i.position_id, i.activation_sequence, i.expires_at, i.legs, d.source_sequence
        FROM paper_intents i
        JOIN live_decisions d ON (i.session_id, i.decision_id) = (d.session_id, d.id)
        WHERE i.session_id=:sid AND i.id=:intent AND i.policy_id=:policy
          AND i.stream_id=:stream AND i.state='ACTIVE' AND i.action=:action
        """),
            {
                "sid": trial.id,
                "intent": intent_id,
                "policy": trial.paper_policy_id,
                "stream": cut.stream_id,
                "action": action.value,
            },
        )
        .mappings()
        .one_or_none()
    )
    legs = tuple(item.leg for item in fills)
    if (
        pending is None
        or pending["activation_sequence"] != activation.sequence
        or pending["source_sequence"] >= activation.sequence
        or (action == IntentAction.ENTRY and pending["expires_at"] <= cut.available_at)
        or pending["legs"]
        != [{"key": leg.key, "side": leg.side, "units": leg.units} for leg in legs]
    ):
        raise LiveDomainError("Model 2 fill does not match an active paper intent")
    intent = Intent(
        intent_id,
        pending["position_id"],
        action,
        legs,
        pending["source_sequence"],
        pending["expires_at"],
    )
    decision = LiveDecision(
        session_id=trial.id,
        stream_id=lease.stream,
        source_sequence=cut.sequence,
        ordinal=0,
        decision_type=result.outcome,
        reason_codes=[closed.exit_reason] if closed else [],
        input_references={
            "activation": activation.sequence,
            "initial_cut": fill.initial.cut.sequence,
            "recheck_cut": cut.sequence,
            "books": sorted(observations),
        },
        feature_references={},
        outputs=json.loads(
            canonical_json(
                outputs
                | {
                    "intent_id": str(intent.id),
                    "position_id": str(intent.position_id),
                    "simulated": True,
                    "quote_clock": "SERVER_RECEIPT",
                    "fills": evidence,
                    "fees": fee,
                }
            )
        ),
        code_digest=code_digest,
        origin="FORWARD",
    )
    updated = commit_transition(
        session,
        owner=lease.owner,
        fence=lease.fence,
        session_id=trial.id,
        stream_id=lease.stream,
        expected_revision=trial.revision,
        expected_cursor=trial.cursor,
        new_cursor=cut.sequence,
        checkpoint=Model2Checkpoint(result.account, result.attempt).snapshot(),
        checkpoint_version=CHECKPOINT_VERSION,
        decisions=[decision],
    )
    persist_paper_fill(
        session,
        updated.id,
        lease.stream,
        intent,
        tuple(fills),
        fee=fee,
        realized_gross=gross,
        realized_net=net,
        filled_at=cut.available_at,
        simulator_version=SIMULATOR_VERSION,
    )
    return updated
