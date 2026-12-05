"""Atomic forward fixture decisions using the existing fenced trial repository."""

import json
from dataclasses import replace
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from app.application.live.algorithms import context_for_fixture_version
from app.application.live.evaluation import Checkpoint, Evaluated, FixtureEvaluation
from app.application.live.ownership import RuntimeLease
from app.db.models.algorithms import AlgorithmVersion
from app.db.models.live import LiveDecision, LiveInputEvent, LiveTrialCommand, LiveTrialSession
from app.db.repositories.live import commit_transition, require_runtime_lease
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.fixture_algorithm import FixtureAlgorithm
from app.domain.live.values import canonical_hash, canonical_json
from app.infrastructure.live.input_store import as_envelope
from app.infrastructure.live.paper_store import PaperStore


def commit_fixture_evaluation(
    session: Session,
    *,
    lease: RuntimeLease,
    trial_id: UUID,
    expected_revision: int,
    prior: Checkpoint,
    event: InputEnvelope,
    result: Evaluated,
    activation_sequence: int | None = None,
) -> LiveTrialSession:
    if (
        "FIXTURE_ONLY" not in event.quality
        or result.checkpoint.sequence != event.sequence
        or result.checkpoint.stream_id != lease.stream
        or result.checkpoint.runtime_epoch != lease.epoch
        or event.stream_id != lease.stream
        or event.runtime_epoch != lease.epoch
    ):
        raise LiveDomainError("Fixture decision does not match the committed stream")
    trial = session.get(LiveTrialSession, trial_id)
    if trial is None or trial.algorithm_version_id != result.parameter_version_id:
        raise LiveDomainError(
            "Fixture decision does not match the trial's locked parameter version"
        )
    version = session.get(AlgorithmVersion, result.parameter_version_id)
    if (
        version is None
        or context_for_fixture_version(version, mode=trial.mode).parameters.digest
        != result.parameter_hash
    ):
        raise LiveDomainError("Fixture decision parameter identity cannot be verified")
    committed = session.get(LiveInputEvent, event.sequence)
    if (
        committed is None
        or committed.stream_id != event.stream_id
        or committed.runtime_epoch != event.runtime_epoch
        or committed.content_hash != event.content_hash
        or "FIXTURE_ONLY" not in committed.quality
    ):
        raise LiveDomainError("Fixture evaluation requires matching committed evidence")
    decisions = []
    if result.transition.reasons or result.transition.intents:
        decisions.append(
            LiveDecision(
                session_id=trial_id,
                stream_id=lease.stream,
                source_sequence=event.sequence,
                ordinal=0,
                decision_type="FIXTURE_EVALUATION",
                reason_codes=list(result.transition.reasons),
                input_references={
                    "trigger": event.sequence,
                    "observations": [row.sequence for row in result.checkpoint.observations],
                },
                feature_references=json.loads(
                    canonical_json(
                        {
                            "versions": FixtureAlgorithm.descriptor.feature_versions,
                            "sources": [
                                bar.input_sequence for bar in result.checkpoint.features.bars
                            ],
                            "values": result.checkpoint.features.values(),
                        }
                    )
                ),
                outputs={
                    "fixture_only": True,
                    "parameter_version": str(result.parameter_version_id),
                    "parameter_hash": result.parameter_hash,
                    "state_before": prior.state.digest,
                    "state_after": result.checkpoint.state.digest,
                    "evidence_hash": result.evidence_hash,
                    "intents": [
                        {
                            "action": item.action,
                            "instrument_key": item.instrument_key,
                            "units": item.units,
                        }
                        for item in result.transition.intents
                    ],
                },
                code_digest=FixtureAlgorithm.descriptor.artifact_digest,
                origin="FORWARD",
            )
        )
    checkpoint = json.loads(result.checkpoint.serialize())
    if activation_sequence is not None:
        checkpoint["fixture_activation_sequence"] = activation_sequence
    return commit_transition(
        session,
        owner=lease.owner,
        fence=lease.fence,
        session_id=trial_id,
        stream_id=lease.stream,
        expected_revision=expected_revision,
        expected_cursor=prior.sequence,
        new_cursor=event.sequence,
        checkpoint=checkpoint,
        checkpoint_version="stockbot.fixture-checkpoint.v1",
        decisions=decisions,
    )


