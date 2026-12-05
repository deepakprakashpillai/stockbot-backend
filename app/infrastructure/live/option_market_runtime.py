"""Resolve saved market preparations and journal model-specific scheduled actions."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, time
from time import monotonic_ns
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.application.live.ingestion import PendingInput
from app.application.live.ownership import RuntimeLease
from app.db.models.live import LiveInputEvent, LiveInstrumentSnapshot, LiveTrialSession
from app.db.models.option_market import OptionMarketPreparation
from app.db.models.option_strategy import OptionStrategyInstance
from app.db.repositories.option_strategy import restore_option_strategy
from app.domain.live.algorithm import State
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.option_calendar import OptionCalendar, ScheduledOptionAction
from app.domain.live.option_contracts import (
    DailyOptionMaster,
    SubscriptionCapacityError,
    subscription_union,
)
from app.domain.live.option_daily_history import DailyCloseHistory
from app.domain.live.option_reference_import import opening_reference_from_journal
from app.domain.live.option_strategy import OptionIndex
from app.domain.live.values import canonical_json
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.input_store import as_envelope
from app.infrastructure.live.option_metadata import daily_master_from_snapshots
from app.infrastructure.live.option_preparation import (
    CollectedOptionPreparation,
    OptionMarketProfile,
    collect_option_preparation,
    restore_calendar,
)
from app.infrastructure.live.option_preparation_store import (
    preparation_summary,
    save_option_preparation,
)
from app.infrastructure.live.upstox.auth import UpstoxAuthenticationError
from app.infrastructure.live.upstox.rest import UpstoxMarketData, UpstoxMarketDataError


@dataclass(frozen=True, slots=True)
class OptionSubscription:
    trial_id: UUID
    preparation_id: UUID
    profile: OptionMarketProfile
    calendar: OptionCalendar
    keys: tuple[str, ...]
    actions: tuple[ScheduledOptionAction, ...]
    held: bool = False
    settlement_close: datetime | None = None


class OptionMarketRuntime:
    def __init__(self, factory: sessionmaker[Session], lease: RuntimeLease, *, cap: int) -> None:
        self.factory, self.lease, self.cap = factory, lease, cap
        self._reported: set[UUID] = set()

    def _warn_invalid(self, trial_id: UUID, reason: str = "OPTION_PREPARATION_INVALID") -> None:
        if trial_id not in self._reported:
            self._reported.add(trial_id)
            logging.getLogger(__name__).warning(reason, extra={"trial_id": str(trial_id)})

    def _known_preparation(
        self,
        session: Session,
        trial: LiveTrialSession,
        instance: OptionStrategyInstance,
        now: datetime,
    ) -> OptionMarketPreparation | None:
        try:
            preparation = self._preparation(session, trial, instance, now)
            if preparation is not None:
                preparation_summary(preparation)
            return preparation
        except (ValueError, KeyError, TypeError):
            self._warn_invalid(trial.id)
            return None

    def _preparation(
        self,
        session: Session,
        trial: LiveTrialSession,
        instance: OptionStrategyInstance,
        now: datetime,
    ) -> OptionMarketPreparation | None:
        identity = trial.definition.get("algorithm", {}).get("market_preparation_id")
        if not identity:
            return None
        pinned = session.get(OptionMarketPreparation, UUID(identity))
        if (
            pinned is None
            or pinned.owner != instance.owner
            or pinned.index_name != instance.index_name
        ):
            raise ValueError("Market preparation belongs to another owner or index")
        preparation_summary(pinned)
        # Roll forward only to this owner's same immutable profile. Historical
        # preparation records are retained; decisions cite the exact new ID.
        current = session.scalar(
            select(OptionMarketPreparation)
            .where(
                OptionMarketPreparation.owner == instance.owner,
                OptionMarketPreparation.index_name == instance.index_name,
                OptionMarketPreparation.session_date == now.astimezone(EXCHANGE_ZONE).date(),
                OptionMarketPreparation.body["profile"] == pinned.body["profile"],
                OptionMarketPreparation.prepared_at <= now,
            )
            .order_by(OptionMarketPreparation.prepared_at.desc(), OptionMarketPreparation.id)
            .limit(1)
        )
        if current is not None:
            return current
        return pinned if pinned.prepared_at <= now else None

    def subscriptions(self, *, now: datetime | None = None) -> tuple[OptionSubscription, ...]:
        now = now or datetime.now(UTC)
        result = []
        with self.factory() as session:
            rows = session.execute(
                select(LiveTrialSession, OptionStrategyInstance)
                .join(
                    OptionStrategyInstance,
                    OptionStrategyInstance.session_id == LiveTrialSession.id,
                )
                .where(
                    LiveTrialSession.state.in_(("RUNNING", "PAUSED")),
                    LiveTrialSession.current_stream_id == self.lease.stream,
                )
            ).all()
            for trial, instance in rows:
                preparation = self._known_preparation(session, trial, instance, now)
                if preparation is None:
                    continue
                summary = preparation_summary(preparation)
                try:
                    binding, checkpoint = restore_option_strategy(trial, instance)
                except ValueError:
                    self._warn_invalid(trial.id)
                    continue
                exit_only = (
                    not summary["data_prepared"]
                    or preparation.session_date != now.astimezone(EXCHANGE_ZONE).date()
                )
                if exit_only and checkpoint.position is None:
                    continue
                profile = OptionMarketProfile.model_validate(preparation.body["profile"])
                calendar = restore_calendar(preparation.body["calendar"])
                live_session = calendar.calendar.session(now.astimezone(EXCHANGE_ZONE).date())
                if (
                    live_session is None
                    or live_session.opens_at is None
                    or live_session.closes_at is None
                ):
                    continue
                clock = now.astimezone(EXCHANGE_ZONE).time()
                settlement_close = (
                    datetime.combine(
                        live_session.session_date, live_session.closes_at, EXCHANGE_ZONE
                    )
                    if checkpoint.position is not None
                    and binding.scope.expiry == live_session.session_date
                    else None
                )
                after_close = settlement_close is not None and now >= settlement_close
                if not live_session.opens_at <= clock < live_session.closes_at and not after_close:
                    continue
                extra = tuple(
                    leg.key
                    for basket in (
                        checkpoint.position.basket if checkpoint.position else None,
                        checkpoint.pending_request.basket if checkpoint.pending_request else None,
                    )
                    if basket is not None
                    for leg in basket.legs
                )
                try:
                    keys = subscription_union(
                        candidates=()
                        if exit_only
                        else tuple(preparation.body["subscription_keys"]),
                        open_legs=extra,
                        hedge_legs=(),
                        index_keys=(profile.spot_key, profile.vix_key) if exit_only else (),
                        cap=self.cap,
                    )
                except SubscriptionCapacityError:
                    self._warn_invalid(trial.id, "OPTION_SUBSCRIPTION_CAPACITY_EXCEEDED")
                    continue
                actions = tuple(
                    action
                    for action in calendar.events_on(now.astimezone(EXCHANGE_ZONE).date())
                    if action.model == binding.scope.model and action.expiry == binding.scope.expiry
                )
                result.append(
                    OptionSubscription(
                        trial.id,
                        preparation.id,
                        profile,
                        calendar,
                        () if after_close else keys,
                        actions,
                        held=checkpoint.position is not None,
                        settlement_close=settlement_close,
                    )
                )
        return tuple(result)

    def refresh_requests(
        self, *, now: datetime | None = None
    ) -> tuple[tuple[str, OptionMarketProfile], ...]:
        now = now or datetime.now(UTC)
        requests: dict[tuple[str, str], OptionMarketProfile] = {}
        with self.factory() as session:
            rows = session.execute(
                select(LiveTrialSession, OptionStrategyInstance)
                .join(
                    OptionStrategyInstance,
                    OptionStrategyInstance.session_id == LiveTrialSession.id,
                )
                .where(
                    LiveTrialSession.state.in_(("RUNNING", "PAUSED")),
                    LiveTrialSession.current_stream_id == self.lease.stream,
                )
            ).all()
            for trial, instance in rows:
                preparation = self._known_preparation(session, trial, instance, now)
                if (
                    preparation is None
                    or preparation.session_date == now.astimezone(EXCHANGE_ZONE).date()
                ):
                    continue
                profile = OptionMarketProfile.model_validate(preparation.body["profile"])
                requests[(instance.owner, profile.index.value)] = profile
        return tuple((owner, profile) for (owner, _), profile in sorted(requests.items()))

    async def refresh(self, market: UpstoxMarketData) -> tuple[PendingInput, ...]:
        requests = await asyncio.to_thread(self.refresh_requests)
        result = []
        for owner, profile in requests:
            day = datetime.now(EXCHANGE_ZONE).date()
            try:
                collection = await collect_option_preparation(market, profile, session_date=day)

                identity = await asyncio.to_thread(self._save_refreshed, owner, collection)
                body = {
                    "purpose": "OPTION_PREPARATION_REFRESHED",
                    "index": profile.index.value,
                    "owner": owner,
                    "preparation_id": identity,
                }
            except (UpstoxAuthenticationError, UpstoxMarketDataError, ValueError):
                body = {
                    "purpose": "OPTION_PREPARATION_UNAVAILABLE",
                    "index": profile.index.value,
                    "owner": owner,
                }
            result.append(
                PendingInput(
                    InputKind.METADATA,
                    InputOrigin.SYSTEM,
                    datetime.now(UTC),
                    monotonic_ns(),
                    0,
                    canonical_json(body),
                )
            )
        return tuple(result)

    def _save_refreshed(self, owner: str, collection: CollectedOptionPreparation) -> str:
        with self.factory.begin() as session:
            return str(
                save_option_preparation(
                    session, collection, owner=owner, subscription_cap=self.cap
                ).id
            )

    def due(self, *, now: datetime | None = None) -> tuple[PendingInput, ...]:
        now = now or datetime.now(UTC)
        timers = []
        with self.factory() as session:
            generation = (
                session.scalar(
                    select(LiveInputEvent.connection_generation)
                    .where(
                        LiveInputEvent.stream_id == self.lease.stream,
                        LiveInputEvent.kind == InputKind.QUOTE_PATCH,
                        LiveInputEvent.origin == InputOrigin.WS_UPDATE,
                    )
                    .order_by(LiveInputEvent.sequence.desc())
                    .limit(1)
                )
                or 0
            )
            rows = session.execute(
                select(LiveTrialSession, OptionStrategyInstance)
                .join(
                    OptionStrategyInstance,
                    OptionStrategyInstance.session_id == LiveTrialSession.id,
                )
                .where(
                    LiveTrialSession.state == "RUNNING",
                    LiveTrialSession.current_stream_id == self.lease.stream,
                )
            ).all()
            for trial, instance in rows:
                preparation = self._known_preparation(session, trial, instance, now)
                if preparation is None:
                    continue
                preparation_summary(preparation)
                calendar = restore_calendar(preparation.body["calendar"])
                day = now.astimezone(EXCHANGE_ZONE).date()
                if not calendar.calendar.coverage_start <= day <= calendar.calendar.coverage_end:
                    continue
                for action in calendar.events_on(day):
                    if (
                        action.model.value != instance.model
                        or action.expiry != instance.expiry
                        or action.at > now
                    ):
                        continue
                    logical_key = f"{action.key}:{trial.id}"
                    seen = session.scalar(
                        select(LiveInputEvent.sequence)
                        .where(
                            LiveInputEvent.kind == InputKind.TIMER,
                            LiveInputEvent.payload["timer_id"].astext == logical_key,
                            or_(
                                LiveInputEvent.stream_id == self.lease.stream,
                                LiveInputEvent.sequence <= trial.cursor,
                            ),
                        )
                        .limit(1)
                    )
                    if seen is not None:
                        continue
                    timers.append(
                        PendingInput(
                            InputKind.TIMER,
                            InputOrigin.SYSTEM,
                            now,
                            monotonic_ns(),
                            generation,
                            canonical_json(
                                {
                                    "purpose": "OPTION_SCHEDULE",
                                    "timer_id": logical_key,
                                    "scheduled_at": action.at,
                                    "trial_id": str(trial.id),
                                    "index": instance.index_name,
                                    "model": instance.model,
                                    "expiry": instance.expiry.isoformat(),
                                    "action": action.kind,
                                    "attempt": action.attempt,
                                    "skip_reason": action.skip_reason,
                                    "preparation_id": str(preparation.id),
                                    "preparation_hash": preparation.body_hash,
                                    "preparation_date": preparation.session_date.isoformat(),
                                }
                            ),
                            source_at=action.at,
                            system_event_key=f"{logical_key}:{self.lease.epoch}",
                            quality=("FIXTURE_ONLY",) if instance.identity["fixture_only"] else (),
                        )
                    )
                    if len(timers) >= 16:
                        return tuple(timers)
        return tuple(timers)

    def frame(
        self,
        session: Session,
        trial: LiveTrialSession,
        instance: OptionStrategyInstance,
        event: InputEnvelope,
    ) -> tuple[tuple[InputEnvelope, ...], State | None]:
        preparation = self._preparation(session, trial, instance, event.available_at)
        if preparation is None:
            return (), None
        preparation_summary(preparation)
        profile = OptionMarketProfile.model_validate(preparation.body["profile"])
        observations: list[InputEnvelope] = []
        for key in (profile.spot_key, profile.vix_key):
            visible = (
                LiveInputEvent.stream_id == event.stream_id,
                LiveInputEvent.runtime_epoch == event.runtime_epoch,
                LiveInputEvent.sequence <= event.sequence,
                LiveInputEvent.available_at <= event.available_at,
                LiveInputEvent.instrument_key == key,
            )
            bars = session.scalars(
                select(LiveInputEvent)
                .where(
                    *visible,
                    LiveInputEvent.kind == InputKind.BAR_FINAL,
                )
                .order_by(LiveInputEvent.sequence.desc())
                .limit(8)
            ).all()
            live = session.scalar(
                select(LiveInputEvent)
                .where(
                    *visible,
                    LiveInputEvent.kind == InputKind.QUOTE_PATCH,
                    LiveInputEvent.origin == InputOrigin.WS_UPDATE,
                    LiveInputEvent.connection_generation == event.connection_generation,
                    LiveInputEvent.payload["fields"].has_key("last_price"),
                )
                .order_by(LiveInputEvent.sequence.desc())
                .limit(1)
            )
            observations.extend(as_envelope(row) for row in bars)
            if live is not None:
                observations.append(as_envelope(live))
        opening_reference = None
        opening_status = "NOT_REQUIRED"
        if instance.model == "MODEL5" and instance.configuration == "5A-v0.2":
            opening_status = "MISSING_OFFICIAL_HISTORY"
            raw_history = preparation.body.get("daily_close_history")
            if raw_history is not None:
                opening_status = "WAITING_FOR_OPENING_BARS"
                day = event.available_at.astimezone(EXCHANGE_ZONE).date()
                end = datetime.combine(day, time(9, 20), EXCHANGE_ZONE)
                opening_rows: list[InputEnvelope] = []
                for key in (profile.spot_key, profile.vix_key):
                    records = session.scalars(
                        select(LiveInputEvent)
                        .where(
                            LiveInputEvent.stream_id == event.stream_id,
                            LiveInputEvent.runtime_epoch == event.runtime_epoch,
                            LiveInputEvent.sequence <= event.sequence,
                            LiveInputEvent.available_at <= event.available_at,
                            LiveInputEvent.kind == InputKind.BAR_FINAL,
                            LiveInputEvent.origin == InputOrigin.REST_HISTORY,
                            LiveInputEvent.instrument_key == key,
                            LiveInputEvent.source_at == end,
                        )
                        .order_by(LiveInputEvent.sequence)
                        .limit(9)
                    ).all()
                    opening_rows.extend(as_envelope(row) for row in records)
                try:
                    if len(opening_rows) > 16:
                        raise ValueError("Opening evidence exceeds its bounded revision set")
                    opening_reference = opening_reference_from_journal(
                        DailyCloseHistory.model_validate(raw_history),
                        tuple(opening_rows),
                        cut=event,
                        calendar=restore_calendar(preparation.body["calendar"]),
                        spot_key=profile.spot_key,
                        vix_key=profile.vix_key,
                        fixture_only=bool(instance.identity["fixture_only"]),
                    )
                    if opening_reference is not None:
                        opening_status = "READY"
                        observations.extend(opening_rows)
                except (ValueError, KeyError, TypeError):
                    opening_status = "OPENING_REFERENCE_REJECTED"
        context = State.freeze(
            "stockbot.option-market-context.v1",
            {
                "preparation_id": str(preparation.id),
                "preparation_hash": preparation.body_hash,
                "profile": profile.model_dump(mode="json"),
                "preparation_date": preparation.session_date.isoformat(),
                "current": preparation.session_date
                == event.available_at.astimezone(EXCHANGE_ZONE).date(),
                "blockers": preparation.body["blockers"],
                "previous_close": preparation.body.get("previous_close"),
                "previous_close_source": preparation.body.get("previous_close_source"),
                "reference_quotes_hash": preparation.body.get("reference_quotes_hash"),
                "daily_close_history": preparation.body.get("daily_close_history"),
                "opening_reference": opening_reference.model_dump(mode="json")
                if opening_reference
                else None,
                "opening_reference_status": opening_status,
                "market_window": self._market_window(preparation, event),
            },
        )
        unique = {row.sequence: row for row in observations}
        return tuple(unique[key] for key in sorted(unique)), context

    def strategy_inputs(
        self,
        session: Session,
        trial: LiveTrialSession,
        instance: OptionStrategyInstance,
        event: InputEnvelope,
    ) -> tuple[DailyOptionMaster | None, OptionCalendar | None]:
        preparation = self._known_preparation(session, trial, instance, event.available_at)
        day = event.available_at.astimezone(EXCHANGE_ZONE).date()
        if preparation is None:
            return None, None
        calendar = restore_calendar(preparation.body["calendar"])
        if preparation.session_date != day:
            return None, calendar
        ids = tuple(UUID(value) for value in preparation.body["instrument_snapshot_ids"])
        if len(ids) > 20_002:
            raise ValueError("Expanded strategy metadata exceeds the preparation bound")
        rows = tuple(
            session.scalars(
                select(LiveInstrumentSnapshot)
                .where(
                    LiveInstrumentSnapshot.id.in_(ids),
                    LiveInstrumentSnapshot.expiry == instance.expiry,
                    LiveInstrumentSnapshot.instrument_type.in_(("CE", "PE")),
                )
                .order_by(LiveInstrumentSnapshot.provider_key)
            )
        )
        if not rows:
            return None, calendar
        master = daily_master_from_snapshots(
            rows,
            index=OptionIndex(instance.index_name),
            session_date=day,
            underlying_key=preparation.body["profile"]["spot_key"],
        )
        return master, calendar

    @staticmethod
    def _market_window(
        preparation: OptionMarketPreparation, event: InputEnvelope
    ) -> list[str] | None:
        calendar = restore_calendar(preparation.body["calendar"])
        day = calendar.calendar.session(event.available_at.astimezone(EXCHANGE_ZONE).date())
        if day is None or day.opens_at is None or day.closes_at is None:
            return None
        return [
            datetime.combine(day.session_date, day.opens_at, tzinfo=EXCHANGE_ZONE).isoformat(),
            datetime.combine(day.session_date, day.closes_at, tzinfo=EXCHANGE_ZONE).isoformat(),
        ]
