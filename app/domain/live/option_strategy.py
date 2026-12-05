"""Versioned, transport-independent state for expanded option paper strategies."""

import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol, Self, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from app.domain.live.algorithm import IntentAction, State
from app.domain.live.errors import LiveDomainError
from app.domain.live.events import InputEnvelope
from app.domain.live.values import canonical_hash, canonical_json

if TYPE_CHECKING:
    from app.domain.live.option_calendar import OptionCalendar
    from app.domain.live.option_contracts import DailyOptionMaster

CHECKPOINT_VERSION = "stockbot.option-strategy-checkpoint.v1"
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Label = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^\S(?:.*\S)?$")]


class OptionModel(StrEnum):
    MODEL2 = "MODEL2"
    MODEL4 = "MODEL4"
    MODEL5 = "MODEL5"
    MODEL6 = "MODEL6"
    MONTHLY_HEDGE = "MONTHLY_HEDGE"


class OptionIndex(StrEnum):
    NIFTY = "NIFTY"
    SENSEX = "SENSEX"
    BANKNIFTY = "BANKNIFTY"


class FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class StrategyScope(FrozenModel):
    owner: Annotated[str, Field(min_length=1, max_length=250, pattern=r"^\S(?:.*\S)?$")]
    model: OptionModel
    index: OptionIndex
    configuration: Label
    expiry: date
    shadow: bool = Field(strict=True)


class StrategyBinding(FrozenModel):
    scope: StrategyScope
    parameter_version_id: UUID
    code_version: Label
    adapter_version: Label
    state_schema: Label
    policy_version: Label
    policy_hash: Digest
    artifact_hash: Digest
    fixture_only: bool = Field(strict=True)

    @property
    def adapter_identity(self) -> tuple[OptionModel, str, str]:
        return self.scope.model, self.code_version, self.adapter_version

    @property
    def digest(self) -> str:
        return canonical_hash(self.model_dump(mode="json"))


class OptionLeg(FrozenModel):
    """An entry-side leg pinned to one immutable contract-master observation."""

    snapshot_id: UUID
    key: Annotated[str, Field(min_length=3, max_length=250)]
    expiry: date
    strike: Decimal = Field(gt=0, allow_inf_nan=False)
    option_type: Annotated[str, Field(pattern=r"^(CE|PE)$")]
    side: Annotated[str, Field(pattern=r"^(BUY|SELL)$")]
    lot_size: int = Field(gt=0, strict=True)
    tick_size: Decimal = Field(gt=0, allow_inf_nan=False)


class OptionBasket(FrozenModel):
    legs: tuple[OptionLeg, ...]

    @model_validator(mode="after")
    def protected_structure(self) -> Self:
        if (
            len(self.legs) not in {2, 4}
            or len({leg.key for leg in self.legs}) != len(self.legs)
            or len({leg.snapshot_id for leg in self.legs}) != len(self.legs)
            or len({leg.expiry for leg in self.legs}) != 1
            or len({leg.lot_size for leg in self.legs}) != 1
        ):
            raise ValueError(
                "Basket requires two or four distinct, same-expiry, same-lot contracts"
            )
        if len(self.legs) == 2:
            if (
                {leg.option_type for leg in self.legs} != {"PE"}
                or {leg.side for leg in self.legs} != {"BUY", "SELL"}
                or len({leg.strike for leg in self.legs}) != 2
            ):
                raise ValueError("Two-leg strategies require a protected put spread")
        else:
            by_role = {(leg.option_type, leg.side): leg for leg in self.legs}
            if len(by_role) != 4 or not (
                by_role[("PE", "BUY")].strike
                < by_role[("PE", "SELL")].strike
                <= by_role[("CE", "SELL")].strike
                < by_role[("CE", "BUY")].strike
            ):
                raise ValueError("Four-leg strategies require both outside protective wings")
        return self


class PositionStatus(StrEnum):
    OPEN = "OPEN"
    AWAITING_SETTLEMENT = "AWAITING_SETTLEMENT"
    UNRESOLVED = "UNRESOLVED"


