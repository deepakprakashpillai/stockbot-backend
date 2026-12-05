from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError

from app.application.live.ownership import RuntimeLease
from app.db.repositories.live import RuntimeLeaseError
from app.domain.live.errors import LiveDomainError
from app.domain.live.option_recovery import restart_event_key
from app.infrastructure.live.option_runtime import OptionRuntime
from tests.live.test_option_execution import event


@pytest.mark.parametrize(
    "fault,shared",
    [
        (ValueError("controlled state"), False),
        (LiveDomainError("controlled reducer"), False),
        (OperationalError("controlled SQL", {}, RuntimeError("write rejected")), True),
        (RuntimeLeaseError("controlled fencing loss"), True),
    ],
)
def test_strategy_errors_are_scoped_but_storage_and_fence_failures_propagate(
    monkeypatch, fault, shared
):
    cut = event(10, 0)
    ids = [uuid4(), uuid4()]
    session, factory = MagicMock(), MagicMock()
    factory.return_value.__enter__.return_value = session
    session.scalars.return_value = ids
    runtime = OptionRuntime(
        factory, RuntimeLease(uuid4(), 1, cut.stream_id, cut.runtime_epoch), adapters={}
    )
    monkeypatch.setattr(
        "app.infrastructure.live.option_runtime.require_committed_option_input", lambda *args: None
    )
    seen, paused = [], []

    def evaluate(trial_id, source):
        seen.append(trial_id)
        if trial_id == ids[0]:
            raise fault

    monkeypatch.setattr(runtime, "_evaluate_one", evaluate)
    monkeypatch.setattr(runtime, "_pause_failed", lambda trial_id, source: paused.append(trial_id))
    if shared:
        with pytest.raises(type(fault)):
            runtime.evaluate(cut)
        assert seen == ids[:1] and not paused
    else:
        runtime.evaluate(cut)
        assert seen == ids and paused == ids[:1]


def test_foreign_capture_cannot_enter_any_strategy_lane():
    cut = event(10, 0)
    factory = MagicMock()
    runtime = OptionRuntime(
        factory, RuntimeLease(uuid4(), 1, uuid4(), cut.runtime_epoch), adapters={}
    )
    with pytest.raises(LiveDomainError, match="another capture"):
        runtime.evaluate(cut)
    factory.assert_not_called()


def test_late_operator_rebind_has_a_distinct_key_without_repeating_normal_restart():
    trial, epoch, operator = uuid4(), uuid4(), uuid4()
    normal = restart_event_key(trial, epoch)
    manual = restart_event_key(trial, epoch, operator_id=operator)
    assert normal != manual and manual.endswith(str(operator))
    assert manual == restart_event_key(trial, epoch, operator_id=operator)
