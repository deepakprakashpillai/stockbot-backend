"""Real PostgreSQL ownership tests; the shared fixture uses a disposable schema."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import func, update

from app.db.models.live import LiveRuntimeControl
from app.db.repositories.live import RuntimeLeaseError, acquire_runtime, require_runtime_lease


def test_concurrent_acquisition_and_fencing(postgres_factory):
    with postgres_factory.begin() as session:
        session.add(LiveRuntimeControl(id="primary", status="DISABLED"))

    start = Barrier(2)

    def acquire(owner):
        with postgres_factory() as session:
            start.wait(timeout=10)
            try:
                fence = acquire_runtime(session, owner, timedelta(minutes=1))
                session.commit()
                return owner, fence
            except RuntimeLeaseError:
                session.rollback()
                return None

    owners = [uuid4(), uuid4()]
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(acquire, owners))
    winners = [result for result in results if result is not None]
    assert len(winners) == 1
    owner, fence = winners[0]

    with postgres_factory.begin() as session:
        session.execute(
            update(LiveRuntimeControl).values(
                lease_expires_at=func.clock_timestamp() - timedelta(seconds=1)
            )
        )
    replacement = uuid4()
    with postgres_factory.begin() as session:
        assert acquire_runtime(session, replacement, timedelta(minutes=1)) == fence + 1
    with postgres_factory.begin() as session:
        with pytest.raises(RuntimeLeaseError, match="fenced"):
            require_runtime_lease(session, owner, fence)
        assert require_runtime_lease(session, replacement, fence + 1).owner_uuid == replacement
