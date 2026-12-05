"""Exercise process boundaries and the paper lifecycle on migrated PostgreSQL."""

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from datetime import time as wall_time
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Any, Literal, cast
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi import Request, Response
from fastapi.testclient import TestClient
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.api.schemas.live_trials import LiveTrialCreate
from app.application.live.commands import create_fixture_trial
from app.application.live.ingestion import PendingInput
from app.application.live.ownership import RuntimeLease
from app.core.config import Settings
from app.db.models.live import LiveInputEvent
from app.db.repositories.live import RuntimeLeaseError, accept_command
from app.domain.live.clock import EXCHANGE_ZONE
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.values import canonical_json
from app.infrastructure.live.evaluation_store import evaluate_fixture_input, verify_saved_replay
from app.infrastructure.live.input_store import PostgresInputStore, as_envelope
from app.infrastructure.live.ownership_store import PostgresOwnership
from app.infrastructure.live.watchdog import supervise
from app.main import create_app

FixtureOverride = Literal[
    "hold-position",
    "hold-activation",
    "hold-evaluation",
    "hold-journal",
    "clock-jump",
    "stop-backlog",
]


def runtime_command(*args: str, fixture_override: FixtureOverride | None = None) -> list[str]:
    command = [sys.executable]
    if os.environ.get("COVERAGE_FILE"):
        command.extend(("-m", "coverage", "run", "--parallel-mode"))
    if fixture_override:
        return [*command, "-m", "scripts.verify_live_runtime", f"--{fixture_override}-fixture"]
    return [*command, "-m", "app.live_runtime", "--fixture", *args]


def wait_for(check: Callable[[], bool], *, seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for the runtime fixture boundary")
        time.sleep(0.05)


def run_process(
    connection: Connection,
    signum: signal.Signals,
    *,
    exercise: Callable[[], None] | None = None,
    fixture_override: FixtureOverride | None = None,
) -> dict[str, Any]:
    initial_count = connection.execute(text("SELECT count(*) FROM live_input_events")).scalar_one()
    with subprocess.Popen(
        runtime_command("--hold", fixture_override=fixture_override),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ | {"STOCKBOT_ENV": "test"},
    ) as process:
        try:

            def committed() -> bool:
                assert process.poll() is None, "Runtime exited before its commit boundary"
                count = connection.execute(
                    text("SELECT count(*) FROM live_input_events")
                ).scalar_one()
                return bool(count >= initial_count + 2)

            wait_for(committed)
            if exercise is not None:
                exercise()
            process.send_signal(signum)
            output, errors = process.communicate(timeout=10)
            if signum == signal.SIGKILL:
                assert process.returncode == -signal.SIGKILL
                return {}
            assert process.returncode == 0, f"Runtime exited with {process.returncode}: {errors}"
            return cast(dict[str, Any], json.loads(output))
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)


def wait_for_lease_expiry(connection: Connection) -> None:
    def lease_expired() -> bool:
        return bool(
            connection.execute(
                text("SELECT lease_expires_at <= clock_timestamp() FROM live_runtime_control")
            ).scalar_one()
        )

    wait_for(lease_expired)


def prepare_fixture_definition() -> dict[str, Any]:
    prepared = subprocess.run(
        [sys.executable, "-m", "app.cli.prepare_live_fixture"],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
        env=os.environ | {"STOCKBOT_ENV": "test"},
    )
    return cast(dict[str, Any], json.loads(prepared.stdout))


