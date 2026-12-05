"""D04/D05 NIFTY rupee-risk scope and feed-gap evidence for the partner paper policies.

The arithmetic is the frozen Model 2 machinery (``app.domain.model2.risk``). Each
(owner, model, index) chain carries its own counters, so Model 4 results never count
toward Model 2 and the other way round.
"""

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from pydantic import TypeAdapter

from app.domain.live.algorithm import State
from app.domain.live.model6 import Model6State
from app.domain.live.option_strategy import OptionFrame, OptionTransition
from app.domain.model2.calendar import WeeklyCycle
from app.domain.model2.market import EXCHANGE_ZONE
from app.domain.model2.risk import (
    CycleRiskDecision,
    RiskState,
    capital_limits,
    prepare_cycle,
    record_priced_result,
)

PARTNER_RISK_CAPITAL = Decimal(500000)
FEED_GAP_LIMIT = timedelta(minutes=10)
SESSION_OPEN, SESSION_CLOSE = time(9, 15), time(15, 30)
LOSS_STREAK_RESUMED = "LOSS_STREAK_RESUMED"
SessionHours = Callable[[date], tuple[time, time] | None]
_RISK = TypeAdapter(RiskState)


def initial_risk_state() -> RiskState:
    return RiskState(PARTNER_RISK_CAPITAL)


def dump_risk(risk: RiskState) -> dict[str, Any]:
    return dict(_RISK.dump_python(risk, mode="json"))


def prior_risk_context(rows: Sequence[tuple[str, Mapping[str, Any]]]) -> dict[str, Any]:
    """Carry the latest earlier cycle's counters; rows are (trial state, checkpoint), newest first.

    Cycles that never reached the risk gate carry nothing and are skipped. A gated cycle
    that has not yet recorded its result blocks the next entry (PENDING).
    """
    for trial_state, checkpoint in rows:
        raw = checkpoint.get("state_json")
        state = json.loads(raw) if isinstance(raw, str) else None
        if not isinstance(state, dict) or state.get("risk") is None:
            continue
        phase = state.get("phase")
        terminal = phase in {"SKIPPED", "CLOSED"}
        recorded = phase != "CLOSED" or state.get("risk_result") is not None
        if (not terminal or not recorded) and trial_state not in {"STOPPED", "FAILED"}:
            return {"prior_risk_status": "PENDING", "prior_risk": None}
        carried: dict[str, Any] = {"prior_risk_status": "READY", "prior_risk": state["risk"]}
        if state.get("pause_ended"):
            carried["prior_pause_ended"] = True  # the next allowed gate raises the resume alert
        return carried
    return {"prior_risk_status": "NONE", "prior_risk": None}


def feed_gap_context(
    gaps: Sequence[Any], *, blocked: bool, healthy_since: datetime | None
) -> dict[str, Any]:
    ended = [gap for gap in gaps if gap.ended_at is not None]
    last = ended[-1] if ended else None
    resumed = (healthy_since if not blocked and healthy_since is not None else None) or (
        last.ended_at if last else None
    )
    return {
        "feed_gap_last": {
            "started_at": last.started_at.isoformat(),
            "resumed_at": resumed.isoformat(),
            "end_sequence": last.end_sequence,
        }
        if last is not None and resumed is not None
        else None,
        "feed_gap_open_since": gaps[-1].started_at.isoformat()
        if gaps and gaps[-1].ended_at is None
        else None,
    }


def calendar_session_hours(calendar: Any | None) -> SessionHours:
    """Session hours from the option calendar; weekdays 09:15-15:30 where it has no coverage."""

    def hours(day: date) -> tuple[time, time] | None:
        if calendar is not None:
            try:
                session = calendar.calendar.session(day)
            except ValueError:
                session = False  # outside calendar coverage: fall back to the weekday rule
            if session is None:
                return None
            if session is not False:
                if session.opens_at is None or session.closes_at is None:
                    return None
                return session.opens_at, session.closes_at
        return (SESSION_OPEN, SESSION_CLOSE) if day.weekday() < 5 else None

    return hours


