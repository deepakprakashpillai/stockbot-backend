"""PostgreSQL tests for fenced atomic checkpoint writes."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.db.models.live import (
    LiveDecision,
    LiveInputEvent,
    LiveRuntimeControl,
    LiveSessionStream,
    LiveStream,
    LiveTrialSession,
)
from app.db.repositories.live import (
    TransitionConflictError,
    acquire_runtime,
    commit_transition,
    list_decisions,
)
from tests.live.test_postgres_commands import make_session


def test_checkpoint_is_atomic_and_rejects_stale_revision(postgres_factory):
    session_id = make_session(postgres_factory)
    stream_id, epoch, owner = uuid4(), uuid4(), uuid4()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    with postgres_factory.begin() as session:
        session.add(LiveRuntimeControl(id="primary", status="DISABLED"))
        session.add(
            LiveStream(
                id=stream_id,
                provider="upstox",
                runtime_epoch=epoch,
                started_at=now,
                decoder_digest="a" * 64,
                config_hash="b" * 64,
                metadata_hash="c" * 64,
                gap_summary={},
            )
        )
        session.flush()
        trial = session.get(LiveTrialSession, session_id)
        assert trial is not None
        trial.state, trial.current_stream_id = "RUNNING", stream_id
        session.add(LiveSessionStream(session_id=session_id, stream_id=stream_id))
        item = LiveInputEvent(
            stream_id=stream_id,
            runtime_epoch=epoch,
            schema_version="stockbot.live-input.v1",
            kind="TIMER",
            received_at=now,
            available_at=now,
            ingress_monotonic_ns=1,
            connection_generation=1,
            origin="SYSTEM",
            payload={},
            quality=[],
            content_hash="d" * 64,
        )
        session.add(item)
        session.flush()
        sequence = item.sequence
        fence = acquire_runtime(session, owner, timedelta(minutes=1))

    def decision(ordinal=0):
        return LiveDecision(
            id=uuid4(),
            session_id=session_id,
            stream_id=stream_id,
            source_sequence=sequence,
            ordinal=ordinal,
            decision_type="fixture",
            reason_codes=[],
            input_references={},
            feature_references={},
            outputs={},
            code_digest="e" * 64,
            origin="FORWARD",
        )

    args = dict(
        owner=owner,
        fence=fence,
        session_id=session_id,
        stream_id=stream_id,
        expected_revision=0,
        expected_cursor=0,
        new_cursor=sequence,
        checkpoint={"state": "fixture"},
        checkpoint_version="stockbot.live-state.v1",
    )
    with postgres_factory() as session:
        commit_transition(session, **args, decisions=[decision()])
        session.rollback()
    with postgres_factory() as session:
        trial = session.get(LiveTrialSession, session_id)
        assert trial is not None and trial.cursor == 0 and trial.revision == 0
        assert session.scalars(select(LiveDecision)).all() == []
    with postgres_factory.begin() as session:
        commit_transition(session, **args, decisions=[decision(), decision(1)])
    with postgres_factory() as session:
        trial = session.get(LiveTrialSession, session_id)
        assert trial is not None and trial.cursor == sequence and trial.revision == 1
        assert len(session.scalars(select(LiveDecision)).all()) == 2
        first = list_decisions(
            session, session_id=session_id, after_sequence=0, after_ordinal=-1, limit=1
        )
        second = list_decisions(
            session,
            session_id=session_id,
            after_sequence=first[0].source_sequence,
            after_ordinal=first[0].ordinal,
            limit=1,
        )
        assert [first[0].ordinal, second[0].ordinal] == [0, 1]
        with pytest.raises(TransitionConflictError, match="changed"):
            commit_transition(session, **args, decisions=[])
