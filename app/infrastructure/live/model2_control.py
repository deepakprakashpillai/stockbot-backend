"""Apply durable operator controls for a provisional Model 2 paper session."""

from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.application.live.model2_admission import CAPITAL, calendar_for
from app.application.live.model2_checkpoint import CHECKPOINT_VERSION, Model2Checkpoint
from app.application.live.model2_execution import ExitPlan
from app.application.live.model2_paper import Model2PaperAccount
from app.application.live.ownership import RuntimeLease
from app.application.live.recovery import resume_blocker
from app.db.models.live import (
    LiveInputEvent,
    LiveQualityInterval,
    LiveSessionStream,
    LiveTrialCommand,
    LiveTrialSession,
)
from app.db.repositories.live import apply_command, require_runtime_lease
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE, exchange_time
from app.domain.model2.risk import RiskState
from app.infrastructure.live.model2_dispatch import Model2Dispatch
from app.infrastructure.live.paper_store import cancel_outstanding


def apply_model2_barrier(
    factory: sessionmaker[Session], lease: RuntimeLease, cut: InputEnvelope
) -> None:
    command_id = UUID(str(cut.payload["command_id"]))
    with factory.begin() as session:
        require_runtime_lease(session, lease.owner, lease.fence)
        command = session.get_one(LiveTrialCommand, command_id)
        if command.status != "PENDING":
            return
        trial = session.get_one(LiveTrialSession, command.session_id)
        calendar = calendar_for(trial.definition["policies"]["CALENDAR"]["body"])
        cycle = calendar.cycles(calendar.coverage_start, calendar.coverage_end)[0]
        expiry_day = calendar.session(cycle.expiry)
        assert expiry_day and expiry_day.closes_at
        expiry_close = datetime.combine(cycle.expiry, expiry_day.closes_at, EXCHANGE_ZONE)
        state = (
            Model2Dispatch._restore(session, trial)
            if trial.checkpoint_version == CHECKPOINT_VERSION
            else None
        )
        held = state is not None and state.account.position is not None
        reject = None
        gaps: list[LiveQualityInterval] = []
        previous = None
        if command.command == "START":
            expiry = LiveTrialSession.definition["policies"]["CALENDAR"]["body"]["expiry"].astext
            owner = LiveTrialSession.definition["algorithm"]["owner"].astext
            previous = session.scalar(
                select(LiveTrialSession)
                .where(
                    owner == trial.definition["algorithm"]["owner"],
                    LiveTrialSession.id != trial.id,
                    LiveTrialSession.started_at.is_not(None),
                    LiveTrialSession.checkpoint_version == CHECKPOINT_VERSION,
                )
                .order_by(expiry.desc(), LiveTrialSession.started_at.desc())
                .limit(1)
            )
            if (
                previous
                and previous.definition["policies"]["CALENDAR"]["body"]["expiry"]
                >= cycle.expiry.isoformat()
            ):
                reject = "CYCLE_ALREADY_STARTED"
        if command.command in {"START", "RESUME"}:
            if session.execute(
                text("""
                SELECT EXISTS (SELECT 1 FROM paper_positions
                    WHERE session_id<>:trial AND status IN ('OPEN','UNRESOLVED'))
            """),
                {"trial": trial.id},
            ).scalar_one():
                reject = "OPEN_OR_UNRESOLVED_POSITION"
            if exchange_time(cut.available_at).date() < cycle.entry_session:
                reject = "BEFORE_PINNED_SESSION"
            if cut.available_at >= expiry_close:
                reject = "MODEL2_SETTLEMENT_UNAVAILABLE" if held else "PINNED_CYCLE_ENDED"
        if command.command == "RESUME":
            gaps = list(
                session.scalars(
                    select(LiveQualityInterval).where(
                        LiveQualityInterval.stream_id.in_(
                            select(LiveSessionStream.stream_id).where(
                                LiveSessionStream.session_id == trial.id
                            )
                        ),
                        LiveQualityInterval.session_id.is_(None)
                        | (LiveQualityInterval.session_id == trial.id),
                        LiveQualityInterval.acknowledgement.is_(None),
                    )
                )
            )
            reject = reject or resume_blocker(
                [gap.id for gap in gaps],
                command.request_body.get("acknowledged_gap_ids", []),
                has_open_position=False,
            )
            last_gap = (
                session.scalar(
                    select(func.max(LiveInputEvent.sequence)).where(
                        LiveInputEvent.stream_id == lease.stream,
                        LiveInputEvent.kind == InputKind.GAP,
                        LiveInputEvent.sequence < cut.sequence,
                    )
                )
                or 0
            )
            last_update = session.scalar(
                select(LiveInputEvent.received_at)
                .where(
                    LiveInputEvent.stream_id == lease.stream,
                    LiveInputEvent.kind == InputKind.QUOTE_PATCH,
                    LiveInputEvent.origin == InputOrigin.WS_UPDATE,
                    LiveInputEvent.sequence > last_gap,
                    LiveInputEvent.sequence < cut.sequence,
                    LiveInputEvent.instrument_key.in_(
                        [row["provider_key"] for row in trial.definition["instruments"]]
                    ),
                )
                .order_by(LiveInputEvent.sequence.desc())
                .limit(1)
            )
            if last_update is None or not timedelta(
                0
            ) <= cut.available_at - last_update <= timedelta(seconds=2):
                reject = reject or "AWAITING_FRESH_PROVIDER_UPDATE"
        if command.command == "STOP" and held:
            reject = "OPEN_OR_UNRESOLVED_POSITION"
        applied = apply_command(
            session,
            owner=lease.owner,
            fence=lease.fence,
            command_id=command_id,
            barrier_sequence=cut.sequence,
            reject_reason=reject,
            result_details={
                "state": "RUNNING"
                if command.command in {"START", "RESUME"}
                else "STOPPED"
                if command.command == "STOP"
                else "PAUSED"
            },
        )
        if applied.status != "APPLIED":
            return
        for gap in gaps:
            gap.acknowledgement = {
                "command_id": str(command_id),
                "acknowledged_at": cut.available_at.isoformat(),
            }
        if command.command in {"PAUSE", "STOP"}:
            cancel_outstanding(session, trial.id, f"SESSION_{trial.state}")
            if command.command == "STOP":
                trial.state = "STOPPED"
                trial.ended_at = cut.available_at
                trial.revision += 1
            return
        if trial.state == "STARTING":
            trial.state = "WARMING"
            trial.revision += 1
            session.flush()
        if state is None:
            previous_risk = (
                Model2Dispatch._restore(session, previous).account.risk
                if previous
                else RiskState(CAPITAL)
            )
            account, risk_reason = Model2PaperAccount(previous_risk).start_cycle(cycle)
            session.execute(
                text("""
                INSERT INTO paper_accounts(session_id,starting_capital,cash)
                VALUES (:id,:capital,:capital)
            """),
                {"id": trial.id, "capital": CAPITAL},
            )
        else:
            account = state.account
            risk_reason = None
        plan = ExitPlan(cut.available_at, "FEED_RECOVERY") if held else None
        trial.checkpoint = Model2Checkpoint(account, None, exit_plan=plan).snapshot()
        trial.checkpoint_hash = canonical_hash(trial.checkpoint)
        trial.checkpoint_version = CHECKPOINT_VERSION
        trial.state, trial.reason = "RUNNING", risk_reason
        trial.revision += 1
