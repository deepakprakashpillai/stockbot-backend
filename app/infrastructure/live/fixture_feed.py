"""One finite synthetic basket scenario for an explicitly controlled trial."""

from datetime import UTC, datetime, timedelta
from time import monotonic_ns
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from app.application.live.ingestion import PendingInput
from app.application.live.ownership import RuntimeLease
from app.db.models.live import LiveTrialSession
from app.domain.live.events import InputKind, InputOrigin
from app.domain.live.paper import FixturePaperPolicy
from app.domain.live.values import canonical_json


def _observation(
    kind: InputKind,
    payload: dict[str, object],
    *,
    key: str | None = None,
    origin: InputOrigin = InputOrigin.WS_UPDATE,
    system_key: str | None = None,
) -> PendingInput:
    now = datetime.now(UTC)
    if kind == InputKind.TIMER:
        payload = payload | {"scheduled_at": now}
    return PendingInput(
        kind,
        origin,
        now,
        monotonic_ns(),
        1,
        canonical_json(payload),
        instrument_key=key,
        system_event_key=system_key,
        quality=("FIXTURE_ONLY",),
    )


class FixtureScenario:
    def __init__(self, factory: sessionmaker[Session], lease: RuntimeLease) -> None:
        self.factory = factory
        self.lease = lease
        self.trial_id: UUID | None = None
        self.sent: str | None = None
        self.stage: str | None = None

    def next(self) -> tuple[PendingInput, ...]:
        with self.factory() as session:
            trial = session.scalar(
                select(LiveTrialSession)
                .where(
                    LiveTrialSession.current_stream_id == self.lease.stream,
                    LiveTrialSession.state.in_(("WARMING", "RUNNING")),
                )
                .limit(1)
            )
            if trial is None:
                self.trial_id, self.sent, self.stage = None, None, None
                return ()
            if trial.id != self.trial_id or trial.state != self.stage:
                self.trial_id, self.sent, self.stage = trial.id, None, trial.state
            if trial.state == "WARMING":
                if self.sent == "warming":
                    return ()
                self.sent = "warming"
                return (
                    _observation(
                        InputKind.MARKET_STATUS, {"segment_status": {"FIXTURE": "NORMAL_OPEN"}}
                    ),
                    _observation(
                        InputKind.QUOTE_PATCH,
                        {"fields": {"last_price": "10"}},
                        key="FIXTURE|INDEX",
                        origin=InputOrigin.WS_INITIAL_SNAPSHOT,
                    ),
                )
            if trial.mode == "SHADOW":
                return self._timer(trial, "entry")
            active = (
                session.execute(
                    text("""
                SELECT i.id,i.action,i.legs,e.available_at FROM paper_intents i
                JOIN live_input_events e ON e.sequence=i.activation_sequence
                WHERE i.session_id=:id AND i.state='ACTIVE' ORDER BY e.sequence LIMIT 1
            """),
                    {"id": trial.id},
                )
                .mappings()
                .one_or_none()
            )
            if active is not None:
                policy = FixturePaperPolicy.model_validate(
                    trial.definition["policies"]["PAPER"]["body"]
                )
                if datetime.now(UTC) < active["available_at"] + timedelta(
                    milliseconds=policy.activation_delay_ms
                ):
                    return ()
                identity = str(active["id"])
                if identity == self.sent:
                    return ()
                self.sent = identity
                return tuple(
                    self._book(leg["key"], leg["side"], active["action"], leg["units"])
                    for leg in active["legs"]
                )
            counts = (
                session.execute(
                    text("""
                SELECT count(*) FILTER (WHERE action='ENTRY') AS entries,
                       count(*) FILTER (WHERE action='EXIT') AS exits
                FROM paper_intents WHERE session_id=:id
            """),
                    {"id": trial.id},
                )
                .mappings()
                .one()
            )
            if not counts["entries"]:
                return self._timer(trial, "entry")
            if (
                not counts["exits"]
                and session.execute(
                    text("""
                SELECT 1 FROM paper_positions WHERE session_id=:id AND status='OPEN' LIMIT 1
            """),
                    {"id": trial.id},
                ).first()
                is not None
            ):
                return self._timer(trial, "exit")
            return ()

    def _timer(self, trial: LiveTrialSession, action: str) -> tuple[PendingInput, ...]:
        if self.sent == action:
            return ()
        self.sent = action
        # An activation cut versions the scenario after an explicit resume.
        activation = trial.checkpoint.get("fixture_activation_sequence", trial.cursor)
        timer_key = f"fixture:{trial.id}:{activation}:{action}"
        return (
            _observation(
                InputKind.TIMER,
                {"timer_id": timer_key, "fixture_action": action},
                origin=InputOrigin.SYSTEM,
                system_key=timer_key,
            ),
        )

    @staticmethod
    def _book(key: str, side: str, action: str, units: int) -> PendingInput:
        bid, ask = (
            ((99, 100) if side == "BUY" else (60, 61))
            if action == "ENTRY"
            else ((64, 65) if side == "BUY" else (120, 121))
        )
        return _observation(
            InputKind.QUOTE_PATCH,
            {
                "fields": {
                    "bid_price": str(bid),
                    "ask_price": str(ask),
                    "bid_units": units * 10,
                    "ask_units": units * 10,
                }
            },
            key=key,
        )
