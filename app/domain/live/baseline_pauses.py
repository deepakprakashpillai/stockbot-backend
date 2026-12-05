"""Replay a comparison baseline through the partner rupee-risk rules (Section 18 / D04).

The comparison backtest must apply the same pauses as paper so the trade counts match.
The rules are the frozen Model 2 machinery plus the partner same-day variant: a trade whose
maximum loss exceeds Rs 12,500 is skipped, then Rs 7,500 daily and Rs 20,000 monthly loss
limits and a two-cycle pause after three straight losses (zero is not a loss). Each
(model, index) chain keeps its own counters. NIFTY enforces; Sensex and Bank Nifty are
only flagged (MAXLOSS_OVER, WOULD_PAUSE_*), exactly like their paper adapters.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal

from app.domain.live.partner_risk import initial_risk_state, prepare_same_day_cycle
from app.domain.model2.calendar import WeeklyCycle
from app.domain.model2.market import EXCHANGE_ZONE
from app.domain.model2.risk import RiskState, prepare_cycle, record_priced_result

BASELINE_MAX_LOSS_INR = Decimal(12500)
ENFORCED_INDEX = "NIFTY"
PAUSE_REASONS = frozenset({"LOSS_STREAK_PAUSE", "DAILY_LOSS_LIMIT", "MONTHLY_LOSS_LIMIT"})
SKIP_MAXLOSS = "SKIP_MAXLOSS"
_WOULD = {
    "LOSS_STREAK_PAUSE": "WOULD_PAUSE_STREAK",
    "DAILY_LOSS_LIMIT": "WOULD_PAUSE_DAILY",
    "MONTHLY_LOSS_LIMIT": "WOULD_PAUSE_MONTHLY",
}


@dataclass(frozen=True, slots=True)
class BaselineCycle:
    key: str
    model: str
    index: str
    entry_session: date
    expiry: date
    net_pnl_inr: Decimal
    maximum_loss_inr: Decimal | None = None


@dataclass(frozen=True, slots=True)
class ReplayedCycle:
    cycle: BaselineCycle
    survives: bool
    reason: str | None
    enforced: bool
    flags: tuple[str, ...] = ()


def _booked(expiry: date) -> datetime:
    return datetime.combine(expiry, time(15, 30), EXCHANGE_ZONE)


def replay_baseline_pauses(cycles: Sequence[BaselineCycle]) -> tuple[ReplayedCycle, ...]:
    """Return one verdict per baseline cycle, in (model, index, entry, expiry) order."""
    chains: dict[tuple[str, str], list[BaselineCycle]] = {}
    for cycle in cycles:
        chains.setdefault((cycle.model, cycle.index), []).append(cycle)
    results: list[ReplayedCycle] = []
    for chain in chains.values():
        ordered = sorted(chain, key=lambda row: (row.entry_session, row.expiry, row.key))
        state: RiskState = initial_risk_state()
        for cycle in ordered:
            enforced = cycle.index == ENFORCED_INDEX
            schedule = WeeklyCycle(cycle.expiry, cycle.entry_session, "READY")
            decision = (
                prepare_same_day_cycle(state, schedule)
                if cycle.entry_session >= cycle.expiry
                else prepare_cycle(state, schedule)
            )
            state = decision.state
            flags: tuple[str, ...] = ()
            if not decision.allowed:
                reason = decision.reason or "RISK_PAUSE"
                if enforced:
                    results.append(ReplayedCycle(cycle, False, reason, True))
                    continue
                flags = (_WOULD.get(reason, "WOULD_PAUSE"),)
                state = replace(state, current_cycle_allowed=True)  # logged only: it still trades
            loss = cycle.maximum_loss_inr
            if loss is not None and loss > BASELINE_MAX_LOSS_INR:
                if enforced:
                    results.append(ReplayedCycle(cycle, False, SKIP_MAXLOSS, True))
                    continue
                flags = (*flags, "MAXLOSS_OVER")
            state, _ = record_priced_result(state, _booked(cycle.expiry), cycle.net_pnl_inr)
            results.append(ReplayedCycle(cycle, True, None, enforced, flags))
    return tuple(results)