def market_hours_lost(
    start: datetime, end: datetime, hours: SessionHours | None = None
) -> timedelta:
    """Time between start and end that falls inside exchange sessions (R2: market-hours only)."""
    hours = hours or calendar_session_hours(None)
    start, end = start.astimezone(EXCHANGE_ZONE), end.astimezone(EXCHANGE_ZONE)
    lost, day = timedelta(0), start.date()
    while day <= end.date():
        window = hours(day)
        if window is not None:
            low = max(start, datetime.combine(day, window[0], EXCHANGE_ZONE))
            high = min(end, datetime.combine(day, window[1], EXCHANGE_ZONE))
            if high > low:
                lost += high - low
        day += timedelta(days=1)
    return lost


def feed_gap_due(
    context: Mapping[str, Any], handled_sequence: int | None, hours: SessionHours | None = None
) -> int | None:
    """End sequence of an unhandled gap with more than two 5-minute candles of market-hours loss.

    Only time inside exchange sessions counts, so an overnight or weekend gap never triggers.
    The gap ends when the feed has been healthy for 30 seconds (trial specification section 7);
    the partner will be asked separately whether that resume rule is acceptable.
    """
    last = context.get("feed_gap_last")
    if not last:
        return None
    sequence = last["end_sequence"]
    if sequence is None or (handled_sequence is not None and sequence <= handled_sequence):
        return None
    lost = market_hours_lost(
        datetime.fromisoformat(last["started_at"]),
        datetime.fromisoformat(last["resumed_at"]),
        hours,
    )
    return int(sequence) if lost > FEED_GAP_LIMIT else None


def prepare_same_day_cycle(state: RiskState, cycle: WeeklyCycle) -> CycleRiskDecision:
    """``prepare_cycle`` for expiry-day entries (Model 4), where the entry session is the expiry.

    The frozen function insists on an overnight cycle. Same rules: day/month roll on the
    entry day, a pending streak pause consumes this cycle, then the daily and monthly limits.
    """
    if state.halted:
        return CycleRiskDecision(state, False, "HALTED_AT_EXCLUSION")
    day = cycle.entry_session
    if (state.day is not None and day < state.day) or (
        state.current_cycle is not None and cycle.expiry <= state.current_cycle.expiry
    ):
        raise ValueError("Scheduled cycles must be chronological, strictly ordered and unique.")
    month = day.year, day.month
    state = replace(
        state,
        day=day,
        month=month,
        day_net=state.day_net if state.day == day else Decimal(0),
        month_net=state.month_net if state.month == month else Decimal(0),
        current_cycle=cycle,
        current_cycle_allowed=False,
    )
    if state.pause_remaining:
        remaining = state.pause_remaining - 1
        state = replace(
            state, pause_remaining=remaining, losing_streak=state.losing_streak if remaining else 0
        )
        return CycleRiskDecision(state, False, "LOSS_STREAK_PAUSE")
    limits = capital_limits(state.starting_capital)
    reason = (
        "DAILY_LOSS_LIMIT"
        if state.day_net <= -limits.daily
        else "MONTHLY_LOSS_LIMIT"
        if state.month_net <= -limits.monthly
        else None
    )
    return CycleRiskDecision(
        replace(state, current_cycle_allowed=reason is None), reason is None, reason
    )


def _tracks_resume(current: Model6State) -> bool:
    """Only enforced (NIFTY) partner states carry the resume flags; logged-only chains never alert."""
    fields = type(current).model_fields
    # Scaled chains inherit the partner states but log their limits ("risk_flags"): the pause
    # there is hypothetical, so no resume alert.
    return "pause_ended" in fields and "risk_flags" not in fields


