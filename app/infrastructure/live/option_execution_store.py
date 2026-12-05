"""Expanded basket execution on the existing fenced paper ledger."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, DecimalException
from typing import Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.application.live.option_execution_checkpoint import (
    OptionExecutionCheckpoint,
    OptionRetry,
    PendingOptionRequest,
)
from app.db.models.live import (
    LiveDecision,
    LiveInputEvent,
    LiveInstrumentSnapshot,
    LivePolicy,
    LiveTrialSession,
)
from app.db.models.option_market import OptionMarketPreparation
from app.db.models.option_strategy import OptionStrategyInstance
from app.db.repositories.option_strategy import unresolved_option_blocker
from app.domain.live.algorithm import IntentAction, State
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin
from app.domain.live.expiry_condors import MODEL4_PARTNER_POLICY_VERSION
from app.domain.live.model2_basket import BasketLeg
from app.domain.live.model2_expanded import PARTNER_POLICY_VERSION as MODEL2_PARTNER_POLICY_VERSION
from app.domain.live.option_calendar import OptionCalendar
from app.domain.live.option_execution import (
    EntryAssessment,
    OptionAccount,
    OptionAttempt,
    OptionFill,
    maximum_loss,
    terminal_cash_flow,
)
from app.domain.live.option_marks import BasketMark, basket_mark
from app.domain.live.option_operator import FlattenCommand, plan_paper_flatten
from app.domain.live.option_settlement import SettlementResult, settle_basket, settlement_times
from app.domain.live.option_strategy import (
    BasketRequest,
    EntryAcceptance,
    FrozenModel,
    OptionCheckpoint,
    OptionIndex,
    OptionModel,
    OptionPosition,
    PositionStatus,
    StrategyBinding,
)
from app.domain.live.paper import Fill, Intent, Leg, Side
from app.domain.live.partner_risk import feed_gap_context, prior_risk_context
from app.domain.live.scaled_strategy import (
    SCALED_MARGIN_CAP,
    SCALED_MARGIN_MULTIPLE,
    SCALED_MAX_LOSS_FLAG,
    SCALED_MINIMUM_CREDIT_RATE,
    SCALED_MODEL2_PARTNER_POLICY_VERSION,
    SCALED_MODEL4_PARTNER_POLICY_VERSION,
    SCALED_PARTNER_POLICY_VERSIONS,
)
from app.domain.live.values import canonical_hash, canonical_json
from app.domain.model2.market import EXCHANGE_ZONE
from app.domain.model2.models import Side as ModelSide
from app.infrastructure.live.input_store import as_envelope
from app.infrastructure.live.model2_store import model2_books
from app.infrastructure.live.option_metadata import daily_master_from_snapshots
from app.infrastructure.live.option_settlement_store import persist_settlement, visible_publication
from app.infrastructure.live.paper_store import persist_paper_fill

PARTNER_POLICY_VERSIONS = frozenset(
    {
        MODEL4_PARTNER_POLICY_VERSION,
        MODEL2_PARTNER_POLICY_VERSION,
        SCALED_MODEL2_PARTNER_POLICY_VERSION,
        SCALED_MODEL4_PARTNER_POLICY_VERSION,
    }
)
OPEN_SESSION_STATES = ("STARTING", "WARMING", "RUNNING", "PAUSED")

SIMULATOR = "stockbot.option-paper.v1"


class OptionPaperPolicy(FrozenModel):
    version: Literal["stockbot.option-paper.v1"]
    max_quote_age_ms: int = Field(gt=0, le=60_000, strict=True)


class OptionExecutionSettings(FrozenModel):
    policy_id: UUID
    policy_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    capital: Decimal = Field(gt=0, allow_inf_nan=False, max_digits=28, decimal_places=10)
    fixture_window: tuple[datetime, datetime] | None = None


class OptionExecutionStore:
    """Stage projection and ledger effects; the runtime owns the transaction."""

    def __init__(
        self,
        session: Session,
        trial: LiveTrialSession,
        binding: StrategyBinding,
        checkpoint: OptionCheckpoint,
    ) -> None:
        self.session, self.trial, self.binding = session, trial, binding
        self.settings = OptionExecutionSettings.model_validate(
            trial.definition["algorithm"]["option_execution"]
        )
        policy = session.get(LivePolicy, self.settings.policy_id)
        if (
            policy is None
            or policy.kind != "PAPER"
            or policy.fixture_only != binding.fixture_only
            or canonical_hash(policy.body) != self.settings.policy_hash
            or policy.body_hash != self.settings.policy_hash
            or (
                not binding.scope.shadow
                and (
                    trial.paper_policy_id != policy.id
                    or trial.starting_capital != self.settings.capital
                )
            )
            or (not binding.fixture_only and self.settings.fixture_window is not None)
        ):
            raise LiveDomainError("Expanded execution policy does not match its pinned trial")
        self.policy = OptionPaperPolicy.model_validate(policy.body)
        self.state = (
            OptionExecutionCheckpoint.restore(
                checkpoint.execution,
                self.observation,
                cursor=checkpoint.sequence,
            )
            if checkpoint.execution is not None
            else OptionExecutionCheckpoint(OptionAccount(), None)
        )
        if (checkpoint.position is not None) != (self.state.account.entry is not None):
            raise LiveDomainError("Expanded position has no saved execution account")
        if checkpoint.pending_request != self.request:
            raise LiveDomainError("Expanded request and execution projection disagree")
        self.fill: OptionFill | None = None
        self.staged: PendingOptionRequest | None = None
        self.notices: list[str] = []
        self.mark: BasketMark | None = None
        self.mark_sequence: int | None = None
        self.settlement: tuple[UUID, SettlementResult, InputEnvelope] | None = None
        self._carry: dict[str, object] | None = None

    def _partner_context(self) -> dict[str, object]:
        """Partner-policy evidence: feed-gap history, prior-cycle risk and Model 2 overlap."""
        recovery = self.state.recovery
        extra: dict[str, object] = feed_gap_context(
            recovery.gaps, blocked=recovery.blocked, healthy_since=recovery.healthy_since
        )
        if (
            self.state.account.entry is None
            and not self.state.account.trades
            and not self.state.signal_complete
            and self.request is None
        ):
            if self._carry is None:
                self._carry = self._load_carry()
            extra.update(self._carry)
        return extra

    def _load_carry(self) -> dict[str, object]:
        scope = self.binding.scope
        chain = (
            OptionStrategyInstance.owner == scope.owner,
            OptionStrategyInstance.model == scope.model.value,
            OptionStrategyInstance.index_name == scope.index.value,
            OptionStrategyInstance.shadow == scope.shadow,
            OptionStrategyInstance.expiry < scope.expiry,
            *(
                (OptionStrategyInstance.configuration == scope.configuration,)
                if scope.shadow
                else ()
            ),
        )
        rows = self.session.execute(
            select(LiveTrialSession.state, LiveTrialSession.checkpoint)
            .join(OptionStrategyInstance, OptionStrategyInstance.session_id == LiveTrialSession.id)
            .where(*chain)
            .order_by(OptionStrategyInstance.expiry.desc())
            .limit(16)
        ).all()
        carry: dict[str, object] = dict(prior_risk_context([(row[0], row[1]) for row in rows]))
        if scope.model == OptionModel.MODEL4:
            # D04: Model 2 may be open; the strategy logs OVERLAP_M2 rather than refusing.
            others = self.session.execute(
                select(LiveTrialSession.id, LiveTrialSession.checkpoint)
                .join(
                    OptionStrategyInstance, OptionStrategyInstance.session_id == LiveTrialSession.id
                )
                .where(
                    OptionStrategyInstance.owner == scope.owner,
                    OptionStrategyInstance.model == OptionModel.MODEL2.value,
                    OptionStrategyInstance.index_name == scope.index.value,
                    OptionStrategyInstance.shadow.is_(False),
                    LiveTrialSession.state.in_(OPEN_SESSION_STATES),
                )
            ).all()
            carry["overlap_m2_session_ids"] = sorted(
                str(row[0]) for row in others if row[1].get("position") is not None
            )
        return carry

    def observation(self, sequence: int) -> InputEnvelope:
        row = self.session.get(LiveInputEvent, sequence)
        if row is None:
            raise LiveDomainError("Expanded execution journal evidence is unavailable")
        return as_envelope(row)

    @property
    def request(self) -> BasketRequest | None:
        return (
            self.state.attempt.request
            if self.state.attempt
            else self.state.pending.request
            if self.state.pending
            else None
        )

    def activation_key(self, request: BasketRequest) -> str:
        key = f"option-intent-activation:{request.id}"
        if self.state.activation_generation:
            key += f":resume:{self.state.activation_generation}:{self.trial.current_stream_id}"
        return key

    def context(self) -> State:
        settled = self.state.account.settlements[-1] if self.state.account.settlements else None
        trade = self.state.account.trades[-1] if self.state.account.trades else None
        settled_last = settled is not None and (
            trade is None or settled.result.applied_at >= trade.exit.at
        )
        return State.freeze(
            "stockbot.option-execution-context.v1",
            {
                "outcome": self.state.outcome,
                "starting_capital": self.settings.capital,
                "last_closed_position_id": str(settled.result.position_id)
                if settled_last and settled
                else str(self.state.account.trades[-1].entry.request.position_id)
                if self.state.account.trades
                else None,
                "last_closed_at": settled.result.applied_at
                if settled_last and settled
                else self.state.account.trades[-1].exit.at
                if self.state.account.trades
                else None,
                "last_realized_net": settled.result.net_pnl
                if settled_last and settled
                else self.state.account.trades[-1].net_pnl
                if self.state.account.trades
                else None,
                "pending_request_id": str(self.request.id) if self.request else None,
                "retry_at": self.state.retry.at if self.state.retry else None,
                "retry_position_id": str(self.state.retry.position_id)
                if self.state.retry
                else None,
                "open_position_id": str(self.state.account.entry.request.position_id)
                if self.state.account.entry
                else None,
                "entry_rejection": self.state.entry_assessment.rejection
                if self.state.entry_assessment
                else None,
                "entry_flags": list(self.state.entry_assessment.flags)
                if self.state.entry_assessment
                else [],
                "signal_complete": self.state.signal_complete,
                "entry_credit_points": self.state.account.entry.cash_flow
                / self.state.account.entry.request.basket.legs[0].lot_size
                if self.state.account.entry
                else None,
                "mark_ready": self.mark is not None and self.state.account.entry is not None,
                "mark_sequence": self.mark_sequence,
                "closing_mid_points": self.mark.mid_points if self.mark else None,
                "closing_executable_points": self.mark.executable_points if self.mark else None,
                "mark_evidence": list(self.mark.evidence) if self.mark else [],
                "operator_flatten": self.state.operator_flatten.model_dump(mode="json")
                if self.state.operator_flatten
                else None,
                "recovering": self.state.recovery.blocked,
                "settlement_status": "SETTLED"
                if settled_last and self.state.account.entry is None
                else "UNRESOLVED"
                if self.state.unresolved_at
                else "AWAITING_SETTLEMENT"
                if self.state.awaiting_since
                else None,
                "provisional_spot": self.state.provisional_spot,
                "provisional_source_sequence": self.state.provisional_source_sequence,
                "provisional_net_estimate": self.state.account.entry.cash_flow
                + terminal_cash_flow(
                    self.state.account.entry.request.basket, Decimal(self.state.provisional_spot)
                )
                - Decimal(100 * len(self.state.account.entry.request.basket.legs))
                if self.state.provisional_spot is not None and self.state.account.entry
                else None,
                "provisional": self.state.provisional_spot is not None
                and self.state.account.entry is not None,
                **(
                    self._partner_context()
                    if self.binding.policy_version in PARTNER_POLICY_VERSIONS
                    else {}
                ),
            },
        )

    def project(self, checkpoint: OptionCheckpoint) -> OptionCheckpoint:
        entry = self.state.account.entry
        position = (
            OptionPosition(
                id=entry.request.position_id,
                basket=entry.request.basket,
                status=PositionStatus.OPEN,
            )
            if entry
            else None
        )
        if position is not None and checkpoint.position is not None:
            if (position.id, position.basket) != (
                checkpoint.position.id,
                checkpoint.position.basket,
            ):
                raise LiveDomainError("Expanded held basket and ledger account disagree")
            position = checkpoint.position
        if position is not None and self.state.awaiting_since is not None:
            position = position.model_copy(
                update={
                    "status": PositionStatus.UNRESOLVED
                    if self.state.unresolved_at
                    else PositionStatus.AWAITING_SETTLEMENT
                }
            )
        return checkpoint.model_copy(
            update={
                "position": position,
                "pending_request": self.request,
                "execution": self.state.snapshot(),
            }
        )

    def advance(
        self,
        cut: InputEnvelope,
        market: State | None,
        *,
        calendar: OptionCalendar | None = None,
        observations: tuple[InputEnvelope, ...] = (),
        trading_enabled: bool = True,
    ) -> None:
        self.mark = None
        self.mark_sequence = None
        if self._settlement_lifecycle(cut, market, calendar, observations):
            return
        was_blocked = self.state.recovery.blocked
        recovery = self.state.recovery.advance(cut, healthy=self._healthy(cut, market))
        self.state = replace(self.state, recovery=recovery)
        if cut.kind == InputKind.GAP:
            self.notices.append("OPTION_FEED_GAP")
        if was_blocked and not recovery.blocked:
            self.notices.append("OPTION_FEED_RECOVERED")
        manual = self.state.operator_flatten
        allowed = (
            trading_enabled or (manual is not None and manual.status == "ACTIVE")
        ) and not recovery.blocked
        if (
            allowed
            and self.state.account.entry is not None
            and self.binding.scope.model
            in {
                OptionModel.MODEL2,
                OptionModel.MODEL4,
            }
        ):
            held = self.state.account.entry.request.basket
            window = self.settings.fixture_window
            if (
                window is None
                and market is not None
                and market.read().get("market_window") is not None
            ):
                raw = market.read()["market_window"]
                window = (datetime.fromisoformat(raw[0]), datetime.fromisoformat(raw[1]))
            segment = (
                "FIXTURE"
                if self.binding.fixture_only
                else ("BSE_FO" if self.binding.scope.index == OptionIndex.SENSEX else "NSE_FO")
            )
            legs = tuple(
                BasketLeg(leg.key, ModelSide(leg.side), leg.lot_size, leg.tick_size)
                for leg in held.legs
            )
            books, update, _ = model2_books(
                self.session, cut, legs, market_window=window, segment=segment
            )
            self.mark = basket_mark(
                held,
                cut,
                books,
                update,
                max_age=timedelta(milliseconds=self.policy.max_quote_age_ms),
            )
            self.mark_sequence = cut.sequence if self.mark else None
        if self.state.retry is not None and cut.available_at >= self.state.retry.at + timedelta(
            seconds=60
        ):
            self.state = replace(self.state, retry=None, outcome="SKIP_LEGS", signal_complete=True)
            self.notices.append("SKIP_LEGS")
        pending = self.state.pending
        if pending is not None:
            request = pending.request
            deadline = pending.scheduled_at + timedelta(seconds=60)
            if request.action == IntentAction.ENTRY and cut.available_at >= deadline:
                self._expire(request, pending.scheduled_at)
                return
            if cut.kind != InputKind.INTENT_ACTIVATION or cut.payload.get("intent_id") != str(
                request.id
            ):
                return
            if (
                cut.payload.get("trial_id") != str(self.trial.id)
                or cut.system_event_key != self.activation_key(request)
                or pending.source.sequence >= cut.sequence
                or pending.source.available_at > cut.available_at
                or self.binding.fixture_only != ("FIXTURE_ONLY" in cut.quality)
            ):
                raise LiveDomainError("Expanded activation does not match the saved request")
            self.session.execute(
                text("""
                UPDATE paper_intents SET state='ACTIVE',activation_sequence=:sequence
                WHERE session_id=:sid AND id=:id AND state='PENDING_ACTIVATION'
            """),
                {"sid": self.trial.id, "id": request.id, "sequence": cut.sequence},
            )
            activated = OptionAttempt(
                request,
                cut,
                pending.source.available_at,
                timedelta(milliseconds=self.policy.max_quote_age_ms),
                pending.scheduled_at,
                request.attempt_number,
            )
            self.state = replace(
                self.state, pending=None, attempt=activated, outcome="BASKET_ACTIVE"
            )
            self.notices.append("BASKET_ACTIVE")
            return
        attempt = self.state.attempt
        if attempt is None:
            return
        window = self.settings.fixture_window
        if window is None and market is not None:
            raw = market.read().get("market_window")
            if raw is not None:
                window = (datetime.fromisoformat(raw[0]), datetime.fromisoformat(raw[1]))
        segment = (
            "FIXTURE"
            if self.binding.fixture_only
            else ("BSE_FO" if self.binding.scope.index == OptionIndex.SENSEX else "NSE_FO")
        )
        legs = tuple(
            BasketLeg(leg.key, ModelSide(leg.side), leg.lot_size, leg.tick_size)
            for leg in attempt.request.basket.legs
        )
        books, update, _ = model2_books(
            self.session, cut, legs, market_window=window, segment=segment
        )
        step = attempt.advance(cut, books, update, session_ready=allowed and update is not None)
        self.state = replace(self.state, attempt=step.attempt)
        if step.assessment is not None:
            self.state = replace(self.state, entry_assessment=step.assessment)
            if step.assessment.rejection is not None:
                self.session.execute(
                    text("""
                    UPDATE paper_intents SET state='REJECTED',reason=:reason
                    WHERE session_id=:sid AND id=:id AND state='ACTIVE'
                """),
                    {
                        "sid": self.trial.id,
                        "id": attempt.request.id,
                        "reason": step.assessment.rejection,
                    },
                )
                self.state = replace(
                    self.state, retry=None, signal_complete=True, outcome=step.assessment.rejection
                )
                self.notices.append(step.assessment.rejection)
                return
        if step.alert:
            self.notices.append("PAPER_EXIT_DELAY_ALERT")
        if step.retry_at is not None or step.outcome in {"SKIP_LEGS", "SKIP_WINDOW"}:
            self._expire(attempt.request, attempt.scheduled_at, final_reason=step.outcome)
        if step.fill is not None:
            self.fill = step.fill
            self.state = replace(
                self.state,
                account=self.state.account.apply(step.fill),
                outcome=step.outcome,
                signal_complete=True,
            )
            self.notices.append(step.outcome or "PAPER_FILL")
            if (
                step.fill.request.action == IntentAction.EXIT
                and self.state.operator_flatten is not None
            ):
                self.state = replace(
                    self.state,
                    operator_flatten=self.state.operator_flatten.model_copy(
                        update={"status": "CLOSED", "completed_at": step.fill.at}
                    ),
                )
                self.notices.append("OPERATOR_PAPER_FLATTEN_CLOSED")

    def _healthy(self, cut: InputEnvelope, market: State | None) -> bool:
        held = self.state.account.entry
        request = self.request
        basket = held.request.basket if held else request.basket if request else None
        if market is None:
            return False
        raw = market.read().get("market_window")
        window = self.settings.fixture_window or (
            (datetime.fromisoformat(raw[0]), datetime.fromisoformat(raw[1])) if raw else None
        )
        segment = (
            "FIXTURE"
            if self.binding.fixture_only
            else "BSE_FO"
            if self.binding.scope.index == OptionIndex.SENSEX
            else "NSE_FO"
        )
        if basket is None:
            if window is None or not window[0] <= cut.available_at < window[1]:
                return False
            profile = market.read().get("profile", {})
            keys = (profile.get("spot_key"), profile.get("vix_key"))
            if not all(keys):
                return False
            visible = (
                LiveInputEvent.stream_id == cut.stream_id,
                LiveInputEvent.runtime_epoch == cut.runtime_epoch,
                LiveInputEvent.connection_generation == cut.connection_generation,
                LiveInputEvent.sequence <= cut.sequence,
                LiveInputEvent.available_at <= cut.available_at,
            )
            gap = (
                self.session.scalar(
                    select(LiveInputEvent.sequence)
                    .where(*visible, LiveInputEvent.kind == InputKind.GAP)
                    .order_by(LiveInputEvent.sequence.desc())
                    .limit(1)
                )
                or 0
            )
            status = self.session.scalar(
                select(LiveInputEvent)
                .where(
                    *visible,
                    LiveInputEvent.sequence > gap,
                    LiveInputEvent.kind == InputKind.MARKET_STATUS,
                    LiveInputEvent.origin == InputOrigin.WS_UPDATE,
                )
                .order_by(LiveInputEvent.sequence.desc())
                .limit(1)
            )
            if (
                status is None
                or status.payload.get("segment_status", {}).get(segment) != "NORMAL_OPEN"
            ):
                return False
            for key in keys:
                row = self.session.scalar(
                    select(LiveInputEvent)
                    .where(
                        *visible,
                        LiveInputEvent.sequence > gap,
                        LiveInputEvent.instrument_key == key,
                        LiveInputEvent.kind == InputKind.QUOTE_PATCH,
                        LiveInputEvent.origin == InputOrigin.WS_UPDATE,
                    )
                    .order_by(LiveInputEvent.sequence.desc())
                    .limit(1)
                )
                if row is None or not timedelta(
                    0
                ) <= cut.available_at - row.received_at <= timedelta(seconds=2):
                    return False
                price = Decimal(str(row.payload.get("fields", {}).get("last_price", "0")))
                if not price.is_finite() or price <= 0:
                    return False
            return True
        legs = tuple(
            BasketLeg(leg.key, ModelSide(leg.side), leg.lot_size, leg.tick_size)
            for leg in basket.legs
        )
        books, update, _ = model2_books(
            self.session, cut, legs, market_window=window, segment=segment
        )
        return (
            basket_mark(
                basket,
                cut,
                books,
                update,
                max_age=timedelta(milliseconds=self.policy.max_quote_age_ms),
            )
            is not None
        )

    def _settlement_lifecycle(
        self,
        cut: InputEnvelope,
        market: State | None,
        calendar: OptionCalendar | None,
        observations: tuple[InputEnvelope, ...],
    ) -> bool:
        entry = self.state.account.entry
        if entry is None:
            return False
        close, deadline = (
            settlement_times(calendar, self.binding.scope.expiry)
            if calendar
            else (self.state.awaiting_since, None)
        )
        if close is None or cut.available_at < close:
            return False
        if self.state.awaiting_since is None:
            self.state = replace(
                self.state,
                awaiting_since=close,
                attempt=None,
                pending=None,
                retry=None,
                outcome="AWAITING_SETTLEMENT",
            )
            self.session.execute(
                text("""UPDATE paper_intents SET state='CANCELLED',reason='EXPIRY_AWAITING_SETTLEMENT'
                WHERE session_id=:sid AND state IN ('ACTIVE','PENDING_ACTIVATION')"""),
                {"sid": self.trial.id},
            )
            self.notices.append("AWAITING_OFFICIAL_SETTLEMENT")
        if (
            self.state.operator_flatten is not None
            and self.state.operator_flatten.status == "ACTIVE"
        ):
            self.state = replace(
                self.state,
                operator_flatten=self.state.operator_flatten.model_copy(
                    update={"status": "AWAITING_SETTLEMENT"}
                ),
            )
        key = market.read().get("profile", {}).get("spot_key") if market else None
        if self.state.provisional_spot is None and key:
            for row in observations:
                if (
                    row.kind == InputKind.BAR_FINAL
                    and row.origin == InputOrigin.REST_HISTORY
                    and row.instrument_key == key
                    and row.source_at == close
                    and row.payload.get("fidelity") == "PROVIDER_COMPLETE"
                ):
                    value = Decimal(str(row.payload["close"]))
                    if value.is_finite() and value > 0:
                        self.state = replace(
                            self.state,
                            provisional_spot=str(value),
                            provisional_source_sequence=row.sequence,
                        )
        try:
            publication = visible_publication(self.session, self.binding, cut)
        except (LiveDomainError, ValueError):
            self.notices.append("OFFICIAL_SETTLEMENT_EVIDENCE_REJECTED")
            publication = None
        if publication is not None:
            publication_id, evidence = publication
            result = settle_basket(
                entry.request.basket,
                entry.request.position_id,
                entry.cash_flow,
                evidence,
                index=self.binding.scope.index,
                at=cut.available_at,
                closes_at=close,
                fixture_only=self.binding.fixture_only,
            )
            self.state = replace(
                self.state,
                account=self.state.account.settle(result),
                pending=None,
                attempt=None,
                retry=None,
                outcome="OFFICIAL_SETTLED",
                signal_complete=True,
            )
            self.settlement = publication_id, result, cut
            self.notices.append("OFFICIAL_SETTLED")
            if self.state.operator_flatten is not None:
                self.state = replace(
                    self.state,
                    operator_flatten=self.state.operator_flatten.model_copy(
                        update={"status": "SETTLED", "completed_at": cut.available_at}
                    ),
                )
                self.notices.append("OPERATOR_PAPER_FLATTEN_SETTLED")
        elif (
            deadline is not None
            and cut.available_at >= deadline
            and self.state.unresolved_at is None
        ):
            self.state = replace(self.state, unresolved_at=deadline, outcome="UNRESOLVED")
            self.session.execute(
                text(
                    "UPDATE paper_positions SET status='UNRESOLVED' WHERE session_id=:sid AND id=:id AND status='OPEN'"
                ),
                {"sid": self.trial.id, "id": entry.request.position_id},
            )
            self.notices.append("UNRESOLVED_SETTLEMENT_ALERT")
        return True

    def _expire(
        self, request: BasketRequest, scheduled_at: datetime, *, final_reason: str | None = None
    ) -> None:
        outcome = (
            "ENTRY_RETRY_PENDING" if request.attempt_number == 1 else (final_reason or "SKIP_LEGS")
        )
        self.session.execute(
            text("""
            UPDATE paper_intents SET state='EXPIRED',reason=:reason
            WHERE session_id=:sid AND id=:id AND state IN ('ACTIVE','PENDING_ACTIVATION')
        """),
            {"sid": self.trial.id, "id": request.id, "reason": outcome},
        )
        retry = (
            OptionRetry(request.position_id, scheduled_at + timedelta(minutes=5))
            if request.attempt_number == 1
            else None
        )
        self.state = replace(
            self.state,
            pending=None,
            attempt=None,
            retry=retry,
            outcome=outcome,
            signal_complete=request.attempt_number == 2,
        )
        self.notices.append(outcome)

    def stage(
        self, request: BasketRequest, source: InputEnvelope, market: State | None = None
    ) -> None:
        request = BasketRequest.model_validate(request.model_dump(mode="json"))
        if self.request is not None or request.id in self.state.account.applied_requests:
            raise LiveDomainError("Expanded basket request is already outstanding or applied")
        if request.action == IntentAction.ENTRY:
            blocker = unresolved_option_blocker(self.session, self.binding)
            if blocker is not None and blocker != self.trial.id:
                self.state = replace(self.state, signal_complete=True, outcome="SKIP_UNRESOLVED")
                self.notices.append("SKIP_UNRESOLVED")
                return
            if self.state.signal_complete or (
                self.state.entry_signal_id is not None
                and self.state.entry_signal_id != request.position_id
            ):
                raise LiveDomainError(
                    "Expanded expiry signal is finalized or belongs to another identity"
                )
            self._validate_entry_limits(request)
        held = self.state.account.entry
        if (request.action == IntentAction.ENTRY and held is not None) or (
            request.action == IntentAction.EXIT
            and (
                held is None
                or held.request.position_id != request.position_id
                or held.request.basket != request.basket
            )
        ):
            raise LiveDomainError("Expanded request does not match the held account position")
        scheduled = request.scheduled_at
        if scheduled is None and self.binding.fixture_only:
            scheduled = source.available_at
        if scheduled is None:
            raise LiveDomainError("Expanded entry must pin its scheduled decision time")
        snapshots = []
        for leg in request.basket.legs:
            row = self.session.get(LiveInstrumentSnapshot, leg.snapshot_id)
            if (
                row is None
                or row.provider_key != leg.key
                or row.expiry != leg.expiry
                or row.lot_size != leg.lot_size
                or row.tick_size != leg.tick_size
                or row.instrument_type != leg.option_type
                or canonical_hash(row.raw_metadata) != row.content_hash
                or (self.binding.fixture_only != leg.key.startswith("FIXTURE|"))
            ):
                raise LiveDomainError("Expanded request differs from its pinned contract snapshot")
            snapshots.append(row)
        if not self.binding.fixture_only and request.action == IntentAction.ENTRY:
            if market is None:
                raise LiveDomainError("Expanded entry requires its daily contract preparation")
            context = market.read()
            preparation = self.session.get(OptionMarketPreparation, UUID(context["preparation_id"]))
            if (
                preparation is None
                or preparation.body_hash != context["preparation_hash"]
                or canonical_hash(preparation.body) != preparation.body_hash
                or preparation.prepared_at > source.available_at
                or preparation.owner != self.binding.scope.owner
                or preparation.index_name != self.binding.scope.index.value
                or not {str(leg.snapshot_id) for leg in request.basket.legs}
                <= set(preparation.body["instrument_snapshot_ids"])
            ):
                raise LiveDomainError("Expanded entry contracts are outside its causal preparation")
            master = daily_master_from_snapshots(
                snapshots,
                index=self.binding.scope.index,
                session_date=source.available_at.astimezone(EXCHANGE_ZONE).date(),
                underlying_key=context["profile"]["spot_key"],
            )
            if any(
                row.strike != leg.strike or row.option_type != leg.option_type
                for row, leg in zip(master.contracts, request.basket.legs, strict=True)
            ):
                raise LiveDomainError("Expanded strikes differ from the provider contract records")
        if request.action == IntentAction.ENTRY:
            retry = self.state.retry
            if (
                source.available_at < scheduled
                or source.available_at >= scheduled + timedelta(seconds=60)
                or (
                    request.attempt_number == 2
                    and (
                        retry is None
                        or (retry.position_id, retry.at) != (request.position_id, scheduled)
                    )
                )
                or (request.attempt_number == 1 and retry is not None)
            ):
                raise LiveDomainError("Expanded entry does not match its first/retry signal window")
        self.staged = PendingOptionRequest(request, source, scheduled)
        self.state = replace(
            self.state,
            pending=self.staged,
            retry=None,
            outcome="PENDING_ACTIVATION",
            entry_signal_id=request.position_id
            if request.action == IntentAction.ENTRY
            else self.state.entry_signal_id,
        )

    def _validate_entry_limits(self, request: BasketRequest) -> None:
        limits, model = request.entry_acceptance, self.binding.scope.model
        if limits is not None:
            expected = "DEBIT" if model == OptionModel.MONTHLY_HEDGE else "CREDIT"
            if limits.kind != expected:
                raise LiveDomainError("Expanded entry acceptance has the wrong cash-flow direction")
            if (
                model in {OptionModel.MODEL5, OptionModel.MODEL6}
                and limits.maximum_loss_inr is not None
            ):
                raise LiveDomainError("Models 5 and 6 cannot impose a rupee-loss skip")
        if self.binding.fixture_only:
            return
        if limits is None:
            raise LiveDomainError("Real-feed paper entries require explicit final-price acceptance")
        if self.binding.scope.index != OptionIndex.NIFTY:
            if self.binding.policy_version not in SCALED_PARTNER_POLICY_VERSIONS:
                raise LiveDomainError("EXPANDED_SCALED_ENTRY_ACCEPTANCE_NOT_IMPLEMENTED")
            self._validate_scaled_partner_limits(request, limits)
            return
        if model == OptionModel.MODEL4:
            if self.binding.policy_version != MODEL4_PARTNER_POLICY_VERSION:
                raise LiveDomainError("D04_MODEL4_RISK_SCOPE_UNRESOLVED")
            if limits.minimum_credit_points != Decimal(14) or limits.maximum_loss_inr != Decimal(
                12500
            ):
                raise LiveDomainError("Model 4 NIFTY acceptance differs from partner decision D04")
            return
        if model == OptionModel.MONTHLY_HEDGE:
            if limits.maximum_debit_points is not None or limits.maximum_loss_inr is not None:
                raise LiveDomainError("Monthly hedge limits require an explicit sourced policy")
            return
        minimum = {
            OptionModel.MODEL2: Decimal(12),
            OptionModel.MODEL5: Decimal(10),
            OptionModel.MODEL6: Decimal("0.5"),
        }[model]
        cap = Decimal(12500) if model == OptionModel.MODEL2 else None
        if limits.minimum_credit_points != minimum or limits.maximum_loss_inr != cap:
            raise LiveDomainError("Expanded NIFTY acceptance differs from its frozen source rules")

    def _validate_scaled_partner_limits(
        self, request: BasketRequest, limits: EntryAcceptance
    ) -> None:
        """Partner D04-D06 acceptance for Sensex/Bank Nifty; rupee limits are logged, never enforced."""
        model = self.binding.scope.model
        if limits.maximum_loss_inr is not None or limits.maximum_debit_points is not None:
            raise LiveDomainError("Scaled partner entries never enforce a rupee-loss or debit cap")
        if model == OptionModel.MONTHLY_HEDGE:
            if limits.kind != "DEBIT" or limits.margin_multiple is not None:
                raise LiveDomainError("Scaled hedge acceptance differs from its source rules")
            return
        rate = SCALED_MINIMUM_CREDIT_RATE.get(model)
        minimum = limits.minimum_credit_points
        if rate is None or minimum is None:
            raise LiveDomainError("Scaled partner entry needs its minimum-credit acceptance")
        shorts = {leg.option_type: leg.strike for leg in request.basket.legs if leg.side == "SELL"}
        if len(request.basket.legs) == 4:
            low, high = shorts.get("PE"), shorts.get("CE")
            # Spot lies between the short strikes of a condor, so the percentage-of-spot
            # minimum must sit between the same percentage of those strikes.
            if low is None or high is None or not low * rate <= minimum <= high * rate:
                raise LiveDomainError("Scaled minimum credit differs from its percent-of-spot rule")
        elif model == OptionModel.MODEL6 and minimum <= 0:
            raise LiveDomainError("Scaled Model 6 needs a positive minimum credit")
        # The partner gave the margin skip to Model 2 only; Model 4 keeps the loss flag alone.
        expected_flag = (
            SCALED_MAX_LOSS_FLAG if model in {OptionModel.MODEL2, OptionModel.MODEL4} else None
        )
        expected_margin = (
            (SCALED_MARGIN_MULTIPLE, SCALED_MARGIN_CAP)
            if model == OptionModel.MODEL2
            else (None, None)
        )
        if (
            limits.flag_maximum_loss_above_inr != expected_flag
            or (limits.margin_multiple, limits.maximum_margin_inr) != expected_margin
        ):
            raise LiveDomainError("Scaled acceptance flags or margin differ from partner decisions")

    def reconcile(self) -> None:
        """A resume must reconcile saved account, current position and ledger cash."""
        account = self.state.account
        expected = (
            self.settings.capital
            + sum((trade.net_pnl for trade in account.trades), Decimal(0))
            + sum((trade.result.net_pnl for trade in account.settlements), Decimal(0))
            + (account.entry.cash_flow if account.entry else Decimal(0))
        )
        cash = self.session.execute(
            text("SELECT cash FROM paper_accounts WHERE session_id=:sid FOR UPDATE"),
            {"sid": self.trial.id},
        ).scalar_one_or_none()
        ledger = self.session.execute(
            text("SELECT coalesce(sum(amount),0) FROM paper_ledger_entries WHERE session_id=:sid"),
            {"sid": self.trial.id},
        ).scalar_one()
        if cash is None:
            if account.entry or account.trades or account.settlements or self.request:
                raise LiveDomainError("Saved execution account is missing its ledger")
        elif cash != expected or cash - self.settings.capital != ledger:
            raise LiveDomainError("Saved cash and append-only ledger do not reconcile")
        rows = (
            self.session.execute(
                text("SELECT id,status,realized_net FROM paper_positions WHERE session_id=:sid"),
                {"sid": self.trial.id},
            )
            .mappings()
            .all()
        )
        expected_positions: dict[UUID, Decimal | None] = {
            trade.entry.request.position_id: trade.net_pnl for trade in account.trades
        }
        expected_positions.update(
            {trade.result.position_id: trade.result.net_pnl for trade in account.settlements}
        )
        if account.entry:
            expected_positions[account.entry.request.position_id] = None
        if {row["id"] for row in rows} != set(expected_positions) or any(
            row["realized_net"] != expected_positions[row["id"]]
            or (row["status"] == "CLOSED") != (expected_positions[row["id"]] is not None)
            for row in rows
        ):
            raise LiveDomainError("Saved positions do not reconcile")

    def flatten(
        self,
        command: FlattenCommand,
        command_id: UUID,
        source: InputEnvelope,
        *,
        requested_at: datetime,
        position_status: PositionStatus | None,
    ) -> None:
        if self.state.operator_flatten is not None:
            self.notices.append("OPERATOR_FLATTEN_ALREADY_RECORDED")
            return
        action, request = plan_paper_flatten(
            self.state.account,
            self.request,
            command=command,
            command_id=command_id,
            requested_at=requested_at,
            at=source.available_at,
            position_status=position_status,
        )
        self.state = replace(self.state, operator_flatten=action)
        self.notices.append("OPERATOR_PAPER_FLATTEN")
        if action.status == "NO_POSITION":
            self.session.execute(
                text("""UPDATE paper_intents SET state='CANCELLED',reason='OPERATOR_PAPER_FLATTEN'
                WHERE session_id=:sid AND state IN ('ACTIVE','PENDING_ACTIVATION')"""),
                {"sid": self.trial.id},
            )
            self.state = replace(
                self.state,
                pending=None,
                attempt=None,
                retry=None,
                signal_complete=True,
                outcome="OPERATOR_NO_POSITION",
            )
        elif request is not None:
            self.stage(request, source)

    def rebase(self, cut: InputEnvelope) -> None:
        """Keep fills and original triggers; discard interrupted book qualification."""
        request = self.request
        state = self.state
        if request is not None:
            sequence = self.session.execute(
                text("""SELECT d.source_sequence FROM paper_intents i
                JOIN live_decisions d ON (i.session_id,i.decision_id)=(d.session_id,d.id)
                WHERE i.session_id=:sid AND i.id=:id AND i.state IN ('ACTIVE','PENDING_ACTIVATION')"""),
                {"sid": self.trial.id, "id": request.id},
            ).scalar_one()
            source = self.observation(sequence)
            scheduled = (
                state.attempt.scheduled_at
                if state.attempt
                else state.pending.scheduled_at
                if state.pending
                else source.available_at
            )
            self.session.execute(
                text(
                    "UPDATE paper_intents SET state='PENDING_ACTIVATION',activation_sequence=NULL,stream_id=:stream WHERE session_id=:sid AND id=:id"
                ),
                {"sid": self.trial.id, "id": request.id, "stream": cut.stream_id},
            )
            state = replace(
                state, attempt=None, pending=PendingOptionRequest(request, source, scheduled)
            )
        self.state = replace(
            state,
            recovery=state.recovery.interrupt(cut, "EXPLICIT_RESUME_RECONCILIATION"),
            activation_generation=state.activation_generation + 1,
        )

    def persist(self, decision: LiveDecision | None) -> None:
        if self.settlement is not None:
            publication_id, result, cut = self.settlement
            persist_settlement(self.session, self.trial.id, publication_id, result, cut)
        if self.fill is not None:
            self._persist_fill(self.fill)
        if self.staged is None:
            return
        if decision is None or decision.id is None:
            raise LiveDomainError("Expanded request requires its committed decision")
        pending, settings = self.staged, self.settings
        request = pending.request
        self.session.execute(
            text("""
            INSERT INTO paper_accounts(session_id,starting_capital,cash)
            VALUES (:sid,:capital,:capital) ON CONFLICT(session_id) DO NOTHING
        """),
            {"sid": self.trial.id, "capital": settings.capital},
        )
        legs = _legs(request)
        self.session.execute(
            text("""
            INSERT INTO paper_intents(session_id,id,decision_id,policy_id,position_id,action,
                state,stream_id,expires_at,legs,legs_hash)
            VALUES (:sid,:id,:decision,:policy,:position,:action,'PENDING_ACTIVATION',:stream,
                :expires,CAST(:legs AS jsonb),:hash)
        """),
            {
                "sid": self.trial.id,
                "id": request.id,
                "decision": decision.id,
                "policy": settings.policy_id,
                "position": request.position_id,
                "action": request.action.value,
                "stream": pending.source.stream_id,
                "expires": pending.scheduled_at + timedelta(seconds=60)
                if request.action == IntentAction.ENTRY
                else datetime.max.replace(tzinfo=UTC),
                "legs": canonical_json(legs).decode(),
                "hash": canonical_hash(legs),
            },
        )

    def _persist_fill(self, fill: OptionFill) -> None:
        request, cut = fill.request, fill.final.cut
        row = (
            self.session.execute(
                text("""
            SELECT i.*,d.source_sequence FROM paper_intents i JOIN live_decisions d
              ON (i.session_id,i.decision_id)=(d.session_id,d.id)
            WHERE i.session_id=:sid AND i.id=:id AND i.state='ACTIVE'
        """),
                {"sid": self.trial.id, "id": request.id},
            )
            .mappings()
            .one_or_none()
        )
        if (
            row is None
            or row["position_id"] != request.position_id
            or row["policy_id"] != self.settings.policy_id
            or row["stream_id"] != cut.stream_id
            or row["action"] != request.action.value
            or row["legs"] != _legs(request)
            or row["legs_hash"] != canonical_hash(_legs(request))
            or (request.action == IntentAction.ENTRY and cut.available_at >= row["expires_at"])
        ):
            raise LiveDomainError("Expanded fill does not match its active ledger intent")
        fills = []
        for leg, before, after, price in zip(
            request.basket.legs,
            fill.initial.readings,
            fill.final.readings,
            fill.prices,
            strict=True,
        ):
            buying = (leg.side == "BUY") == (request.action == IntentAction.ENTRY)
            field = "ask_price" if buying else "bid_price"
            for reading, check in ((before, fill.initial), (after, fill.final)):
                observed = self.observation(reading.input_sequence)
                try:
                    observed_price = Decimal(str(observed.payload.get("fields", {}).get(field)))
                except DecimalException as exc:
                    raise LiveDomainError("Expanded fill book price is unavailable") from exc
                if (
                    observed.stream_id != cut.stream_id
                    or observed.runtime_epoch != cut.runtime_epoch
                    or observed.connection_generation != cut.connection_generation
                    or observed.kind != InputKind.QUOTE_PATCH
                    or observed.origin != InputOrigin.WS_UPDATE
                    or observed.instrument_key != leg.key
                    or observed.available_at > check.cut.available_at
                    or observed.received_at != reading.received_at
                    or observed_price != reading.price
                ):
                    raise LiveDomainError("Expanded fill book does not match its journal evidence")
            source = (
                before
                if (before.price >= after.price if buying else before.price <= after.price)
                else after
            )
            fills.append(
                Fill(
                    Leg(leg.key, Side.BUY if buying else Side.SELL, leg.lot_size),
                    price,
                    source.input_sequence,
                    source.received_at,
                )
            )
        trade = self.state.account.trades[-1] if request.action == IntentAction.EXIT else None
        intent = Intent(
            request.id,
            request.position_id,
            request.action,
            tuple(f.leg for f in fills),
            row["source_sequence"],
            row["expires_at"],
        )
        persist_paper_fill(
            self.session,
            self.trial.id,
            cut.stream_id,
            intent,
            tuple(fills),
            fee=trade.fees if trade else Decimal(0),
            realized_gross=trade.net_pnl + trade.fees if trade else None,
            realized_net=trade.net_pnl if trade else None,
            filled_at=fill.at,
            simulator_version=SIMULATOR,
        )

    def fill_outputs(self) -> dict[str, object]:
        if self.settlement is not None:
            publication, result, _ = self.settlement
            return {
                "operator_flatten": self.state.operator_flatten.model_dump(mode="json")
                if self.state.operator_flatten
                else None,
                "settlement": result.model_dump(mode="json"),
                "publication_id": str(publication),
                "simulated": True,
                "filled": False,
            }
        if self.fill is None:
            assessment = self.state.entry_assessment
            if (
                assessment is None
                or assessment.rejection is None
                or self.state.outcome != assessment.rejection
            ):
                return {}
            return {
                "filled": False,
                "intent_id": str(assessment.request_id),
                "position_id": str(assessment.position_id),
                "entry_rejection": assessment.rejection,
                "cash_flow": str(assessment.cash_flow),
                "cash_points": str(assessment.cash_points),
                "maximum_loss": str(assessment.maximum_loss_inr),
                **_margin_fields(assessment),
                "flags": list(assessment.flags),
                "initial_cut": assessment.initial_sequence,
                "recheck_cut": assessment.final_sequence,
                "prices": [str(price) for price in assessment.prices],
                "initial_midpoints": [str(value) for value in assessment.initial_midpoints],
                "recheck_midpoints": [str(value) for value in assessment.final_midpoints],
                "initial_spreads": [str(value) for value in assessment.initial_spreads],
                "recheck_spreads": [str(value) for value in assessment.final_spreads],
            }
        fill = self.fill
        return {
            "operator_flatten": self.state.operator_flatten.model_dump(mode="json")
            if self.state.operator_flatten
            else None,
            "intent_id": str(fill.request.id),
            "position_id": str(fill.request.position_id),
            "prices": [str(p) for p in fill.prices],
            "initial_midpoints": [str(value) for value in fill.initial.midpoints],
            "recheck_midpoints": [str(value) for value in fill.final.midpoints],
            "initial_spreads": [str(value) for value in fill.initial.spreads],
            "recheck_spreads": [str(value) for value in fill.final.spreads],
            "cash_flow": str(fill.cash_flow),
            "trigger_at": fill.trigger_at.isoformat(),
            "filled_at": fill.at.isoformat(),
            "maximum_loss": str(maximum_loss(fill))
            if fill.request.action == IntentAction.ENTRY
            else None,
            "realized_net": str(self.state.account.trades[-1].net_pnl)
            if fill.request.action == IntentAction.EXIT
            else None,
            "simulator_version": SIMULATOR,
            "simulated": True,
            "filled": True,
            "flags": list(self.state.entry_assessment.flags) if self.state.entry_assessment else [],
            **(
                _margin_fields(self.state.entry_assessment)
                if self.state.entry_assessment and request_is_entry(fill)
                else {}
            ),
        }


def request_is_entry(fill: OptionFill) -> bool:
    return fill.request.action == IntentAction.ENTRY


def _margin_fields(assessment: EntryAssessment) -> dict[str, object]:
    """D06 margin evidence; present only when the entry carried a margin check."""
    if assessment.margin_inr is None:
        return {}
    return {"margin": str(assessment.margin_inr), "margin_basis": assessment.margin_basis}


def _legs(request: BasketRequest) -> list[dict[str, object]]:
    closing = request.action == IntentAction.EXIT
    return [
        {
            "key": leg.key,
            "side": ("SELL" if leg.side == "BUY" else "BUY") if closing else leg.side,
            "units": leg.lot_size,
        }
        for leg in request.basket.legs
    ]
