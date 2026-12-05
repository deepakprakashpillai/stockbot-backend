"""Expanded schedules derived from sourced sessions and actual listed expiries."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum

from app.domain.live.option_strategy import OptionIndex, OptionModel
from app.domain.live.values import canonical_hash
from app.domain.model2.calendar import Model2Calendar
from app.domain.model2.market import EXCHANGE_ZONE


class ScheduledKind(StrEnum):
    ENTRY = "ENTRY"
    OPENING_STOP = "OPENING_STOP"
    OPENING_GAP = "OPENING_GAP"
    TIME_EXIT = "TIME_EXIT"
    SETTLEMENT = "SETTLEMENT"


@dataclass(frozen=True, slots=True)
class ScheduledOptionAction:
    index: OptionIndex
    model: OptionModel
    expiry: date
    kind: ScheduledKind
    at: datetime
    attempt: int = 0
    skip_reason: str | None = None

    @property
    def key(self) -> str:
        return "option-schedule:" + canonical_hash(
            {
                "schema": "stockbot.option-schedule.v1",
                "index": self.index,
                "model": self.model,
                "expiry": self.expiry.isoformat(),
                "kind": self.kind,
                "at": self.at,
                "attempt": self.attempt,
            }
        )


@dataclass(frozen=True, slots=True)
class OptionCalendar:
    """Reuse validated session provenance; expiry classifications are explicit input.

    Model2Calendar's `weekly_expiries` field is used as the actual listed expiry
    sequence, including monthly-only Bank Nifty. No weekday inference is made.
    """

    index: OptionIndex
    calendar: Model2Calendar
    monthly_expiries: tuple[date, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "monthly_expiries", tuple(self.monthly_expiries))
        if not isinstance(self.index, OptionIndex):
            raise ValueError("Calendar requires an explicit index")
        if self.monthly_expiries != tuple(sorted(set(self.monthly_expiries))):
            raise ValueError("Monthly expiries must be unique and ordered")
        if not set(self.monthly_expiries) <= set(self.calendar.weekly_expiries):
            raise ValueError("Monthly expiries must be actual listed expiries")
        if (
            self.index == OptionIndex.BANKNIFTY
            and self.monthly_expiries != self.calendar.weekly_expiries
        ):
            raise ValueError("Bank Nifty's expiry set must be explicitly monthly only")

    def hedge_entry_day(self, expiry: date) -> date:
        if expiry not in self.monthly_expiries:
            raise ValueError("Hedge requires a declared monthly expiry")
        boundary = expiry - timedelta(days=30)
        self.calendar.require_coverage(boundary)
        # A SPECIAL session is still a trading day: select it, then report the
        # required skip rather than silently moving entry to a later session.
        return next(
            row.session_date
            for row in self.calendar.sessions
            if boundary <= row.session_date <= expiry
        )

    def events_on(self, day: date) -> tuple[ScheduledOptionAction, ...]:
        session = self.calendar.session(day)
        if session is None:
            return ()
        if session.closes_at is None:
            raise ValueError("Session closing time must be sourced before scheduling settlement")
        result: list[ScheduledOptionAction] = []

        def action(
            model: OptionModel,
            expiry: date,
            kind: ScheduledKind,
            clock: time,
            *,
            attempt: int = 0,
            skip: str | None = None,
        ) -> None:
            result.append(
                ScheduledOptionAction(
                    self.index,
                    model,
                    expiry,
                    kind,
                    datetime.combine(day, clock, EXCHANGE_ZONE),
                    attempt,
                    skip,
                )
            )

        def entries(model: OptionModel, expiry: date, first: time, skip: str | None) -> None:
            action(model, expiry, ScheduledKind.ENTRY, first, attempt=1, skip=skip)
            # A skipped session has one decision, not an invented make-up retry.
            if skip is None:
                retry = (datetime.combine(day, first) + timedelta(minutes=5)).time()
                action(model, expiry, ScheduledKind.ENTRY, retry, attempt=2)

        for expiry in self.calendar.weekly_expiries:
            entry = self.calendar.previous_session(expiry)
            expiry_session = self.calendar.session(expiry)
            assert expiry_session is not None
            if day == entry.session_date:
                for model in (OptionModel.MODEL2, OptionModel.MODEL6):
                    skip = (
                        "SKIP_SESSION"
                        if entry.kind != "NORMAL"
                        or (model == OptionModel.MODEL2 and expiry_session.kind != "NORMAL")
                        else None
                    )
                    entries(model, expiry, time(15, 20), skip)
            if day == expiry:
                skip = "SKIP_SESSION" if session.kind != "NORMAL" else None
                if session.kind == "NORMAL":
                    action(OptionModel.MODEL2, expiry, ScheduledKind.OPENING_STOP, time(9, 15))
                    action(OptionModel.MODEL5, expiry, ScheduledKind.OPENING_GAP, time(9, 15))
                    action(OptionModel.MODEL2, expiry, ScheduledKind.TIME_EXIT, time(14, 30))
                for model in (OptionModel.MODEL4, OptionModel.MODEL5):
                    entries(model, expiry, time(9, 20), skip)
                for model in (
                    OptionModel.MODEL2,
                    OptionModel.MODEL4,
                    OptionModel.MODEL5,
                    OptionModel.MODEL6,
                ):
                    action(model, expiry, ScheduledKind.SETTLEMENT, session.closes_at)
                if expiry in self.monthly_expiries:
                    action(
                        OptionModel.MONTHLY_HEDGE,
                        expiry,
                        ScheduledKind.SETTLEMENT,
                        session.closes_at,
                    )
        for expiry in self.monthly_expiries:
            # If the coverage cannot prove the first eligible day, report the
            # missing calendar coverage to the caller; never guess an entry date.
            if self.hedge_entry_day(expiry) == day:
                entries(
                    OptionModel.MONTHLY_HEDGE,
                    expiry,
                    time(15, 20),
                    "SKIP_SESSION" if session.kind != "NORMAL" else None,
                )
        return tuple(
            sorted(result, key=lambda row: (row.at, row.model, row.kind, row.expiry, row.attempt))
        )
