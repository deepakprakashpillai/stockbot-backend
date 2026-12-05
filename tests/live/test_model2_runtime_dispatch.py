import asyncio
import json
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from time import monotonic_ns
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import UUID

import pytest

from app.application.live.commands import create_fixture_trial, fixture_preflight
from app.application.live.health import RuntimeProgress
from app.application.live.ingestion import PendingInput
from app.application.live.model2_checkpoint import Model2Checkpoint
from app.application.live.model2_signals import EntrySignal
from app.application.live.ownership import RuntimeLease
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.values import canonical_hash
from app.domain.model2.calendar import WeeklyCycle
from app.domain.model2.execution import ALGORITHM_CODE_VERSION, ALGORITHM_KEY
from app.domain.model2.models import SelectionDecision
from app.infrastructure.live import model2_dispatch, model2_store
from app.live_runtime import run_model2_stream


def test_registered_model2_cannot_create_a_trial_before_live_qualification():
    version = Mock(algorithm_key=ALGORITHM_KEY, code_version=ALGORITHM_CODE_VERSION, archived=False)
    session = Mock()
    session.get.return_value = version
    request = {"algorithm_version_id": UUID(int=9)}
    assert fixture_preflight(session, request) == [
        "MODEL2_LIVE_FEED_NOT_QUALIFIED",
        "MODEL2_LIVE_POLICY_NOT_FROZEN",
        "MODEL2_RUNTIME_START_DISABLED",
    ]
    with pytest.raises(LiveDomainError, match="did not pass preflight"):
        create_fixture_trial(session, request)
    session.add.assert_not_called()
    version.archived = True
    assert fixture_preflight(session, request) == ["UNSUPPORTED_ALGORITHM_VERSION"]


def test_idle_dispatch_stages_fixture_entry_once_per_window(monkeypatch):
    at = datetime(2026, 11, 23, 9, 55, tzinfo=UTC)
    lease = RuntimeLease(UUID(int=1), 1, UUID(int=2), UUID(int=3))
    trial_id = UUID(int=4)
    payload = {"trial_id": str(trial_id), "purpose": "ENTRY"}
    cut = InputEnvelope(
        lease.stream,
        lease.epoch,
        6,
        InputKind.TIMER,
        None,
        None,
        at,
        at,
        6,
        1,
        InputOrigin.SYSTEM,
        canonical_hash(payload),
        payload,
        ("FIXTURE_ONLY",),
    )
    cycle = WeeklyCycle(date(2026, 11, 24), date(2026, 11, 23), "READY")
    state = SimpleNamespace(
        account=SimpleNamespace(
            position=None,
            risk=SimpleNamespace(current_cycle=cycle, current_cycle_allowed=True),
        ),
        attempt=None,
        pending=None,
    )
    trial = SimpleNamespace(
        id=trial_id, cursor=5, definition={"policies": {"PAPER": {"fixture_only": True}}}
    )
    factory = Mock()
    transaction = MagicMock()
    factory.begin.return_value = transaction
    session = transaction.__enter__.return_value
    inputs = model2_dispatch.Model2EntryInputs("spot", "vix", Mock(), timedelta(seconds=30))
    dispatch = model2_dispatch.Model2Dispatch(
        factory, lease, trial_id, Mock(), "NSE_FO", entry_inputs=inputs
    )
    monkeypatch.setattr(dispatch, "_running", lambda _: trial)
    monkeypatch.setattr(dispatch, "_restore", lambda *_: state)
    monkeypatch.setattr(model2_dispatch, "as_envelope", lambda row: row)
    bars = tuple(
        replace(
            cut,
            sequence=i,
            kind=InputKind.BAR_FINAL,
            instrument_key=key,
            origin=InputOrigin.REST_HISTORY,
        )
        for i, key in ((4, "spot"), (5, "vix"))
    )
    select = Mock(return_value=EntrySignal(SelectionDecision(Mock(), None), cut, (4, 5)))
    monkeypatch.setattr(model2_dispatch, "select_entry", select)
    write = Mock()
    monkeypatch.setattr(model2_dispatch, "stage_model2_intent", write)

    session.scalar.side_effect = [*bars, False, *bars, True]
    assert dispatch.evaluate(cut)
    intent = write.call_args.kwargs["intent"]
    assert intent.source == cut and intent.expires_at == at + timedelta(minutes=1)
    assert select.call_args.kwargs["spot"] == bars[0] and select.call_args.kwargs["vix"] == bars[1]
    assert not dispatch.evaluate(replace(cut, sequence=7))
    assert not dispatch.evaluate(replace(cut, quality=()))
    write.assert_called_once()


