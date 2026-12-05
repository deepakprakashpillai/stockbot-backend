"""Advance a Model 2 paper intent from journal cuts to an account transition."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from app.application.live.model2_paper import (
    ClosedModel2Position,
    Model2PaperAccount,
    paper_legs,
)
from app.application.live.model2_signals import EntrySignal
from app.domain.live.events import InputEnvelope, InputKind
from app.domain.live.model2_basket import BasketCheck, Model2Basket
from app.domain.live.quotes import QuoteView
from app.domain.model2.market import exchange_time
from app.domain.model2.models import CondorSelection

EXIT_ALERT_DELAY = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class ExitPlan:
    planned_at: datetime
    reason: str
    original_reason: str | None = None
    original_at: datetime | None = None
    evidence_sequences: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class PaperAttempt:
    selection: CondorSelection
    basket: Model2Basket
    exit_plan: ExitPlan | None = None
    initial: BasketCheck | None = None
    exit_alerted: bool = False

    @property
    def exit_alert_after(self) -> datetime | None:
        if self.exit_plan is None or self.exit_alerted:
            return None
        return self.exit_plan.planned_at + EXIT_ALERT_DELAY

    @classmethod
    def entry(
        cls,
        signal: EntrySignal,
        activation: InputEnvelope,
        quote_age: timedelta,
        deadline: datetime,
    ) -> "PaperAttempt":
        selection = signal.decision.selection
        if (
            selection is None
            or len(signal.bar_sequences) != 2
            or signal.cut.sequence >= activation.sequence
            or signal.cut.available_at > activation.available_at
            or signal.cut.stream_id != activation.stream_id
            or signal.cut.runtime_epoch != activation.runtime_epoch
            or signal.cut.connection_generation != activation.connection_generation
        ):
            raise ValueError("An entry requires a prior qualified Model 2 signal.")
        return cls(
            selection,
            Model2Basket(paper_legs(selection, closing=False), activation, quote_age, deadline),
        )

    @classmethod
    def exit(
        cls,
        account: Model2PaperAccount,
        plan: ExitPlan,
        activation: InputEnvelope,
        quote_age: timedelta,
    ) -> "PaperAttempt":
        if account.position is None or plan.planned_at > activation.available_at:
            raise ValueError("An exit requires an open position and an available plan.")
        selection = account.position.selection
        return cls(
            selection,
            Model2Basket(paper_legs(selection, closing=True), activation, quote_age),
            plan,
        )

    def advance(
        self,
        account: Model2PaperAccount,
        cut: InputEnvelope,
        books: Mapping[str, QuoteView],
        last_update: InputEnvelope,
        *,
        session_ready: bool,
    ) -> "AttemptResult":
        """Return the next attempt and account state together for atomic persistence."""
        if (
            cut.kind == InputKind.GAP
            or cut.stream_id != self.basket.activation.stream_id
            or cut.runtime_epoch != self.basket.activation.runtime_epoch
            or cut.connection_generation != self.basket.activation.connection_generation
        ):
            return AttemptResult(account, None, "INTENT_INTERRUPTED")
        deadline = self.basket.entry_deadline
        if deadline is not None and cut.available_at >= deadline:
            if self.initial is not None:
                return AttemptResult(account, None, "SKIP_WINDOW")
            reason = "ENTRY_RETRY_PENDING" if exchange_time(deadline).minute == 21 else "SKIP_LEGS"
            return AttemptResult(account, None, reason)
        if self.initial is not None and cut.sequence <= self.initial.cut.sequence:
            return AttemptResult(account, self)

        check = self.basket.check(cut, books, last_update, session_ready=session_ready)
        if self.initial is None or check is None:
            return AttemptResult(account, replace(self, initial=check))
        if cut.available_at < self.initial.recheck_due_at:
            return AttemptResult(account, self)
        if self.exit_plan is None:
            account, rejection = account.enter(self.selection, self.initial, check)
            return AttemptResult(account, None, rejection or "PAPER_OPENED")
        account, closed = account.close(
            self.initial,
            check,
            planned_exit_at=self.exit_plan.planned_at,
            reason=self.exit_plan.reason,
        )
        return AttemptResult(account, None, "PAPER_CLOSED", closed)


@dataclass(frozen=True, slots=True)
class AttemptResult:
    account: Model2PaperAccount
    attempt: PaperAttempt | None
    outcome: str | None = None
    closed: ClosedModel2Position | None = None