def verify_paper_lifecycle(
    connection: Connection, database_url: str, *, hold_position: bool = False
) -> dict[str, object]:
    definition = prepare_fixture_definition()
    settings = Settings(
        environment="test",
        database_url=database_url,
        authentication_required=False,
        live_data_enabled=True,
        live_trials_enabled=True,
        live_paper_enabled=True,
    )
    app = create_app(settings=settings)

    @app.middleware("http")
    async def fixture_principal(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # The fixture verifies HTTP and persistence independently of Redis login.
        if request.headers.get("X-Fixture-Principal") == "operator":
            request.state.principal = "paper-lifecycle-fixture"
        return await call_next(request)

    client = TestClient(app)
    base = "/api/v1/live-trials"
    run_key = uuid4().hex
    evidence: dict[str, object] = {}
    trial_path: str | None = None
    original_lease: RuntimeLease | None = None

    def saved_account(path: str, trial_id: UUID) -> dict[str, Any]:
        account = {
            resource: client.get(f"{path}/{resource}").json()["items"]
            for resource in ("intents", "positions", "ledger")
        }
        fills = connection.execute(
            text("""
            SELECT intent_id, leg_ordinal, instrument_key, side, units, price, book_sequence
            FROM paper_fills WHERE session_id=:trial ORDER BY intent_id,leg_ordinal
            """),
            {"trial": trial_id},
        ).all()
        account["fills"] = [[str(value) for value in row] for row in fills]
        return account

    def exercise() -> None:
        nonlocal trial_path
        preflight = client.post(f"{base}/preflight", json=definition)
        assert preflight.status_code == 200 and preflight.json()["ready"], preflight.text
        headers = {"Idempotency-Key": f"{run_key}-create"}
        created = client.post(base, json=definition, headers=headers)
        assert created.status_code == 201, created.text
        assert client.post(base, json=definition, headers=headers).json() == created.json()
        trial = created.json()
        path = f"{base}/{trial['id']}"
        trial_path = path

        def wait_for_receipt(command_id: str) -> dict[str, Any]:
            receipt: dict[str, Any] = {}

            def settled() -> bool:
                current = client.get(f"/api/v1/live-trial-commands/{command_id}")
                assert current.status_code == 200, current.text
                receipt.update(current.json())
                return bool(receipt["status"] != "PENDING")

            wait_for(settled)
            return receipt

        def apply_command(command: str, revision: int) -> None:
            for attempt in range(5):
                body = {"command": command, "expected_revision": revision}
                key = {"Idempotency-Key": f"{run_key}-{command}-{attempt}"}
                response = client.post(f"{path}/commands", json=body, headers=key)
                if response.status_code == 202:
                    accepted = response.json()
                    assert accepted["status"] == "PENDING", accepted
                    receipt = wait_for_receipt(accepted["id"])
                    if receipt["status"] == "APPLIED":
                        assert receipt["barrier_sequence"] > 0
                        # Reusing the successful request must return the same receipt.
                        retry = client.post(f"{path}/commands", json=body, headers=key)
                        assert retry.status_code == 202 and retry.json() == receipt, retry.text
                        return
                    assert receipt["status"] == "REJECTED", receipt
                    assert receipt["result"]["reason"] == "STALE_REVISION", receipt
                else:
                    assert response.status_code == 409, response.text
                    assert response.json()["error"]["message"] == "Session revision is stale"
                revision = client.get(path).json()["revision"]
            raise AssertionError(f"Fixture {command} could not obtain a current revision")

        apply_command("START", trial["revision"])

        revision: int | None = None

        if hold_position:

            def opened() -> bool:
                nonlocal original_lease
                response = client.get(f"{path}/report")
                assert response.status_code == 200, response.text
                paper = response.json()["paper"]
                if paper is None or paper["open_positions"] == 0:
                    return False
                assert paper["open_positions"] == 1 and paper["closed_positions"] == 0
                assert paper["reconciled"] and Decimal(paper["cash"]) == Decimal("9595")
                trial_id = UUID(trial["id"])
                saved = saved_account(path, trial_id)
                assert len(saved["fills"]) == 2
                owner = connection.execute(
                    text("""
                    SELECT c.owner_uuid, c.fence, s.id, s.runtime_epoch
                    FROM live_trial_sessions t JOIN live_streams s ON s.id=t.current_stream_id
                    CROSS JOIN live_runtime_control c WHERE t.id=:trial AND c.id='primary'
                    """),
                    {"trial": trial_id},
                ).one()
                original_lease = RuntimeLease(owner[0], owner[1], owner[2], owner[3])
                # Simulate redelivery after the evaluator committed the basket
                # but its acknowledgement was lost.
                fill_cut = connection.execute(
                    text("SELECT max(book_sequence) FROM paper_fills WHERE session_id=:trial"),
                    {"trial": trial_id},
                ).scalar_one()
                with app.state.session_factory() as retry_session:
                    recorded = retry_session.get(LiveInputEvent, fill_cut)
                    assert recorded is not None
                    retry_event = as_envelope(recorded)
                evaluate_fixture_input(app.state.session_factory, original_lease, retry_event)
                assert saved_account(path, trial_id) == saved
                evidence.update(trial_id=trial["id"], cash=paper["cash"], saved=saved)
                evidence["filled_cut_retry_verified"] = True
                return True

            wait_for(opened)
            return

        def closed() -> bool:
            nonlocal revision
            response = client.get(f"{path}/report")
            assert response.status_code == 200, response.text
            report = response.json()
            paper = report["paper"]
            if paper is None or paper["closed_positions"] == 0:
                return False
            assert report["fixture_only"] and not report["actual_execution"]
            assert paper["closed_positions"] == 1 and paper["open_positions"] == 0
            assert paper["unresolved_positions"] == 0 and paper["reconciled"]
            assert Decimal(paper["cash"]) == Decimal("10140")
            assert Decimal(paper["realized_net"]) == Decimal("140")
            assert Decimal(paper["costs"]) == Decimal("10")
            revision = report["revision"]
            evidence.update(trial_id=trial["id"], paper=paper)
            return True

        wait_for(closed)
        intents = client.get(f"{path}/intents").json()["items"]
        assert {row["action"]: row["state"] for row in intents} == {
            "ENTRY": "FILLED",
            "EXIT": "FILLED",
        }
        assert len(intents) == 2 and all(row["activation_sequence"] is not None for row in intents)
        ledger = client.get(f"{path}/ledger").json()["items"]
        assert sum(Decimal(row["amount"]) for row in ledger) == Decimal("140")
        assert revision is not None
        apply_command("PAUSE", revision)
        with Session(connection.engine) as session:
            replay = verify_saved_replay(session, UUID(trial["id"]))
        compared = replay["compared_decisions"]
        assert isinstance(compared, int) and compared >= 2, replay
        evidence["replay"] = replay
        paused = client.get(f"{path}/report").json()
        assert paused["state"] == "PAUSED"
        apply_command("STOP", paused["revision"])
        stopped = client.get(f"{path}/report").json()
        assert stopped["state"] == "STOPPED" and stopped["paper"] == paused["paper"]
        evidence["stop_retry_verified"] = True

    try:
        assert client.post(f"{base}/preflight", json=definition).status_code == 401
        client.headers["X-Fixture-Principal"] = "operator"
        if hold_position:
            run_process(
                connection, signal.SIGKILL, exercise=exercise, fixture_override="hold-position"
            )
            wait_for_lease_expiry(connection)
            assert trial_path is not None and original_lease is not None
            path, old_lease = trial_path, original_lease

            def verify_recovered() -> None:
                report = client.get(f"{path}/report").json()
                assert report["state"] == "PAUSED" and report["reason"] == "RECOVERY_REQUIRED"
                assert report["paper"]["reconciled"] and report["paper"]["cash"] == evidence["cash"]
                trial_id = UUID(str(evidence["trial_id"]))
                assert saved_account(path, trial_id) == evidence["saved"]
                gap = connection.execute(
                    text("""
                    SELECT q.continuity_impact FROM live_quality_intervals q
                    JOIN live_trial_sessions t ON t.current_stream_id=q.stream_id
                    WHERE t.id=:trial AND q.cause='RECOVERY_REQUIRED'
                    """),
                    {"trial": trial_id},
                ).scalar_one()
                assert gap == "CAPTURE_INTERRUPTED"
                ownership = PostgresOwnership(app.state.session_factory)
                try:
                    ownership.finish(old_lease, "FIXTURE_STALE_OWNER", None)
                except RuntimeLeaseError:
                    evidence.update(state=report["state"], gap=gap, stale_owner_fenced=True)
                else:
                    raise AssertionError("The stale owner was able to finalize its old stream")

            run_process(connection, signal.SIGTERM, exercise=verify_recovered)
        else:
            run_process(connection, signal.SIGTERM, exercise=exercise)
    finally:
        client.close()
        app.state.session_factory.kw["bind"].dispose()
    return evidence


def run_fixture_override(override: FixtureOverride) -> int:
    """Inject the selected fault at a deterministic synthetic timer boundary."""
    from app import live_runtime
    from app.db.models.live import LiveTrialSession
    from app.infrastructure.live.control_store import control_input

    class Scenario(live_runtime.FixtureScenario):
        def next(self) -> tuple[PendingInput, ...]:
            batch = super().next()
            if override != "stop-backlog" or not batch or self.trial_id is None:
                return batch
            if {item.instrument_key for item in batch} != {"FIXTURE|A", "FIXTURE|B"}:
                return batch
            # Persist STOP after the capture loop polls controls and before the
            # still-eligible option quotes are handed to the journal.
            with self.factory.begin() as session:
                trial = session.get(LiveTrialSession, self.trial_id)
                assert trial is not None and trial.state == "RUNNING"
                accept_command(
                    session,
                    session_id=trial.id,
                    principal="stop-backlog-fixture",
                    idempotency_key=f"{trial.id}:stop-backlog",
                    command="STOP",
                    expected_revision=trial.revision,
                    request_body={},
                )
            last = batch[-1]
            return tuple(
                replace(
                    item,
                    observed_at=last.observed_at,
                    ingress_monotonic_ns=last.ingress_monotonic_ns,
                )
                for item in batch * 32
            )

        def _timer(self, trial: LiveTrialSession, action: str) -> tuple[PendingInput, ...]:
            if override == "hold-position" and action == "exit":
                return ()
            batch = super()._timer(trial, action)
            if override == "clock-jump" and action == "entry":
                return tuple(
                    replace(item, observed_at=item.observed_at - timedelta(seconds=3))
                    for item in batch
                )
            return batch

    sys.argv[1:] = ["--fixture", "--hold"]

    def hold_activation(factory: sessionmaker[Session], lease: RuntimeLease) -> PendingInput | None:
        event = control_input(factory, lease)
        return (
            None
            if override == "hold-activation"
            and event is not None
            and event.kind == InputKind.INTENT_ACTIVATION
            else event
        )

    def hold_evaluation(
        factory: sessionmaker[Session], lease: RuntimeLease, event: InputEnvelope
    ) -> None:
        if (
            override == "hold-evaluation"
            and event.kind == InputKind.TIMER
            and event.payload.get("fixture_action") == "entry"
        ):
            Event().wait()  # The parent kills the child after observing the saved input.
        evaluate_fixture_input(factory, lease, event)

    append = PostgresInputStore.append

    def hold_journal(
        store: PostgresInputStore, batch: tuple[PendingInput, ...]
    ) -> tuple[InputEnvelope, ...]:
        if override == "hold-journal" and any(
            item.kind == InputKind.TIMER
            and json.loads(item.payload_json).get("fixture_action") == "entry"
            for item in batch
        ):
            Path(os.environ["STOCKBOT_FIXTURE_JOURNAL_BOUNDARY"]).touch(exist_ok=False)
            Event().wait()
        return append(store, batch)

    with (
        patch.object(live_runtime, "FixtureScenario", Scenario),
        patch.object(live_runtime, "control_input", hold_activation),
        patch.object(live_runtime, "evaluate_fixture_input", hold_evaluation),
        patch.object(PostgresInputStore, "append", hold_journal),
    ):
        return live_runtime.main()


def queue_fixture_trial(database_url: str, principal: str) -> UUID:
    definition = LiveTrialCreate.model_validate(prepare_fixture_definition())
    engine = create_engine(database_url)
    try:
        with Session(engine) as session, session.begin():
            trial = create_fixture_trial(session, definition.model_dump())
            trial_id = UUID(trial["id"])
            accept_command(
                session,
                session_id=trial_id,
                principal=principal,
                idempotency_key=uuid4().hex,
                command="START",
                expected_revision=trial["revision"],
                request_body={},
            )
        return trial_id
    finally:
        engine.dispose()


def verify_failed_fill(connection: Connection, database_url: str) -> dict[str, object]:
    """Fail the transaction after the fixture has written the entire basket."""
    trial_id = queue_fixture_trial(database_url, "atomic-fill-fixture")
    connection.execute(
        text("""
        CREATE FUNCTION fixture_reject_paper_cash() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'fixture paper account write failure' USING ERRCODE = '08006';
        END;
        $$
        """)
    )
    try:
        connection.execute(
            text("""
            CREATE TRIGGER fixture_reject_paper_cash AFTER UPDATE OF cash ON paper_accounts
            FOR EACH ROW WHEN (OLD.cash IS DISTINCT FROM NEW.cash)
            EXECUTE FUNCTION fixture_reject_paper_cash()
            """)
        )
        try:
            failed = subprocess.run(
                runtime_command("--hold"),
                timeout=15,
                capture_output=True,
                text=True,
                env=os.environ | {"STOCKBOT_ENV": "test"},
            )
            outcome = json.loads(failed.stdout)
            assert failed.returncode == 1 and outcome["finalized"], outcome
            assert outcome["status"] == "DATABASE_UNAVAILABLE", outcome
        finally:
            connection.execute(text("DROP TRIGGER fixture_reject_paper_cash ON paper_accounts"))
    finally:
        connection.execute(text("DROP FUNCTION fixture_reject_paper_cash()"))

    state, cash, intents, fills, positions, ledger = connection.execute(
        text("""
        SELECT t.state, a.cash,
          (SELECT count(*) FROM paper_intents i WHERE i.session_id=t.id AND i.state='CANCELLED'),
          (SELECT count(*) FROM paper_fills f WHERE f.session_id=t.id),
          (SELECT count(*) FROM paper_positions p WHERE p.session_id=t.id),
          (SELECT count(*) FROM paper_ledger_entries l WHERE l.session_id=t.id)
        FROM live_trial_sessions t JOIN paper_accounts a ON a.session_id=t.id WHERE t.id=:trial
        """),
        {"trial": trial_id},
    ).one()
    assert (state, cash, intents, fills, positions, ledger) == (
        "PAUSED",
        Decimal("10000"),
        1,
        0,
        0,
        0,
    )
    return {"trial_id": str(trial_id), "state": state, "cash": str(cash), "fills": fills}


def verify_clock_jump(connection: Connection, database_url: str) -> dict[str, object]:
    trial_id = queue_fixture_trial(database_url, "clock-discontinuity-fixture")
    stopped = subprocess.run(
        runtime_command(fixture_override="clock-jump"),
        timeout=15,
        capture_output=True,
        text=True,
        env=os.environ | {"STOCKBOT_ENV": "test"},
    )
    outcome = json.loads(stopped.stdout)
    assert stopped.returncode == 1 and outcome["finalized"], outcome
    assert outcome["status"] == "CLOCK_DISCONTINUITY", outcome
    state, reason, cursor, timer_cut, decisions, intents = connection.execute(
        text("""
        SELECT t.state, t.reason, t.cursor,
          (SELECT sequence FROM live_input_events e WHERE e.stream_id=t.current_stream_id
            AND e.kind='TIMER' AND e.payload->>'fixture_action'='entry'),
          (SELECT count(*) FROM live_decisions d WHERE d.session_id=t.id),
          (SELECT count(*) FROM paper_intents i WHERE i.session_id=t.id)
        FROM live_trial_sessions t WHERE t.id=:trial
        """),
        {"trial": trial_id},
    ).one()
    assert (state, reason, decisions, intents) == ("PAUSED", "CLOCK_DISCONTINUITY", 0, 0)
    assert cursor < timer_cut, (cursor, timer_cut)
    gap = connection.execute(
        text("""
        SELECT continuity_impact FROM live_quality_intervals
        WHERE stream_id=:stream AND cause='CLOCK_DISCONTINUITY'
        """),
        {"stream": UUID(outcome["stream_id"])},
    ).scalar_one()
    assert gap == "CAPTURE_INTERRUPTED"
    return {"trial_id": str(trial_id), "state": state, "timer_cut": timer_cut, "gap": gap}


def verify_stop_backlog(connection: Connection, database_url: str) -> dict[str, object]:
    trial_id = queue_fixture_trial(database_url, "stop-backlog-fixture")
    evidence: dict[str, object] = {}

    def stopped() -> bool:
        row = connection.execute(
            text("""
            SELECT t.state, c.barrier_sequence, c.applied_at - c.accepted_at,
              (SELECT count(*) FROM live_input_events e
               WHERE e.stream_id=t.current_stream_id AND e.sequence<c.barrier_sequence
                 AND e.kind='QUOTE_PATCH' AND e.instrument_key IN ('FIXTURE|A','FIXTURE|B')),
              (SELECT count(*) FROM paper_fills f WHERE f.session_id=t.id),
              (SELECT count(*) FROM paper_intents i WHERE i.session_id=t.id AND i.state='CANCELLED')
            FROM live_trial_sessions t JOIN live_trial_commands c ON c.session_id=t.id
            WHERE t.id=:trial AND c.command='STOP' AND c.status='APPLIED'
            """),
            {"trial": trial_id},
        ).one_or_none()
        if row is None:
            return False
        state, barrier, elapsed, queued, fills, cancelled = row
        assert (state, queued, fills, cancelled) == ("STOPPED", 64, 0, 1), row
        assert timedelta(0) < elapsed <= timedelta(seconds=1), row
        evidence.update(
            trial_id=str(trial_id),
            state=state,
            barrier_sequence=barrier,
            queued_quotes=queued,
            fills=fills,
            apply_seconds=elapsed.total_seconds(),
        )
        return True

    outcome = run_process(
        connection,
        signal.SIGTERM,
        exercise=lambda: wait_for(stopped),
        fixture_override="stop-backlog",
    )
    assert outcome["finalized"]
    return evidence


def verify_unsettled_expiry(connection: Connection, database_url: str) -> dict[str, object]:
    """Evaluate an explicit post-expiry fixture input using the runtime's fenced writer."""
    trial_id = queue_fixture_trial(database_url, "unsettled-expiry-fixture")
    engine = create_engine(database_url)
    factory = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    evidence: dict[str, object] = {}

    def exercise() -> None:
        def opened() -> bool:
            return bool(
                connection.execute(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM paper_positions WHERE session_id=:trial AND status='OPEN')"
                    ),
                    {"trial": trial_id},
                ).scalar_one()
            )

        wait_for(opened)
        owner, fence, stream, epoch, expiry = connection.execute(
            text("""
            SELECT c.owner_uuid, c.fence, s.id, s.runtime_epoch, max(i.expiry)
            FROM live_trial_sessions t JOIN live_streams s ON s.id=t.current_stream_id
            JOIN live_policy_instruments m
              ON m.policy_id=CAST(t.definition->'policies'->'INSTRUMENT_MANIFEST'->>'id' AS uuid)
            JOIN live_instrument_snapshots i ON i.id=m.instrument_snapshot_id
            CROSS JOIN live_runtime_control c WHERE t.id=:trial AND c.id='primary'
            GROUP BY c.owner_uuid, c.fence, s.id, s.runtime_epoch
            """),
            {"trial": trial_id},
        ).one()
        observed = datetime.combine(expiry + timedelta(days=1), wall_time.min, EXCHANGE_ZONE)
        store = PostgresInputStore(factory, owner=owner, fence=fence, stream=stream, epoch=epoch)
        (event,) = store.append(
            (
                PendingInput(
                    kind=InputKind.MARKET_STATUS,
                    origin=InputOrigin.SYSTEM,
                    observed_at=observed,
                    ingress_monotonic_ns=time.monotonic_ns(),
                    connection_generation=1,
                    payload_json=canonical_json({"segment_status": {"FIXTURE": "CLOSED"}}),
                    quality=("FIXTURE_ONLY",),
                    system_event_key=f"{trial_id}:expiry-without-settlement",
                ),
            )
        )
        evaluate_fixture_input(factory, RuntimeLease(owner, fence, stream, epoch), event)
        result = connection.execute(
            text("""
            SELECT p.status, p.exit_intent_id, p.realized_net, a.cash, t.cursor,
              (SELECT count(*) FROM paper_fills f WHERE f.session_id=t.id),
              (SELECT count(*) FROM paper_ledger_entries e WHERE e.session_id=t.id)
            FROM live_trial_sessions t JOIN paper_positions p ON p.session_id=t.id
            JOIN paper_accounts a ON a.session_id=t.id WHERE t.id=:trial
            """),
            {"trial": trial_id},
        ).one()
        assert tuple(result) == ("UNRESOLVED", None, None, Decimal("9595"), event.sequence, 2, 3)
        evidence.update(trial_id=str(trial_id), expiry_cut=event.sequence, position="UNRESOLVED")

    try:
        assert run_process(
            connection, signal.SIGTERM, exercise=exercise, fixture_override="hold-position"
        )["finalized"]
    finally:
        engine.dispose()
    return evidence