class OptionPosition(FrozenModel):
    """Current position projection; fills/accounting remain the executor's responsibility."""

    id: UUID
    basket: OptionBasket
    status: PositionStatus


class EntryAcceptance(FrozenModel):
    """Explicit final-price limits pinned by the strategy's executable policy."""

    kind: Literal["CREDIT", "DEBIT"]
    minimum_credit_points: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    maximum_debit_points: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    maximum_loss_inr: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    flag_maximum_loss_above_inr: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    # Partner D06 margin check (optional; omitted from the serialized form when unused so
    # earlier requests keep their exact serialization): margin = maximum loss x multiple,
    # labelled ASSUMED, and the entry is skipped when it exceeds ``maximum_margin_inr``.
    margin_multiple: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    maximum_margin_inr: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> Any:
        data = handler(self)
        if isinstance(data, dict):
            for name in ("margin_multiple", "maximum_margin_inr"):
                if data.get(name) is None:
                    data.pop(name, None)
        return data

    @model_validator(mode="after")
    def matching_limits(self) -> Self:
        if (
            self.kind == "CREDIT"
            and (self.minimum_credit_points is None or self.maximum_debit_points is not None)
        ) or (self.kind == "DEBIT" and self.minimum_credit_points is not None):
            raise ValueError("Entry limits must match the credit/debit structure")
        if (self.margin_multiple is None) != (self.maximum_margin_inr is None):
            raise ValueError("Margin multiple and margin cap are set together")
        return self


class BasketRequest(FrozenModel):
    id: UUID
    position_id: UUID
    action: IntentAction
    basket: OptionBasket
    scheduled_at: datetime | None = None
    attempt_number: int = Field(default=1, ge=1, le=2, strict=True)
    entry_acceptance: EntryAcceptance | None = None

    @model_validator(mode="after")
    def aware_schedule(self) -> Self:
        if self.scheduled_at is not None and self.scheduled_at.utcoffset() is None:
            raise ValueError("Basket schedule must be timezone-aware")
        if self.action == IntentAction.EXIT and self.entry_acceptance is not None:
            raise ValueError("Entry acceptance limits cannot restrict an exit")
        return self


class OptionCheckpoint(FrozenModel):
    identity_hash: Digest
    state_schema: Label
    state_json: bytes = Field(max_length=1024 * 1024)
    sequence: int = Field(default=0, ge=0, strict=True)
    stream_id: UUID | None = None
    runtime_epoch: UUID | None = None
    available_at: datetime | None = None
    position: OptionPosition | None = None
    pending_request: BasketRequest | None = None
    execution: dict[str, Any] | None = None

    @model_validator(mode="after")
    def canonical_state(self) -> Self:
        State(self.state_schema, self.state_json)
        if self.available_at is not None and self.available_at.utcoffset() is None:
            raise ValueError("Checkpoint timestamp must be timezone-aware")
        if (self.stream_id is None) != (self.runtime_epoch is None):
            raise ValueError("Checkpoint stream and epoch must be bound together")
        if self.sequence > 0 and (self.stream_id is None or self.available_at is None):
            raise ValueError("An advanced checkpoint requires its journal identity and time")
        return self

    def body(self) -> dict[str, object]:
        return cast(dict[str, object], json.loads(canonical_json(self.model_dump(mode="json"))))


class OptionTransition(FrozenModel):
    state_json: bytes = Field(max_length=1024 * 1024)
    reasons: tuple[Label, ...] = Field(default=(), max_length=16)
    request: BasketRequest | None = None


@dataclass(frozen=True, slots=True)
class OptionFrame:
    event: InputEnvelope
    observations: tuple[InputEnvelope, ...] = ()
    market: State | None = None
    execution: State | None = None
    contracts: "DailyOptionMaster | None" = None
    calendar: "OptionCalendar | None" = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "observations", tuple(self.observations))
        if len(self.observations) > 128 or any(
            row.stream_id != self.event.stream_id
            or row.runtime_epoch != self.event.runtime_epoch
            or row.sequence > self.event.sequence
            or row.available_at > self.event.available_at
            for row in self.observations
        ):
            raise LiveDomainError("Option frame contains future or unrelated market evidence")


