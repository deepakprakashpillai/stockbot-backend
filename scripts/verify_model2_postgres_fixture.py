"""Verify persisted Model 2 staging, activation, entry and exit using synthetic inputs."""

import json
import os
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from time import monotonic_ns
from typing import Any
from uuid import UUID, uuid4

from fastapi import Request
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.api.v1.live_trials import report as trial_report
from app.application.live.evidence_export import write_evidence
from app.application.live.ingestion import PendingInput
from app.application.live.model2_checkpoint import CHECKPOINT_VERSION, Model2Checkpoint
from app.application.live.model2_execution import PaperAttempt
from app.application.live.model2_paper import Model2PaperAccount
from app.application.live.model2_signal_measurement import measure_signal_to_basket
from app.application.live.model2_signals import select_entry
from app.application.live.ownership import RuntimeLease
from app.cli.export_live_evidence import evidence_rows
from app.db.models.algorithms import Algorithm, AlgorithmVersion
from app.db.models.live import LivePolicy, LiveTrialSession
from app.db.repositories.live import accept_command, apply_command, create_trial
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.metadata import InstrumentRequirement
from app.domain.live.trial import TrialMode
from app.domain.live.values import canonical_hash, canonical_json
from app.domain.model2.calendar import Model2Calendar, Model2Session, WeeklyCycle
from app.domain.model2.execution import ALGORITHM_CODE_VERSION, ALGORITHM_KEY
from app.domain.model2.market import EXCHANGE_ZONE, Model2Contract, OptionType, Provenance
from app.domain.model2.risk import RiskState
from app.infrastructure.live.input_store import PostgresInputStore
from app.infrastructure.live.model2_dispatch import Model2Dispatch, Model2EntryInputs
from app.infrastructure.live.ownership_store import PostgresOwnership
from app.infrastructure.live.upstox.instrument_store import stage_manifest
from app.infrastructure.live.upstox.metadata import DatedInstrument
from scripts.verify_live_pilot import verify as verify_pilot_ledger

ENTRY_AT = datetime(2026, 11, 23, 9, 50, tzinfo=UTC)
EXIT_AT = ENTRY_AT + timedelta(hours=23, minutes=10)
CAPITAL = Decimal(500000)
PROVENANCE = Provenance("synthetic", "a" * 64)


def pending(
    at: datetime,
    kind: InputKind,
    body: dict[str, Any],
    *,
    origin: InputOrigin = InputOrigin.SYSTEM,
    key: str | None = None,
    event_key: str | None = None,
    source_at: datetime | None = None,
) -> PendingInput:
    return PendingInput(
        kind,
        origin,
        at,
        monotonic_ns(),
        1,
        canonical_json(body),
        key,
        source_at,
        event_key,
        ("FIXTURE_ONLY",),
    )


def fixture_trial(session: Session, options: tuple[DatedInstrument, ...]) -> LiveTrialSession:
    session.add(
        Algorithm(
            key=ALGORITHM_KEY,
            display_name="Model 2 synthetic fixture",
            description="Disposable PostgreSQL verification",
            code_version=ALGORITHM_CODE_VERSION,
            schema_version=1,
            schema_hash=canonical_hash({}),
        )
    )
    session.flush()
    version = AlgorithmVersion(
        algorithm_key=ALGORITHM_KEY,
        version_number=1,
        name="Synthetic only",
        code_version=ALGORITHM_CODE_VERSION,
        schema_version=1,
        parameters={},
        creator_context={"scope": "SYNTHETIC_POSTGRES"},
    )
    session.add(version)
    registry = {}
    for kind in ("FEATURE", "CALENDAR", "PAPER"):
        body = {"scope": "SYNTHETIC_POSTGRES", "kind": kind}
        row = LivePolicy(
            kind=kind,
            version="fixture-1",
            body=body,
            body_hash=canonical_hash(body),
            fixture_only=True,
        )
        session.add(row)
        registry[kind] = row
    session.flush()
    manifest = stage_manifest(
        session, options, selection_reference="model2-postgres-fixture", fixture_only=True
    )
    return create_trial(
        session,
        mode=TrialMode.PAPER,
        algorithm_version_id=version.id,
        feature_policy_id=registry["FEATURE"].id,
        calendar_policy_id=registry["CALENDAR"].id,
        paper_policy_id=registry["PAPER"].id,
        instrument_manifest_id=manifest.id,
        starting_capital=CAPITAL,
        algorithm_snapshot={
            "artifact_digest": canonical_hash("model2-postgres-fixture"),
            "fixture_only": True,
        },
    )