def verify_unactivated_intent_recovery(
    connection: Connection, database_url: str
) -> dict[str, object]:
    trial_id = queue_fixture_trial(database_url, "unactivated-intent-recovery-fixture")

    def pending() -> bool:
        return bool(
            connection.execute(
                text("""
            SELECT EXISTS (SELECT 1 FROM paper_intents
            WHERE session_id=:trial AND state='PENDING_ACTIVATION' AND activation_sequence IS NULL)
            """),
                {"trial": trial_id},
            ).scalar_one()
        )

    run_process(
        connection,
        signal.SIGKILL,
        exercise=lambda: wait_for(pending),
        fixture_override="hold-activation",
    )
    wait_for_lease_expiry(connection)

    def check_recovered() -> None:
        result = connection.execute(
            text("""
            SELECT t.state, i.state, i.reason, i.activation_sequence, a.cash,
              (SELECT count(*) FROM live_input_events e
               WHERE e.system_event_key='intent-activation:' || CAST(i.id AS text)),
              (SELECT count(*) FROM paper_fills f WHERE f.session_id=t.id)
            FROM live_trial_sessions t JOIN paper_intents i ON i.session_id=t.id
            JOIN paper_accounts a ON a.session_id=t.id WHERE t.id=:trial
            """),
            {"trial": trial_id},
        ).one()
        assert tuple(result) == (
            "PAUSED",
            "CANCELLED",
            "RECOVERY_REQUIRED",
            None,
            Decimal("10000"),
            0,
            0,
        )

    assert run_process(connection, signal.SIGTERM, exercise=check_recovered)["finalized"]
    return {"trial_id": str(trial_id), "state": "PAUSED", "intent": "CANCELLED", "fills": 0}