class OptionStrategy(Protocol):
    adapter_identity: tuple[OptionModel, str, str]
    state_schema: str

    def initialize(self, binding: StrategyBinding) -> State: ...

    def reduce(
        self, state: State, frame: OptionFrame, position: OptionPosition | None
    ) -> OptionTransition: ...


def initial_checkpoint(binding: StrategyBinding, adapter: OptionStrategy) -> OptionCheckpoint:
    if (
        adapter.adapter_identity != binding.adapter_identity
        or adapter.state_schema != binding.state_schema
    ):
        raise LiveDomainError("Expanded adapter identity does not match its binding")
    state = adapter.initialize(binding)
    if state.schema != binding.state_schema:
        raise LiveDomainError("Expanded initial state schema does not match its binding")
    return OptionCheckpoint(
        identity_hash=binding.digest, state_schema=state.schema, state_json=state.body
    )


def advance_checkpoint(
    binding: StrategyBinding,
    adapter: OptionStrategy,
    prior: OptionCheckpoint,
    event: InputEnvelope,
    *,
    observations: tuple[InputEnvelope, ...] = (),
    market: State | None = None,
    execution: State | None = None,
    contracts: "DailyOptionMaster | None" = None,
    calendar: "OptionCalendar | None" = None,
) -> tuple[OptionCheckpoint, OptionTransition]:
    if (
        adapter.adapter_identity != binding.adapter_identity
        or adapter.state_schema != binding.state_schema
        or prior.identity_hash != binding.digest
        or prior.state_schema != binding.state_schema
        or event.sequence <= prior.sequence
        or (prior.stream_id is not None and prior.stream_id != event.stream_id)
        or (prior.runtime_epoch is not None and prior.runtime_epoch != event.runtime_epoch)
        or (prior.available_at is not None and event.available_at < prior.available_at)
        or (binding.fixture_only != ("FIXTURE_ONLY" in event.quality))
    ):
        raise LiveDomainError("Expanded evaluation identity or journal continuity mismatch")
    try:
        frame = OptionFrame(event, observations, market, execution, contracts, calendar)
        output = adapter.reduce(State(prior.state_schema, prior.state_json), frame, prior.position)
        if not isinstance(output, OptionTransition):
            raise ValueError("Adapter did not return an option transition")
        State(binding.state_schema, output.state_json)
        if request := output.request:
            if request.action == IntentAction.ENTRY and not binding.fixture_only:
                if market is None or market.schema != "stockbot.option-market-context.v1":
                    raise ValueError("A real-feed paper entry requires qualified market context")
                context = market.read()
                if context.get("current") is not True or context.get("blockers"):
                    raise ValueError("Market preparation is stale or blocked")
            if prior.pending_request is not None:
                raise ValueError("An outstanding basket request must finish before another")
            if any(leg.expiry != binding.scope.expiry for leg in request.basket.legs):
                raise ValueError("Basket request belongs to another expiry")
            expected = (
                2 if binding.scope.model in {OptionModel.MODEL6, OptionModel.MONTHLY_HEDGE} else 4
            )
            if len(request.basket.legs) != expected:
                raise ValueError("Basket leg count does not match this model")
            if request.action == IntentAction.ENTRY and prior.position is not None:
                raise ValueError("An existing or unresolved position blocks another entry")
            if request.action == IntentAction.EXIT and (
                prior.position is None
                or request.position_id != prior.position.id
                or request.basket != prior.position.basket
            ):
                raise ValueError("Exit must reference the exact held basket")
    except Exception as exc:
        raise LiveDomainError("EXPANDED_ALGORITHM_CONTRACT_ERROR") from exc
    return OptionCheckpoint(
        identity_hash=binding.digest,
        state_schema=binding.state_schema,
        state_json=output.state_json,
        sequence=event.sequence,
        stream_id=event.stream_id,
        runtime_epoch=event.runtime_epoch,
        available_at=event.available_at,
        position=prior.position,
        pending_request=output.request or prior.pending_request,
        execution=prior.execution,
    ), output
