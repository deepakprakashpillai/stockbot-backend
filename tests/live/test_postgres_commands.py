"""Live command idempotency against a disposable PostgreSQL schema."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from app.application.algorithms import sync_registry
from app.db.models.algorithms import AlgorithmVersion
from app.db.models.live import LiveTrialSession
from app.db.repositories.live import CommandConflictError, accept_command


def make_session(factory):
    session_id = uuid4()
    with factory() as session:
        sync_registry(session)
        version = session.scalar(
            select(AlgorithmVersion).where(AlgorithmVersion.algorithm_key == "platform_demo")
        )
        assert version is not None
        session.add(
            LiveTrialSession(
                id=session_id,
                mode="SHADOW",
                state="CREATED",
                algorithm_version_id=version.id,
                definition={},
                definition_hash="a" * 64,
                checkpoint={},
                checkpoint_version="stockbot.live-state.v1",
                checkpoint_hash="b" * 64,
            )
        )
        session.commit()
    return session_id


def test_command_retry_conflict_and_stale_revision(postgres_factory):
    session_id = make_session(postgres_factory)
    request = dict(
        session_id=session_id,
        principal="fixture-user",
        idempotency_key="fixture-key",
        command="START",
        expected_revision=0,
        request_body={"fixture": True},
    )
    with postgres_factory.begin() as session:
        first_id = accept_command(session, **request).id
    with postgres_factory.begin() as session:
        assert accept_command(session, **request).id == first_id
        with pytest.raises(CommandConflictError, match="different request"):
            accept_command(session, **(request | {"request_body": {"fixture": False}}))
    with postgres_factory.begin() as session:
        session.execute(
            update(LiveTrialSession).where(LiveTrialSession.id == session_id).values(revision=1)
        )
    with postgres_factory.begin() as session:
        assert accept_command(session, **request).id == first_id
        with pytest.raises(CommandConflictError, match="stale"):
            accept_command(session, **(request | {"idempotency_key": "new-key"}))


def test_competing_identical_commands_share_one_id(postgres_factory):
    session_id = make_session(postgres_factory)
    start = Barrier(2)

    def submit(_):
        with postgres_factory.begin() as session:
            start.wait(timeout=10)
            return accept_command(
                session,
                session_id=session_id,
                principal="fixture-user",
                idempotency_key="same-key",
                command="START",
                expected_revision=0,
                request_body={"fixture": True},
            ).id

    with ThreadPoolExecutor(max_workers=2) as executor:
        ids = list(executor.map(submit, range(2)))
    assert ids[0] == ids[1]