def exercise(factory: sessionmaker[Session], lease: RuntimeLease) -> dict[str, object]:
    entry, expiry = ENTRY_AT.date(), EXIT_AT.date()
    cycle = WeeklyCycle(expiry, entry, "READY")
    options: list[DatedInstrument] = []
    contracts: dict[tuple[date, int, str], Model2Contract] = {}
    fixture_legs: tuple[tuple[str, int, OptionType], ...] = (
        ("short_call", 25250, "CE"),
        ("wing_call", 25450, "CE"),
        ("short_put", 24750, "PE"),
        ("wing_put", 24550, "PE"),
    )
    for role, strike, kind in fixture_legs:
        key = f"FIXTURE|{role}"
        lot, tick = 65, Decimal("0.05")
        requirement = InstrumentRequirement(
            key, role, "NSE", kind, role, expiry, "FIXTURE|SPOT", Decimal(1)
        )
        options.append(
            DatedInstrument(
                requirement,
                entry,
                ENTRY_AT,
                "FIXTURE",
                lot,
                tick,
                canonical_json({"fixture_only": True, "key": key}),
            )
        )
        contracts[expiry, strike, kind] = Model2Contract(
            key, key, expiry, strike, kind, lot, tick, PROVENANCE
        )

    class Lookup:
        def contract(self, expiry: date, strike: int, option_type: str) -> Model2Contract | None:
            return contracts.get((expiry, strike, option_type))

    store = PostgresInputStore(
        factory, owner=lease.owner, fence=lease.fence, stream=lease.stream, epoch=lease.epoch
    )
    calendar = Model2Calendar(
        "synthetic",
        entry,
        expiry,
        tuple(Model2Session(day, "NORMAL", time(9, 15), time(15, 30)) for day in (entry, expiry)),
        (expiry,),
        PROVENANCE,
        "fixture",
    )
    with factory.begin() as session:
        trial = fixture_trial(session, tuple(options))
        trial_id = trial.id
        command = accept_command(
            session,
            session_id=trial_id,
            principal="model2-postgres-fixture",
            idempotency_key=str(uuid4()),
            command="START",
            expected_revision=0,
            request_body={},
        )
        command_id = command.id
    (barrier,) = store.append(
        (
            pending(
                ENTRY_AT,
                InputKind.COMMAND_BARRIER,
                {"command_id": str(command_id)},
                origin=InputOrigin.OPERATOR,
            ),
        )
    )
    account, error = Model2PaperAccount(RiskState(CAPITAL)).start_cycle(cycle)
    assert error is None
    with factory.begin() as session:
        assert (
            apply_command(
                session,
                owner=lease.owner,
                fence=lease.fence,
                command_id=command_id,
                barrier_sequence=barrier.sequence,
            ).status
            == "APPLIED"
        )
        trial = session.get_one(LiveTrialSession, trial_id)
        trial.state = "WARMING"
        trial.revision += 1
        session.flush()
        trial.state = "RUNNING"
        trial.revision += 1
        trial.checkpoint = Model2Checkpoint(account, None).snapshot()
        trial.checkpoint_hash = canonical_hash(trial.checkpoint)
        trial.checkpoint_version = CHECKPOINT_VERSION
        session.execute(
            text(
                "INSERT INTO paper_accounts(session_id, starting_capital, cash) VALUES (:id,:cash,:cash)"
            ),
            {"id": trial_id, "cash": CAPITAL},
        )

    spot, vix, signal_cut = store.append(
        (
            *(
                pending(
                    ENTRY_AT,
                    InputKind.BAR_FINAL,
                    {
                        "start": (ENTRY_AT - timedelta(minutes=5)).isoformat(),
                        "end": ENTRY_AT.isoformat(),
                        "close": price,
                        "fidelity": "PROVIDER_COMPLETE",
                    },
                    origin=InputOrigin.REST_HISTORY,
                    key=key,
                    source_at=ENTRY_AT,
                )
                for key, price in (("FIXTURE|SPOT", "25000"), ("FIXTURE|VIX", "16"))
            ),
            pending(ENTRY_AT, InputKind.TIMER, {"trial_id": str(trial_id), "purpose": "ENTRY"}),
        )
    )
    signal = select_entry(
        cycle,
        signal_cut,
        spot=spot,
        vix=vix,
        spot_key="FIXTURE|SPOT",
        vix_key="FIXTURE|VIX",
        contracts=Lookup(),
    )
    assert signal.decision.selection is not None, signal.decision
    dispatch = Model2Dispatch(
        factory,
        lease,
        trial_id,
        calendar,
        "NSE_FO",
        entry_inputs=Model2EntryInputs(
            "FIXTURE|SPOT", "FIXTURE|VIX", Lookup(), timedelta(seconds=30)
        ),
    )

    def activate(cut: InputEnvelope, identity: UUID) -> PaperAttempt:
        with factory() as session:
            value = session.execute(
                text(
                    "SELECT state,activation_sequence FROM paper_intents WHERE session_id=:trial AND id=:id"
                ),
                {"trial": trial_id, "id": identity},
            ).one()
            assert tuple(value) == ("PENDING_ACTIVATION", None)
        assert not dispatch.due(now=cut.available_at - timedelta(microseconds=1))
        (event,) = store.append(dispatch.due(now=cut.available_at))
        assert not dispatch.due(now=cut.available_at)
        assert dispatch.evaluate(event)
        assert not dispatch.evaluate(event)
        with factory() as session:
            value = session.execute(
                text(
                    "SELECT state,activation_sequence FROM paper_intents WHERE session_id=:trial AND id=:id"
                ),
                {"trial": trial_id, "id": identity},
            ).one()
            assert tuple(value) == ("ACTIVE", event.sequence)
            state = dispatch._restore(session, session.get_one(LiveTrialSession, trial_id))
            assert state.pending is None and state.attempt is not None
            return state.attempt

    def price_attempt(
        at: datetime, attempt: PaperAttempt, signal: InputEnvelope, *, closing: bool
    ) -> None:
        records = [
            pending(
                at,
                InputKind.MARKET_STATUS,
                {"segment_status": {"NSE_FO": "NORMAL_OPEN"}},
                origin=InputOrigin.WS_UPDATE,
            )
        ]
        for leg in attempt.basket.legs:
            if closing:
                bid, ask = ("7", "8") if leg.side.value == "BUY" else ("3", "4")
            else:
                bid, ask = ("15", "16") if leg.side.value == "SELL" else ("4", "5")
            records.append(
                pending(
                    at,
                    InputKind.QUOTE_PATCH,
                    {
                        "fields": {
                            "bid_price": bid,
                            "ask_price": ask,
                            "bid_units": leg.units,
                            "ask_units": leg.units,
                        }
                    },
                    origin=InputOrigin.WS_UPDATE,
                    key=leg.key,
                )
            )
        recorded = store.append(tuple(records))
        first = recorded[-1]
        session_day = calendar.session(at.astimezone(EXCHANGE_ZONE).date())
        assert session_day is not None and session_day.opens_at and session_day.closes_at
        observation = measure_signal_to_basket(
            signal,
            attempt.basket.legs,
            recorded,
            quote_age=attempt.basket.max_quote_age,
            market_window=(
                datetime.combine(session_day.session_date, session_day.opens_at, EXCHANGE_ZONE),
                datetime.combine(session_day.session_date, session_day.closes_at, EXCHANGE_ZONE),
            ),
            segment="NSE_FO",
            entry_deadline=attempt.basket.entry_deadline,
        )
        assert observation.status == "OBSERVED"
        assert observation.qualifying_sequence == first.sequence
        assert observation.elapsed == first.available_at - signal.available_at
        assert dispatch.evaluate(first)
        (later,) = store.append(
            (
                pending(
                    at + timedelta(seconds=1),
                    InputKind.TIMER,
                    {"trial_id": str(trial_id), "purpose": "RECHECK"},
                ),
            )
        )
        if not closing:
            with factory.begin() as session:
                session.execute(
                    text("""
                    CREATE FUNCTION reject_model2_cash_fixture() RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN RAISE EXCEPTION 'Model 2 fixture cash update rejected' USING ERRCODE = '23514'; END;
                    $$
                """)
                )
                session.execute(
                    text("""
                    CREATE TRIGGER reject_model2_cash_fixture AFTER UPDATE OF cash ON paper_accounts
                    FOR EACH ROW EXECUTE FUNCTION reject_model2_cash_fixture()
                """)
                )
            try:
                dispatch.evaluate(later)
            except IntegrityError as exc:
                assert "Model 2 fixture cash update rejected" in str(exc.orig)
            else:
                raise AssertionError("Fixture cash write unexpectedly succeeded")
            finally:
                with factory.begin() as session:
                    session.execute(
                        text("DROP TRIGGER reject_model2_cash_fixture ON paper_accounts")
                    )
                    session.execute(text("DROP FUNCTION reject_model2_cash_fixture()"))
            with factory() as session:
                rolled_back = session.execute(
                    text("""
                    SELECT t.cursor, a.cash, i.state,
                      (SELECT count(*) FROM paper_fills f WHERE f.session_id=t.id),
                      (SELECT count(*) FROM live_decisions d WHERE d.session_id=t.id
                       AND d.decision_type='PAPER_OPENED')
                    FROM live_trial_sessions t JOIN paper_accounts a ON a.session_id=t.id
                    JOIN paper_intents i ON i.session_id=t.id AND i.state='ACTIVE' WHERE t.id=:trial
                """),
                    {"trial": trial_id},
                ).one()
                assert tuple(rolled_back) == (first.sequence, CAPITAL, "ACTIVE", 0, 0)
        assert dispatch.evaluate(later)
        assert not dispatch.evaluate(later), "A committed outcome must not dispatch twice"

    deadline = ENTRY_AT + timedelta(minutes=1)
    expired_id = dispatch.stage_intent(
        signal_cut, signal, quote_age=timedelta(seconds=30), expires_at=deadline
    )
    assert expired_id is not None
    (late_activation,) = store.append(dispatch.due(now=deadline))
    assert dispatch.evaluate(late_activation)
    with factory() as session:
        expired = session.execute(
            text("""
            SELECT state,reason,activation_sequence FROM paper_intents WHERE session_id=:trial AND id=:intent
        """),
            {"trial": trial_id, "intent": expired_id},
        ).one()
        assert tuple(expired) == ("EXPIRED", "ACTIVATION_WINDOW_ELAPSED", None)
        state = dispatch._restore(session, session.get_one(LiveTrialSession, trial_id))
        assert state.pending is None and state.attempt is None and state.account.position is None

    retry_at = ENTRY_AT + timedelta(minutes=5)
    (retry_cut,) = store.append(
        (pending(retry_at, InputKind.TIMER, {"trial_id": str(trial_id), "purpose": "ENTRY"}),)
    )
    assert dispatch.evaluate(retry_cut)
    assert not dispatch.evaluate(retry_cut)
    with factory() as session:
        state = dispatch._restore(session, session.get_one(LiveTrialSession, trial_id))
        assert state.pending is not None
        assert state.pending.source == retry_cut
        retry_id = state.pending.id
    opened = activate(retry_cut, retry_id)
    price_attempt(retry_at, opened, retry_cut, closing=False)
    with factory() as session:
        account = dispatch._restore(session, session.get_one(LiveTrialSession, trial_id)).account
        assert account.position is not None and account.position.entry.cash_flow() == Decimal(1300)

    (exit_cut,) = store.append(dispatch.due(now=EXIT_AT))
    assert exit_cut.payload["purpose"] == "TIME_EXIT"
    assert dispatch.evaluate(exit_cut)
    assert not dispatch.evaluate(exit_cut)
    with factory() as session:
        state = dispatch._restore(session, session.get_one(LiveTrialSession, trial_id))
        assert state.pending is not None
        assert state.pending.source == exit_cut
        exit_id = state.pending.id
    closed = activate(exit_cut, exit_id)
    alert_at = EXIT_AT + timedelta(minutes=5, microseconds=1)
    assert not dispatch.due(now=alert_at - timedelta(microseconds=1))
    (alert,) = store.append(dispatch.due(now=alert_at))
    assert alert.payload["purpose"] == "EXIT_ALERT"
    assert dispatch.evaluate(alert)
    assert not dispatch.due(now=alert_at + timedelta(seconds=1))
    with factory() as session:
        checkpoint = dispatch._restore(session, session.get_one(LiveTrialSession, trial_id))
        assert checkpoint.attempt is not None and checkpoint.attempt.exit_alerted
        assert checkpoint.account.position is not None
    price_attempt(EXIT_AT + timedelta(minutes=6), closed, exit_cut, closing=True)
    with factory() as session:
        checkpoint = dispatch._restore(session, session.get_one(LiveTrialSession, trial_id))
        assert checkpoint.account.position is None and checkpoint.account.risk.day_net == Decimal(
            250
        )
        cash, net, comparison, fills, fees, exit_delay, late_exit, alerts = session.execute(
            text("""
          SELECT a.cash, p.realized_net, d.outputs->>'comparison_net_pnl',
            (SELECT count(*) FROM paper_fills f WHERE f.session_id=a.session_id),
            (SELECT sum(amount) FROM paper_ledger_entries l WHERE l.session_id=a.session_id AND l.kind='FEE'),
            d.outputs->>'exit_delay_seconds', d.outputs->>'exit_delay_incident',
            (SELECT count(*) FROM live_decisions e WHERE e.session_id=a.session_id
             AND e.decision_type='PAPER_EXIT_DELAY_ALERT')
          FROM paper_accounts a JOIN paper_positions p ON p.session_id=a.session_id AND p.status='CLOSED'
          JOIN live_decisions d ON d.session_id=a.session_id AND d.decision_type='PAPER_CLOSED'
          WHERE a.session_id=:trial
        """),
            {"trial": trial_id},
        ).one()
        assert (cash, net, Decimal(comparison), fills, fees) == (
            Decimal(500250),
            Decimal(250),
            Decimal(159),
            8,
            Decimal(-400),
        )
        assert (Decimal(exit_delay), late_exit, alerts) == (Decimal(361), "true", 1)
    with factory() as session:
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        trial = session.get_one(LiveTrialSession, trial_id)
        target = BytesIO()
        rows = evidence_rows(session, trial_id, barrier.sequence, trial.cursor, 2000)
        try:
            manifest = write_evidence(
                target, rows, start=barrier.sequence, end=trial.cursor, max_rows=2000
            )
        finally:
            rows.close()
        exported = [json.loads(line) for line in target.getvalue().splitlines()]
        ledger = sum(
            (Decimal(line["row"]["amount"]) for line in exported if line["section"] == "ledger"),
            Decimal(0),
        )
        assert CAPITAL + ledger == cash
        counts = manifest["counts"]
        assert isinstance(counts, dict) and counts["fill"] == fills
        # Read the report and export at the same PostgreSQL snapshot. This fixture
        # calls the route handler directly with an authenticated principal in scope.
        request = Request({"type": "http", "state": {"principal": "model2-postgres-fixture"}})
        reconciliation = verify_pilot_ledger(
            trial_report(trial_id, request, session), target.getvalue()
        )
        assert reconciliation["status"] == "FIXTURE_LEDGER_VERIFIED"
    return {
        "trial_id": str(trial_id),
        "fixture_only": True,
        "cash": str(cash),
        "net": str(net),
        "comparison_net": comparison,
        "fills": fills,
        "fees": str(-fees),
        "expired_intents": 1,
        "exit_delay_seconds": exit_delay,
        "exit_alerts": alerts,
        "report_reconciliation": reconciliation,
    }


def main() -> None:
    url = os.environ["STOCKBOT_TEST_DATABASE_URL"]
    if os.environ.get("STOCKBOT_ENV") != "test" or make_url(url).host not in {
        "127.0.0.1",
        "localhost",
    }:
        raise ValueError("Use a fresh migrated PostgreSQL test database on loopback")
    engine = create_engine(url)
    try:
        factory = sessionmaker(engine, autoflush=False, expire_on_commit=False)
        with factory() as session:
            if session.execute(
                text("SELECT EXISTS (SELECT 1 FROM live_trial_sessions)")
            ).scalar_one():
                raise ValueError("Use a fresh test database with no live trials")
        ownership = PostgresOwnership(factory)
        digest = canonical_hash("model2-postgres-fixture")
        lease = ownership.start(decoder_digest=digest, config_hash=digest, metadata_hash=digest)
        try:
            print(json.dumps(exercise(factory, lease), sort_keys=True))
        finally:
            ownership.finish(lease, "MODEL2_POSTGRES_FIXTURE_FINISHED", None)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