def verify_unevaluated_input_recovery(
    connection: Connection, database_url: str
) -> dict[str, object]:
    trial_id = queue_fixture_trial(database_url, "unevaluated-input-recovery-fixture")
    timer_cut: int | None = None
    snapshot_query = text("""
        SELECT t.state, t.reason, t.cursor, e.sequence, a.cash,
          (SELECT count(*) FROM live_decisions d WHERE d.session_id=t.id),
          (SELECT count(*) FROM paper_intents i WHERE i.session_id=t.id),
          (SELECT count(*) FROM paper_fills f WHERE f.session_id=t.id)
        FROM live_trial_sessions t JOIN paper_accounts a ON a.session_id=t.id
        JOIN live_input_events e ON e.stream_id=t.current_stream_id
        WHERE t.id=:trial AND e.kind='TIMER' AND e.payload->>'fixture_action'='entry'
        """)

    def committed() -> bool:
        nonlocal timer_cut
        row = connection.execute(snapshot_query, {"trial": trial_id}).one_or_none()
        if row is None:
            return False
        state, _, cursor, cut, cash, decisions, intents, fills = row
        assert state == "RUNNING" and cursor < cut
        assert (cash, decisions, intents, fills) == (Decimal("10000"), 0, 0, 0)
        timer_cut = cut
        return True

    with patch.dict(os.environ, {"STOCKBOT_ENV": "test"}):
        code, cause = supervise(runtime_command(fixture_override="hold-evaluation"), stop=Event())
    assert (code, cause) == (-signal.SIGKILL, "REDUCER_TIMEOUT")
    assert committed()
    wait_for_lease_expiry(connection)

    def check_recovered() -> None:
        state, reason, cursor, cut, cash, decisions, intents, fills = connection.execute(
            snapshot_query, {"trial": trial_id}
        ).one()
        assert (state, reason) == ("PAUSED", "RECOVERY_REQUIRED")
        assert cursor < cut and cut == timer_cut
        assert (cash, decisions, intents, fills) == (Decimal("10000"), 0, 0, 0)

    assert run_process(connection, signal.SIGTERM, exercise=check_recovered)["finalized"]
    return {
        "trial_id": str(trial_id),
        "state": "PAUSED",
        "timer_cut": timer_cut,
        "decisions": 0,
        "watchdog": cause,
    }