def test_fixture_time_exit_is_staged_by_the_dispatcher(monkeypatch):
    at = datetime(2026, 11, 24, 9, tzinfo=UTC)
    lease = RuntimeLease(UUID(int=1), 1, UUID(int=2), UUID(int=3))
    trial_id = UUID(int=4)
    payload = {"trial_id": str(trial_id), "purpose": "TIME_EXIT"}
    cut = InputEnvelope(
        lease.stream,
        lease.epoch,
        6,
        InputKind.TIMER,
        None,
        None,
        at,
        at,
        6,
        1,
        InputOrigin.SYSTEM,
        canonical_hash(payload),
        payload,
        ("FIXTURE_ONLY",),
    )
    position = SimpleNamespace(
        entry=SimpleNamespace(at=at - timedelta(days=1)),
        selection=SimpleNamespace(
            cycle=WeeklyCycle(at.date(), at.date() - timedelta(days=1), "READY")
        ),
    )
    state = Model2Checkpoint(SimpleNamespace(position=position), None)
    trial = SimpleNamespace(
        id=trial_id, cursor=5, definition={"policies": {"PAPER": {"fixture_only": True}}}
    )
    factory = MagicMock()
    calendar = Mock()
    calendar.session.return_value = SimpleNamespace(
        kind="NORMAL", closes_at=time(15, 30), session_date=at.date()
    )
    dispatch = model2_dispatch.Model2Dispatch(
        factory,
        lease,
        trial_id,
        calendar,
        "NSE_FO",
        entry_inputs=model2_dispatch.Model2EntryInputs(
            "spot", "vix", Mock(), timedelta(seconds=30)
        ),
    )
    monkeypatch.setattr(dispatch, "_running", lambda _: trial)
    monkeypatch.setattr(dispatch, "_restore", lambda *_: state)
    write = Mock()
    monkeypatch.setattr(model2_dispatch, "stage_model2_intent", write)
    assert not dispatch.evaluate(replace(cut, quality=()))
    assert dispatch.evaluate(cut)
    intent = write.call_args.kwargs["intent"]
    assert intent.signal.reason == "TIME" and intent.signal.planned_at == at
    unresolved = Mock()
    monkeypatch.setattr(model2_dispatch, "mark_model2_expiry_unresolved", unresolved)
    at_close = at + timedelta(hours=1)
    close_cut = replace(cut, sequence=7, received_at=at_close, available_at=at_close)
    assert dispatch.evaluate(close_cut)
    assert unresolved.call_args.kwargs["cut"] == close_cut
    write.assert_called_once()


def test_gap_pause_preserves_the_account_and_cancels_staged_intents(monkeypatch):
    at = datetime(2026, 11, 24, 9, tzinfo=UTC)
    lease = RuntimeLease(UUID(int=1), 1, UUID(int=2), UUID(int=3))
    trial = SimpleNamespace(id=UUID(int=4), cursor=5, revision=3, state="RUNNING")
    cut = InputEnvelope(
        lease.stream,
        lease.epoch,
        6,
        InputKind.GAP,
        None,
        None,
        at,
        at,
        6,
        1,
        InputOrigin.SYSTEM,
        canonical_hash({}),
        {},
        ("FIXTURE_ONLY",),
    )
    account = {"position": {"basis": "123.45"}, "cash": "500000"}
    state = Model2Checkpoint(account, None)
    session = Mock()
    transition = Mock(return_value=trial)
    cancel = Mock()
    monkeypatch.setattr(model2_store, "_require_model2_trial", Mock())
    monkeypatch.setattr(model2_store, "_require_committed_cut", Mock())
    monkeypatch.setattr(model2_store, "commit_transition", transition)
    monkeypatch.setattr(model2_store, "cancel_outstanding", cancel)
    model2_store.pause_model2_on_gap(session, lease=lease, trial=trial, state=state, cut=cut)
    assert transition.call_args.kwargs["checkpoint"] == Model2Checkpoint(account, None).snapshot()
    assert transition.call_args.kwargs["new_cursor"] == 6
    cancel.assert_called_once_with(session, trial.id, "MODEL2_CAPTURE_GAP")
    assert session.add.call_args.args[0].start_sequence == 6
    assert trial.state == "PAUSED"