def with_resume_alert(
    before: State, result: OptionTransition, state_model: Any
) -> OptionTransition:
    """Add LOSS_STREAK_RESUMED once, on the transition that first records the resumption."""
    after = state_model.model_validate_json(result.state_json)
    if not getattr(after, "pause_resumed", False) or LOSS_STREAK_RESUMED in result.reasons:
        return result
    if getattr(state_model.model_validate(before.read()), "pause_resumed", False):
        return result
    return result.model_copy(update={"reasons": (*result.reasons, LOSS_STREAK_RESUMED)[:16]})


def risk_gate[S: Model6State](current: S, frame: OptionFrame) -> tuple[S, bool, str | None]:
    """Entry gate: per-chain streak pause and daily/monthly loss limits (NIFTY enforced)."""
    context = frame.execution.read() if frame.execution else {}
    scheduled = current.scheduled_at
    if scheduled is None:
        raise ValueError("Risk gate requires a scheduled entry")
    if Decimal(str(context.get("starting_capital", "0"))) != PARTNER_RISK_CAPITAL:
        return current, False, "WAITING_FOR_MATCHING_EXECUTION_ACCOUNT"
    risk: RiskState | None = getattr(current, "risk")  # noqa: B009
    if risk is None:
        status = context.get("prior_risk_status")
        if status == "PENDING":
            return current, False, "WAITING_FOR_PRIOR_CYCLE_RESULT"
        if status == "READY":
            risk = _RISK.validate_python(context["prior_risk"])
        elif status == "NONE":
            risk = initial_risk_state()
        else:
            return current, False, "WAITING_FOR_PRIOR_RISK_STATE"
        current = current.model_copy(update={"risk": risk})
        if _tracks_resume(current):
            current = current.model_copy(
                update={"pause_ended": bool(context.get("prior_pause_ended"))}
            )
    if not getattr(current, "risk_prepared"):  # noqa: B009
        cycle = WeeklyCycle(
            current.binding.scope.expiry, scheduled.astimezone(EXCHANGE_ZONE).date(), "READY"
        )
        decision = (
            prepare_same_day_cycle(risk, cycle)
            if cycle.entry_session >= cycle.expiry
            else prepare_cycle(risk, cycle)
        )
        current = current.model_copy(update={"risk": decision.state, "risk_prepared": True})
        if _tracks_resume(current):
            if decision.reason == "LOSS_STREAK_PAUSE" and not decision.state.pause_remaining:
                current = current.model_copy(update={"pause_ended": True})  # last paused cycle
            elif decision.allowed and getattr(current, "pause_ended"):  # noqa: B009
                # D05: trading resumes automatically after the pause, with an alert.
                current = current.model_copy(update={"pause_ended": False, "pause_resumed": True})
        if not decision.allowed:
            return (
                current.model_copy(update={"phase": "SKIPPED", "reason": decision.reason}),
                False,
                decision.reason,
            )
    return current, True, None


def booking_time(risk: RiskState, closed_at: datetime) -> datetime:
    """Clamp a close to the position's own two sessions.

    A late official settlement (manual resolution on a later date) belongs to the expiry
    session, so the daily and monthly counters land on the day the cycle actually ended.
    """
    cycle = risk.current_cycle
    if cycle is None:
        return closed_at
    day = closed_at.astimezone(EXCHANGE_ZONE).date()
    if cycle.entry_session <= day <= cycle.expiry:
        return closed_at
    clamped = cycle.expiry if day > cycle.expiry else cycle.entry_session
    return datetime.combine(clamped, SESSION_CLOSE, EXCHANGE_ZONE)


def record_risk_result[S: Model6State](current: S, context: Mapping[str, Any]) -> S:
    """Book the closed position's net result once; zero is neither win nor loss."""
    risk: RiskState | None = getattr(current, "risk")  # noqa: B009
    if (
        risk is None
        or context.get("last_closed_position_id") != str(current.signal_id)
        or getattr(current, "risk_result") is not None  # noqa: B009
    ):
        return current
    updated, result = record_priced_result(
        risk,
        booking_time(risk, datetime.fromisoformat(context["last_closed_at"])),
        Decimal(str(context["last_realized_net"])),
    )
    return current.model_copy(update={"risk": updated, "risk_result": result})
