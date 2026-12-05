from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import monotonic_ns
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy.exc import OperationalError

from app.application.live.ingestion import PendingInput
from app.db.models.live import LiveRuntimeControl, LiveStream
from app.db.repositories.live import (
    RuntimeLeaseError,
    TransitionConflictError,
    acquire_runtime,
    list_inputs,
)
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.values import canonical_json
from app.infrastructure.live.input_store import PostgresInputStore


def test_postgres_journal_commits_ordered_records_and_refuses_stale_owner(postgres_factory):
    owner, stream, epoch = uuid4(), uuid4(), uuid4()
    now = datetime.now(UTC)
    with postgres_factory.begin() as session:
        session.add(LiveRuntimeControl(id="primary", status="DISABLED"))
        session.add(
            LiveStream(
                id=stream,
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
        fence = acquire_runtime(session, owner, timedelta(seconds=15))

    store = PostgresInputStore(
        postgres_factory, owner=owner, fence=fence, stream=stream, epoch=epoch
    )
    batch = tuple(
        PendingInput(
            kind=InputKind.QUOTE_PATCH,
            origin=InputOrigin.WS_UPDATE,
            instrument_key=key,
            observed_at=now,
            ingress_monotonic_ns=monotonic_ns(),
            connection_generation=1,
            payload_json=b'{"fields":{"last_price":"10"}}',
        )
        for key in ("FIXTURE|A", "FIXTURE|B", "FIXTURE|A")
    )
    committed = store.append(batch)
    assert [entry.instrument_key for entry in committed] == [
        entry.instrument_key for entry in batch
    ]
    assert len({entry.content_hash for entry in committed}) == 1
    with postgres_factory() as session:
        rows = list_inputs(session, stream_id=stream, after=0, limit=20)
        assert [row.sequence for row in rows] == [entry.sequence for entry in committed]

    intent_id = uuid4()
    activation = PendingInput(
        kind=InputKind.INTENT_ACTIVATION,
        origin=InputOrigin.SYSTEM,
        observed_at=now,
        ingress_monotonic_ns=monotonic_ns(),
        connection_generation=1,
        payload_json=canonical_json({"intent_id": str(intent_id), "armed_at": now}),
        system_event_key=f"intent-activation:{intent_id}",
    )
    # PostgreSQL commits, then the journal client loses its connection before
    # the result can be dispatched. Retry must reload the original identity.
    dialect = postgres_factory.kw["bind"].dialect
    original_commit = dialect.do_commit

    def disconnect_after_commit(connection):
        original_commit(connection)
        connection.dbapi_connection.close()
        raise psycopg.OperationalError("fixture: connection lost after commit")

    with patch.object(dialect, "do_commit", disconnect_after_commit):
        with pytest.raises(OperationalError, match="connection lost after commit") as failure:
            store.append((activation,))
    assert failure.value.connection_invalidated
    retry = PostgresInputStore(
        postgres_factory, owner=owner, fence=fence, stream=stream, epoch=epoch
    )
    (confirmed,) = retry.append((activation,))
    assert confirmed.kind is InputKind.INTENT_ACTIVATION
    with pytest.raises(TransitionConflictError, match="different evidence"):
        retry.append(
            (replace(activation, payload_json=canonical_json({"intent_id": str(uuid4())})),)
        )
    with postgres_factory() as session:
        rows = list_inputs(session, stream_id=stream, after=committed[-1].sequence, limit=20)
        assert [(row.sequence, row.system_event_key) for row in rows] == [
            (confirmed.sequence, activation.system_event_key)
        ]

    with postgres_factory.begin() as session:
        control = session.get(LiveRuntimeControl, "primary")
        control.lease_expires_at = now - timedelta(seconds=1)
        session.flush()
        replacement = acquire_runtime(session, uuid4(), timedelta(seconds=15))
        assert replacement > fence
    with pytest.raises(RuntimeLeaseError, match="fenced"):
        store.append(batch)