def verify_unjournaled_input_recovery(
    connection: Connection, database_url: str
) -> dict[str, object]:
    trial_id = queue_fixture_trial(database_url, "unjournaled-input-recovery-fixture")
    snapshot_query = text("""
        SELECT t.state, t.reason, a.cash,
          (SELECT count(*) FROM live_input_events e WHERE e.stream_id=t.current_stream_id
              AND e.kind='TIMER' AND e.payload->>'fixture_action'='entry'),
          (SELECT count(*) FROM live_decisions d WHERE d.session_id=t.id),
          (SELECT count(*) FROM paper_intents i WHERE i.session_id=t.id),
          (SELECT count(*) FROM live_quality_intervals q
              WHERE q.stream_id=t.current_stream_id AND q.cause='RECOVERY_REQUIRED')
        FROM live_trial_sessions t JOIN paper_accounts a ON a.session_id=t.id WHERE t.id=:trial
        """)

    def snapshot() -> tuple[object, ...]:
        return tuple(connection.execute(snapshot_query, {"trial": trial_id}).one())

    with TemporaryDirectory(prefix="stockbot-journal-fixture-") as directory:
        marker = Path(directory) / "boundary"

        def check_before_death() -> None:
            wait_for(marker.is_file)
            assert snapshot() == ("RUNNING", None, Decimal("10000"), 0, 0, 0, 0)

        with patch.dict(os.environ, {"STOCKBOT_FIXTURE_JOURNAL_BOUNDARY": str(marker)}):
            run_process(
                connection,
                signal.SIGKILL,
                exercise=check_before_death,
                fixture_override="hold-journal",
            )
    wait_for_lease_expiry(connection)

    def check_recovered() -> None:
        assert snapshot() == ("PAUSED", "RECOVERY_REQUIRED", Decimal("10000"), 0, 0, 0, 1)

    assert run_process(connection, signal.SIGTERM, exercise=check_recovered)["finalized"]
    return {"trial_id": str(trial_id), "state": "PAUSED", "saved_timers": 0, "recovery_gap": True}