def evaluate_fixture_input(
    factory: sessionmaker[Session], lease: RuntimeLease, event: InputEnvelope
) -> None:
    """Capture callback for explicitly started fixture sessions on the owned stream."""
    if "FIXTURE_ONLY" not in event.quality:
        return
    with factory.begin() as session:
        trials = session.scalars(
            select(LiveTrialSession)
            .join(AlgorithmVersion, LiveTrialSession.algorithm_version_id == AlgorithmVersion.id)
            .where(
                LiveTrialSession.current_stream_id == lease.stream,
                LiveTrialSession.state.in_(("RUNNING", "WARMING")),
                LiveTrialSession.cursor < event.sequence,
                AlgorithmVersion.algorithm_key == FixtureAlgorithm.descriptor.key,
            )
        ).all()
        if not trials:
            return
        require_runtime_lease(session, lease.owner, lease.fence)
        for trial in trials:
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
                continue
            if trial.state == "WARMING":
                if (
                    event.kind != InputKind.QUOTE_PATCH
                    or event.origin != InputOrigin.WS_INITIAL_SNAPSHOT
                    or event.instrument_key != FixtureAlgorithm.descriptor.instruments[0]
                    or session.scalar(
                        select(LiveInputEvent.sequence)
                        .where(
                            LiveInputEvent.stream_id == lease.stream,
                            LiveInputEvent.sequence > trial.cursor,
                            LiveInputEvent.sequence < event.sequence,
                            LiveInputEvent.kind == InputKind.MARKET_STATUS,
                            LiveInputEvent.payload["segment_status"]["FIXTURE"].astext
                            == "NORMAL_OPEN",
                        )
                        .limit(1)
                    )
                    is None
                ):
                    continue
                trial.state = "RUNNING"
                trial.reason = None
                trial.revision += 1
                session.flush()
            version = session.get(AlgorithmVersion, trial.algorithm_version_id)
            if version is None:
                raise LiveDomainError("Fixture version is missing")
            context = context_for_fixture_version(version, mode=trial.mode)
            saved = dict(trial.checkpoint)
            if canonical_hash(saved) != trial.checkpoint_hash:
                raise LiveDomainError("Fixture checkpoint hash mismatch")
            activation = saved.pop("fixture_activation_sequence", trial.cursor)
            evaluator = FixtureEvaluation(
                FixtureAlgorithm.descriptor.identity, context, activation_sequence=activation
            )

            def lookup(sequence: int) -> InputEnvelope:
                row = session.get(LiveInputEvent, sequence)
                if row is None:
                    raise LiveDomainError("Checkpoint journal input is unavailable")
                return as_envelope(row)

            checkpoint = (
                Checkpoint.restore(canonical_json(saved), lookup)
                if saved
                else evaluator.initialize()
            )
            if not saved:
                checkpoint = replace(checkpoint, sequence=trial.cursor)
            paper = PaperStore(session, trial, event) if trial.mode == "PAPER" else None
            held = paper.advance() if paper is not None and not checkpoint.paused else False
            result = evaluator.step(checkpoint, event, open_position=held)
            commit_fixture_evaluation(
                session,
                lease=lease,
                trial_id=trial.id,
                expected_revision=trial.revision,
                prior=checkpoint,
                event=event,
                result=result,
                activation_sequence=activation,
            )
            if paper is not None and result.transition.intents:
                decision_id = session.execute(
                    select(LiveDecision.id).where(
                        LiveDecision.session_id == trial.id,
                        LiveDecision.source_sequence == event.sequence,
                        LiveDecision.ordinal == 0,
                    )
                ).scalar_one()
                for signal in result.transition.intents:
                    paper.stage_intent(decision_id, signal.action)


