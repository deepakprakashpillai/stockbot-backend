from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.api.option_status import latest_decision, schedule_status
from app.application.live.option_execution_checkpoint import OptionExecutionCheckpoint, OptionRetry
from app.domain.live.algorithm import IntentAction
from app.domain.live.option_execution import OptionAccount, OptionAttempt
from app.domain.live.option_strategy import (
    OptionModel,
    OptionPosition,
    PositionStatus,
    initial_checkpoint,
)
from app.domain.live.values import canonical_hash
from app.infrastructure.live.option_preparation import calendar_body
from tests.live.test_option_execution import NOW, attempt, filled
from tests.live.test_option_market_inputs import calendar_for
from tests.live.test_option_period_reporting import overnight
from tests.live.test_option_strategy import ScriptedAdapter, basket_for, binding_for


def context(*, calendar=None, model=OptionModel.MODEL6, expiry=None):
    binding = binding_for(model)
    if expiry:
        binding = binding.model_copy(
            update={"scope": binding.scope.model_copy(update={"expiry": expiry})}
        )
    body = calendar_body(calendar or calendar_for())
    trial = SimpleNamespace(
        state="RUNNING",
        definition={"policies": {"CALENDAR": {"body": body, "hash": canonical_hash(body)}}},
    )
    checkpoint = initial_checkpoint(binding, ScriptedAdapter(binding))
    return trial, binding, checkpoint


def test_calendar_uses_sourced_previous_session_and_excludes_other_cycles():
    trial, binding, checkpoint = context(calendar=calendar_for(holiday=date(2026, 11, 30)))
    view = schedule_status(trial, binding, checkpoint, None, now=NOW - timedelta(days=5))
    assert view.availability == "AVAILABLE" and not view.execution_qualification_evaluated
    assert [row.kind for row in view.actions] == ["ENTRY", "ENTRY", "SETTLEMENT"]
    assert view.actions[0].at.date() == date(2026, 11, 27)
    assert view.next_calendar_action_at == view.actions[0].at


def test_special_entry_has_skip_and_no_invented_retry():
    trial, binding, checkpoint = context(calendar=calendar_for(special=NOW.date()))
    view = schedule_status(trial, binding, checkpoint, None, now=NOW - timedelta(minutes=1))
    entries = [row for row in view.actions if row.kind == "ENTRY"]
    assert len(entries) == 1 and entries[0].skip_reason == "SKIP_SESSION"
    assert view.next_calendar_action_at == view.actions[-1].at


def test_held_and_closed_cycles_do_not_advertise_another_entry():
    trial, binding, checkpoint = context()
    held = checkpoint.model_copy(
        update={
            "position": OptionPosition(id=uuid4(), basket=basket_for(), status=PositionStatus.OPEN)
        }
    )
    assert schedule_status(
        trial, binding, held, None, now=NOW
    ).next_calendar_action_at.date() == date(2026, 12, 1)
    closed = OptionExecutionCheckpoint(overnight(), None)
    assert (
        schedule_status(trial, binding, checkpoint, closed, now=NOW).next_calendar_action_at is None
    )


def test_monthly_hedge_uses_first_session_inside_thirty_day_boundary():
    trial, binding, checkpoint = context(model=OptionModel.MONTHLY_HEDGE, expiry=date(2026, 12, 29))
    view = schedule_status(trial, binding, checkpoint, None, now=NOW)
    assert view.actions[0].at.date() == date(2026, 11, 30)
    assert view.actions[-1].at.date() == date(2026, 12, 29)


def test_calendar_hash_or_index_corruption_is_rejected():
    trial, binding, checkpoint = context()
    trial.definition["policies"]["CALENDAR"]["hash"] = "0" * 64
    with pytest.raises(ValueError):
        schedule_status(trial, binding, checkpoint, None, now=NOW)


def test_missing_calendar_retains_execution_timers_without_guessing_dates():
    trial, binding, checkpoint = context()
    trial.definition = {}
    trial.state = "PAUSED"
    execution = OptionExecutionCheckpoint(OptionAccount(), None, retry=OptionRetry(uuid4(), NOW))
    view = schedule_status(trial, binding, checkpoint, execution, now=NOW + timedelta(seconds=1))
    assert view.availability == "UNAVAILABLE" and not view.actions
    assert view.next_calendar_action_at is None
    assert view.timers[0].kind == "ENTRY_RETRY" and view.timers[0].overdue
    assert all(not row.lifecycle_enabled for row in view.timers)


def test_paused_held_position_retains_settlement_eligibility_timer():
    trial, binding, checkpoint = context()
    trial.state = "PAUSED"
    entry = filled(attempt())
    held = checkpoint.model_copy(
        update={
            "position": OptionPosition(
                id=entry.request.position_id,
                basket=entry.request.basket,
                status=PositionStatus.OPEN,
            )
        }
    )
    execution = OptionExecutionCheckpoint(OptionAccount().apply(entry), None)
    view = schedule_status(trial, binding, held, execution, now=NOW)
    timer = next(row for row in view.timers if row.kind == "SETTLEMENT_ELIGIBILITY")
    assert timer.lifecycle_enabled and timer.at.date() == date(2026, 12, 1)


@pytest.mark.parametrize("exit", [False, True])
def test_quote_recheck_and_deadline_or_exit_alert_are_distinct(exit):
    trial, binding, checkpoint = context()
    pending = attempt()
    if exit:
        pending = replace(
            pending, request=pending.request.model_copy(update={"action": IntentAction.EXIT})
        )
    pending = replace(pending, initial=filled(attempt()).initial)
    assert isinstance(pending, OptionAttempt)
    execution = OptionExecutionCheckpoint(OptionAccount(), pending)
    view = schedule_status(trial, binding, checkpoint, execution, now=NOW)
    kinds = {row.kind for row in view.timers}
    assert "QUOTE_RECHECK" in kinds
    assert ("EXIT_ALERT" if exit else "ENTRY_DEADLINE") in kinds
    assert all(row.lifecycle_enabled for row in view.timers)


def test_latest_decision_orders_by_journal_cut_and_ordinal_and_bounds_cursor():
    session = MagicMock()
    session.execute.return_value.one_or_none.return_value = None
    trial = SimpleNamespace(id=uuid4(), cursor=12)
    assert latest_decision(session, trial) is None
    statement = session.execute.call_args.args[0]
    sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "live_decisions.source_sequence <= 12" in sql
    assert "live_decisions.source_sequence DESC, live_decisions.ordinal DESC" in sql
    decision = SimpleNamespace(
        id=uuid4(),
        source_sequence=12,
        ordinal=2,
        decision_type="SKIP",
        reason_codes=["SKIP_WINDOW"],
        outputs={},
        input_references={},
        feature_references={},
        code_digest="a" * 64,
        policy_digest=None,
    )
    session.execute.return_value.one_or_none.return_value = (decision, NOW)
    view = latest_decision(session, trial)
    assert view.reasons == ["SKIP_WINDOW"] and view.available_at == NOW