def main() -> None:
    database_url = os.environ["STOCKBOT_TEST_DATABASE_URL"]
    engine = create_engine(database_url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as connection:
            terminated = run_process(connection, signal.SIGTERM)
            assert terminated["status"] == "OPERATOR_SHUTDOWN" and terminated["finalized"]
            assert terminated["journal_rows"] == 3
            assert connection.execute(
                text("SELECT owner_uuid IS NULL FROM live_runtime_control WHERE id = 'primary'")
            ).scalar_one()
            run_process(connection, signal.SIGKILL)
            assert connection.execute(text("SELECT count(*) FROM live_decisions")).scalar_one() == 0

            wait_for_lease_expiry(connection)
            resumed = run_process(connection, signal.SIGTERM)
            assert resumed["finalized"]
            causes = (
                connection.execute(
                    text("SELECT cause FROM live_quality_intervals ORDER BY start_sequence")
                )
                .scalars()
                .all()
            )
            assert causes == ["OPERATOR_SHUTDOWN", "RECOVERY_REQUIRED", "OPERATOR_SHUTDOWN"]
            connection.execute(
                text("""
                CREATE FUNCTION fixture_reject_quote_write() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF NEW.kind = 'QUOTE_PATCH' THEN
                        RAISE EXCEPTION 'fixture journal write failure' USING ERRCODE = '08006';
                    END IF;
                    RETURN NEW;
                END;
                $$
            """)
            )
            connection.execute(
                text("""
                CREATE TRIGGER fixture_reject_quote_write
                BEFORE INSERT ON live_input_events
                FOR EACH ROW EXECUTE FUNCTION fixture_reject_quote_write()
            """)
            )
            try:
                injected = subprocess.run(
                    runtime_command(),
                    timeout=10,
                    capture_output=True,
                    text=True,
                    env=os.environ | {"STOCKBOT_ENV": "test"},
                )
                outcome = json.loads(injected.stdout)
                assert injected.returncode == 1
                assert outcome["status"] == "DATABASE_UNAVAILABLE" and outcome["finalized"]
                assert outcome["journal_rows"] == 1
                assert outcome["progress"]["evaluation_sequence"] == 0
            finally:
                connection.execute(
                    text("DROP TRIGGER fixture_reject_quote_write ON live_input_events")
                )
                connection.execute(text("DROP FUNCTION fixture_reject_quote_write()"))
            paper_lifecycle = verify_paper_lifecycle(connection, database_url)
            held_position_recovery = verify_paper_lifecycle(
                connection, database_url, hold_position=True
            )
            failed_fill = verify_failed_fill(connection, database_url)
            clock_jump = verify_clock_jump(connection, database_url)
            stop_backlog = verify_stop_backlog(connection, database_url)
            unsettled_expiry = verify_unsettled_expiry(connection, database_url)
            unactivated_intent_recovery = verify_unactivated_intent_recovery(
                connection, database_url
            )
            unevaluated_input_recovery = verify_unevaluated_input_recovery(connection, database_url)
            unjournaled_input_recovery = verify_unjournaled_input_recovery(connection, database_url)
            print(
                json.dumps(
                    {
                        "sigterm": terminated,
                        "restart_after_sigkill": resumed,
                        "failed_commit": outcome,
                        "paper_lifecycle": paper_lifecycle,
                        "held_position_recovery": held_position_recovery,
                        "failed_fill": failed_fill,
                        "clock_jump": clock_jump,
                        "stop_backlog": stop_backlog,
                        "unsettled_expiry": unsettled_expiry,
                        "unactivated_intent_recovery": unactivated_intent_recovery,
                        "unevaluated_input_recovery": unevaluated_input_recovery,
                        "unjournaled_input_recovery": unjournaled_input_recovery,
                    }
                ),
                flush=True,
            )
    finally:
        engine.dispose()


if __name__ == "__main__":
    if sys.argv[1:] == ["--hold-position-fixture"]:
        raise SystemExit(run_fixture_override("hold-position"))
    if sys.argv[1:] == ["--hold-activation-fixture"]:
        raise SystemExit(run_fixture_override("hold-activation"))
    if sys.argv[1:] == ["--hold-evaluation-fixture"]:
        raise SystemExit(run_fixture_override("hold-evaluation"))
    if sys.argv[1:] == ["--hold-journal-fixture"]:
        raise SystemExit(run_fixture_override("hold-journal"))
    if sys.argv[1:] == ["--clock-jump-fixture"]:
        raise SystemExit(run_fixture_override("clock-jump"))
    if sys.argv[1:] == ["--stop-backlog-fixture"]:
        raise SystemExit(run_fixture_override("stop-backlog"))
    main()