def verify_saved_replay(session: Session, trial_id: UUID) -> dict[str, object]:
    """Compare the current synthetic stream to saved forward evidence without writing."""
    trial = session.get(LiveTrialSession, trial_id)
    if trial is None or trial.current_stream_id is None:
        raise LiveDomainError("Trial has no committed fixture stream")
    version = session.get(AlgorithmVersion, trial.algorithm_version_id)
    if version is None:
        raise LiveDomainError("Saved fixture version is unavailable")
    context = context_for_fixture_version(version, mode=trial.mode)
    if canonical_hash(trial.checkpoint) != trial.checkpoint_hash:
        raise LiveDomainError("Stored checkpoint hash does not match")
    activation = trial.checkpoint.get("fixture_activation_sequence")
    if type(activation) is not int:
        raise LiveDomainError("Trial has no completed fixture checkpoint")
    if trial.state not in ("PAUSED", "STOPPED", "FAILED"):
        raise LiveDomainError("Pause or stop the fixture before verifying saved replay")
    evaluator = FixtureEvaluation(
        FixtureAlgorithm.descriptor.identity, context, activation_sequence=activation
    )
    checkpoint = replace(evaluator.initialize(), sequence=activation)
    last = activation
    compared = 0
    evaluated_cut = int(trial.checkpoint["sequence"])
    while last < evaluated_cut:
        rows = session.scalars(
            select(LiveInputEvent)
            .where(
                LiveInputEvent.stream_id == trial.current_stream_id,
                LiveInputEvent.sequence > last,
                LiveInputEvent.sequence <= evaluated_cut,
            )
            .order_by(LiveInputEvent.sequence)
            .limit(200)
        ).all()
        if not rows:
            raise LiveDomainError("A replay journal cut is unavailable")
        for row in rows:
            last = row.sequence
            if row.kind == InputKind.COMMAND_BARRIER:
                continue
            held = False
            if trial.mode == "PAPER":
                held = (
                    session.execute(
                        text("""
                    SELECT 1 FROM paper_positions p WHERE p.session_id=:sid
                      AND (SELECT max(f.book_sequence) FROM paper_fills f
                           WHERE f.session_id=p.session_id AND f.intent_id=p.entry_intent_id)<=:cut
                      AND (p.exit_intent_id IS NULL OR
                           (SELECT max(f.book_sequence) FROM paper_fills f
                            WHERE f.session_id=p.session_id AND f.intent_id=p.exit_intent_id)>:cut)
                    LIMIT 1
                """),
                        {"sid": trial.id, "cut": row.sequence},
                    ).first()
                    is not None
                )
            result = evaluator.step(checkpoint, as_envelope(row), open_position=held)
            checkpoint = result.checkpoint
            decision = session.scalar(
                select(LiveDecision).where(
                    LiveDecision.session_id == trial_id,
                    LiveDecision.source_sequence == row.sequence,
                    LiveDecision.ordinal == 0,
                )
            )
            expected = (
                result.evidence_hash
                if result.transition.reasons or result.transition.intents
                else None
            )
            if (decision.outputs.get("evidence_hash") if decision else None) != expected:
                raise LiveDomainError("Saved forward decision does not match replay")
            compared += int(decision is not None)
    stored = dict(trial.checkpoint)
    stored.pop("fixture_activation_sequence")
    if canonical_json(stored) != checkpoint.serialize():
        raise LiveDomainError("Saved fixture checkpoint does not match replay")
    return {
        "trial_id": str(trial_id),
        "compared_decisions": compared,
        "last_sequence": last,
        "source": "REPLAY_DIAGNOSTIC",
        "fixture_only": True,
    }
