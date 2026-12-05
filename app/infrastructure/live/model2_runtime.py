"""Bind the active Model 2 session to the PostgreSQL journal and Upstox feed."""

from datetime import UTC, datetime, time, timedelta
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from app.application.live.ingestion import PendingInput
from app.application.live.model2_admission import SPOT, VIX, PinnedContracts, calendar_for
from app.application.live.model2_checkpoint import CHECKPOINT_VERSION
from app.application.live.ownership import RuntimeLease
from app.db.models.live import LiveInstrumentSnapshot, LiveTrialSession
from app.db.repositories.live import require_runtime_lease
from app.domain.live.events import InputEnvelope, InputKind
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.control_store import control_input
from app.infrastructure.live.model2_control import apply_model2_barrier
from app.infrastructure.live.model2_dispatch import Model2Dispatch, Model2EntryInputs
from app.infrastructure.live.model2_provider import Subscription

DECODER_DIGEST = canonical_hash("upstox-v3-model2-paper-v1")


class Model2Runtime:
    def __init__(self, factory: sessionmaker[Session], lease: RuntimeLease) -> None:
        self.factory = factory
        self.lease = lease
        self.dispatch: Model2Dispatch | None = None

    def subscription(self) -> Subscription | None:
        with self.factory() as session:
            trial = session.scalar(
                select(LiveTrialSession)
                .where(
                    LiveTrialSession.definition["algorithm"]["model2_provisional"].astext == "true",
                    LiveTrialSession.checkpoint_version == CHECKPOINT_VERSION,
                    LiveTrialSession.state.in_(("RUNNING", "PAUSED")),
                    LiveTrialSession.reason.is_distinct_from("MODEL2_SETTLEMENT_UNAVAILABLE"),
                )
                .order_by(
                    (LiveTrialSession.state == "RUNNING").desc(),
                    LiveTrialSession.started_at.desc(),
                    LiveTrialSession.id,
                )
                .limit(1)
            )
            if trial is None:
                self.dispatch = None
                return None
            dispatch = self.dispatch
            if dispatch is None or dispatch.trial_id != trial.id:
                calendar = calendar_for(trial.definition["policies"]["CALENDAR"]["body"])
                rows = list(
                    session.scalars(
                        select(LiveInstrumentSnapshot).where(
                            LiveInstrumentSnapshot.id.in_(
                                [UUID(item["id"]) for item in trial.definition["instruments"]]
                            )
                        )
                    )
                )
                dispatch = Model2Dispatch(
                    self.factory,
                    self.lease,
                    trial.id,
                    calendar,
                    "NSE_FO",
                    provisional=True,
                    entry_inputs=Model2EntryInputs(
                        SPOT, VIX, PinnedContracts(rows, calendar), timedelta(seconds=30)
                    ),
                )
                self.dispatch = dispatch
            state = dispatch._restore(session, trial)
            position = state.account.position
            inputs = dispatch.entry_inputs
            assert inputs is not None and isinstance(inputs.contracts, PinnedContracts)
            return Subscription(
                trial.id,
                dispatch.calendar,
                inputs.contracts.keys,
                SPOT,
                VIX,
                tuple(leg.contract.contract_id for leg in position.selection.legs)
                if position
                else (),
            )

    def mark_expired_paused(self, now: datetime) -> None:
        local = now.astimezone(EXCHANGE_ZONE)
        expiry = LiveTrialSession.definition["policies"]["CALENDAR"]["body"]["expiry"].astext
        latest_expired = (
            local.date() if local.time() >= time(15, 30) else local.date() - timedelta(days=1)
        )
        open_position = text(
            "EXISTS (SELECT 1 FROM paper_positions p WHERE p.session_id=live_trial_sessions.id AND p.status='OPEN')"
        )
        with self.factory.begin() as session:
            ids = tuple(
                session.scalars(
                    select(LiveTrialSession.id)
                    .where(
                        LiveTrialSession.definition["algorithm"]["model2_provisional"].astext
                        == "true",
                        LiveTrialSession.state == "PAUSED",
                        expiry <= latest_expired.isoformat(),
                        open_position,
                    )
                    .limit(1)
                )
            )
            if not ids:
                return
            require_runtime_lease(session, self.lease.owner, self.lease.fence)
            trial = session.get_one(LiveTrialSession, ids[0], with_for_update=True)
            if trial.state != "PAUSED":
                return
            session.execute(
                text(
                    "UPDATE paper_positions SET status='UNRESOLVED' WHERE session_id=:id AND status='OPEN'"
                ),
                {"id": trial.id},
            )
            trial.reason = "MODEL2_SETTLEMENT_UNAVAILABLE"
            trial.revision += 1

    def due(self, *, now: datetime | None = None) -> tuple[PendingInput, ...]:
        now = now or datetime.now(UTC)
        self.mark_expired_paused(now)
        command = control_input(self.factory, self.lease, fixture=False)
        if command is not None:
            return (command,)
        dispatch = self.dispatch
        return dispatch.due(now=now) if dispatch is not None else ()

    def evaluate(self, event: InputEnvelope) -> None:
        if event.kind == InputKind.COMMAND_BARRIER:
            apply_model2_barrier(self.factory, self.lease, event)
        elif (dispatch := self.dispatch) is not None:
            dispatch.evaluate(event)