def test_unavailable_settlement_does_not_close_or_price_the_position(monkeypatch):
    session = MagicMock()
    trial = SimpleNamespace(id=UUID(int=4))
    state = SimpleNamespace(account=SimpleNamespace(position=object()))
    pause = Mock()
    monkeypatch.setattr(model2_store, "_pause_model2", pause)
    model2_store.mark_model2_expiry_unresolved(
        session, lease=Mock(), trial=trial, state=state, cut=Mock()
    )
    pause.assert_called_once()
    assert pause.call_args.kwargs["reason"] == "MODEL2_SETTLEMENT_UNAVAILABLE"
    session.execute.assert_called_once()
    assert "SET status='UNRESOLVED'" in str(session.execute.call_args.args[0])


@pytest.mark.asyncio
async def test_quiet_market_still_journals_and_dispatches_model2_timer() -> None:
    loop = asyncio.get_running_loop()
    timer_handled = asyncio.Event()
    committed: list[InputKind] = []
    dispatched: list[InputKind] = []
    strategy: list[InputKind] = []
    timer_sent = False

    async def market() -> AsyncGenerator[tuple[PendingInput, ...], None]:
        yield (
            PendingInput(
                InputKind.QUOTE_PATCH,
                InputOrigin.WS_UPDATE,
                datetime.now(UTC),
                monotonic_ns(),
                1,
                b'{"fields":{"bid_price":"10"}}',
                instrument_key="FIXTURE|OPTION",
            ),
        )
        await timer_handled.wait()

    def due() -> tuple[PendingInput, ...]:
        nonlocal timer_sent
        if timer_sent:
            return ()
        timer_sent = True
        return (
            PendingInput(
                InputKind.TIMER,
                InputOrigin.SYSTEM,
                datetime.now(UTC),
                monotonic_ns(),
                1,
                b'{"purpose":"RECHECK"}',
                system_event_key="model2:recheck",
            ),
        )

    def append(batch: tuple[PendingInput, ...]) -> tuple[InputEnvelope, ...]:
        events = []
        for item in batch:
            committed.append(item.kind)
            body = json.loads(item.payload_json)
            events.append(
                InputEnvelope(
                    UUID(int=1),
                    UUID(int=2),
                    len(committed),
                    item.kind,
                    item.instrument_key,
                    item.source_at,
                    item.observed_at,
                    item.observed_at,
                    item.ingress_monotonic_ns,
                    1,
                    item.origin,
                    canonical_hash(body),
                    body,
                    (),
                    item.system_event_key,
                )
            )
        return tuple(events)

    def dispatch(event: InputEnvelope) -> bool:
        assert committed[event.sequence - 1] == event.kind
        dispatched.append(event.kind)
        if event.kind == InputKind.TIMER:
            loop.call_soon_threadsafe(timer_handled.set)
            return True
        return False

    runtime_dispatch = Mock(due=due, evaluate=dispatch)
    journal = Mock(append=append)
    progress = RuntimeProgress()
    with ThreadPoolExecutor(max_workers=1) as writer, ThreadPoolExecutor(max_workers=1) as reducer:
        async with asyncio.timeout(3):
            await run_model2_stream(
                market(),
                dispatch=runtime_dispatch,
                store=journal,
                evaluate_strategy_or_control=lambda event: strategy.append(event.kind),
                journal_executor=writer,
                evaluation_executor=reducer,
                stop_requested=asyncio.Event(),
                progress=progress,
            )
    assert committed == dispatched == [InputKind.QUOTE_PATCH, InputKind.TIMER]
    assert strategy == [InputKind.QUOTE_PATCH]
