"""Causal Model 2 entry selection and exit decisions for the paper runtime."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal, DecimalException

from app.application.live.model2_paper import OpenModel2Position
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.features import Fidelity
from app.domain.model2.approved_specification import decimal_rule
from app.domain.model2.calendar import WeeklyCycle
from app.domain.model2.clock import choose_exit_reason
from app.domain.model2.market import BAR_INTERVAL, EXCHANGE_ZONE, exchange_time
from app.domain.model2.models import SelectionDecision
from app.domain.model2.parameters import Model2Parameters
from app.domain.model2.selection import ContractLookup, select_condor


@dataclass(frozen=True, slots=True)
class EntrySignal:
    decision: SelectionDecision
    cut: InputEnvelope
    bar_sequences: tuple[int, ...] = ()


def entry_window_deadline(cycle: WeeklyCycle, at: datetime) -> datetime | None:
    first = datetime.combine(cycle.entry_session, time(15, 20), tzinfo=EXCHANGE_ZONE)
    for start in (first, first + BAR_INTERVAL):
        end = start + timedelta(minutes=1)
        if start <= at < end:
            return end
    return None


def select_entry(
    cycle: WeeklyCycle,
    cut: InputEnvelope,
    *,
    spot: InputEnvelope,
    vix: InputEnvelope,
    spot_key: str,
    vix_key: str,
    contracts: ContractLookup,
) -> EntrySignal:
    """Use the same completed 15:15–15:20 bar throughout both attempts."""
    end = datetime.combine(cycle.entry_session, time(15, 20), tzinfo=EXCHANGE_ZONE)
    if entry_window_deadline(cycle, cut.available_at) is None:
        return EntrySignal(SelectionDecision(None, "ENTRY_WINDOW_CLOSED"), cut)
    if spot_key == vix_key:
        raise ValueError("The pinned spot and VIX instruments must be distinct.")
    spot_close = _entry_close(spot, cut, spot_key, end)
    vix_close = _entry_close(vix, cut, vix_key, end)
    if spot_close is None or vix_close is None:
        return EntrySignal(SelectionDecision(None, "WAITING_FOR_ENTRY_BARS"), cut)
    return EntrySignal(
        select_condor(cycle, spot_close, vix_close, Model2Parameters(), contracts),
        cut,
        (spot.sequence, vix.sequence),
    )


def _entry_close(bar: InputEnvelope, cut: InputEnvelope, key: str, end: datetime) -> Decimal | None:
    if (
        bar.kind != InputKind.BAR_FINAL
        or bar.origin != InputOrigin.REST_HISTORY
        or bar.instrument_key != key
        or bar.payload.get("fidelity") != Fidelity.PROVIDER_COMPLETE
        or bar.stream_id != cut.stream_id
        or bar.runtime_epoch != cut.runtime_epoch
        or bar.connection_generation != cut.connection_generation
        or bar.sequence > cut.sequence
        or bar.available_at > cut.available_at
        or bar.source_at != end
    ):
        return None
    try:
        start = datetime.fromisoformat(bar.payload["start"])
        actual_end = datetime.fromisoformat(bar.payload["end"])
        close = Decimal(bar.payload["close"])
    except (KeyError, ValueError, TypeError, DecimalException):
        return None
    if start != end - BAR_INTERVAL or actual_end != end or not close.is_finite() or close <= 0:
        return None
    return close


def decide_exit(
    position: OpenModel2Position,
    cut: InputEnvelope,
    *,
    liquidation_debit_points: Decimal | None,
    emergency: bool = False,
) -> str | None:
    """Decide from the qualified price at a persisted monitoring cut."""
    at = exchange_time(cut.available_at)
    cycle = position.selection.cycle
    if at <= position.entry.at or at.date() not in {cycle.entry_session, cycle.expiry}:
        return None
    reasons = ["EMERGENCY"] if emergency else []
    if at.date() == cycle.expiry and at.time() >= time(14, 30):
        reasons.append("TIME")
    if liquidation_debit_points is not None:
        if not liquidation_debit_points.is_finite():
            raise ValueError("Liquidation debit must be finite.")
        credit = position.entry.cash_flow() / position.selection.quantity
        profit = credit - liquidation_debit_points
        if profit <= -credit * decimal_rule("stop_loss_fraction_of_credit"):
            reasons.append("STOP")
        if profit >= credit * decimal_rule("profit_target_fraction_of_credit"):
            reasons.append("TARGET")
    return choose_exit_reason(tuple(reasons))
