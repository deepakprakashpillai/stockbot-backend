"""Paper-only operator intent, independent of strategy reducer availability."""

from datetime import datetime
from typing import Literal
from uuid import UUID, uuid5

from pydantic import Field

from app.domain.live.algorithm import IntentAction
from app.domain.live.option_execution import OptionAccount
from app.domain.live.option_strategy import BasketRequest, FrozenModel, PositionStatus
from app.domain.live.values import canonical_hash


class FlattenCommand(FrozenModel):
    version: Literal["stockbot.paper-flatten-command.v1"] = "stockbot.paper-flatten-command.v1"
    principal: str = Field(min_length=1, max_length=250, pattern=r"\S")
    idempotency_key: str = Field(min_length=1, max_length=200, pattern=r"\S")
    expected_revision: int = Field(ge=0, strict=True)
    reason: str = Field(min_length=1, max_length=1000, pattern=r"\S")

    @property
    def digest(self) -> str:
        return canonical_hash(self.model_dump(mode="json"))


class OperatorFlatten(FrozenModel):
    command_id: UUID
    principal: str
    reason: str
    requested_at: datetime
    applied_at: datetime
    position_id: UUID | None
    exit_request_id: UUID | None
    status: Literal["ACTIVE", "CLOSED", "NO_POSITION", "AWAITING_SETTLEMENT", "SETTLED"]
    completed_at: datetime | None = None


def plan_paper_flatten(
    account: OptionAccount,
    outstanding: BasketRequest | None,
    *,
    command: FlattenCommand,
    command_id: UUID,
    requested_at: datetime,
    at: datetime,
    position_status: PositionStatus | None,
) -> tuple[OperatorFlatten, BasketRequest | None]:
    if at.utcoffset() is None or requested_at.utcoffset() is None or at < requested_at:
        raise ValueError("Operator flatten requires causal aware timestamps")
    entry = account.entry
    if entry is None:
        if outstanding is not None and outstanding.action != IntentAction.ENTRY:
            raise ValueError("An exit cannot exist without its held position")
        return OperatorFlatten(
            command_id=command_id,
            principal=command.principal,
            reason=command.reason,
            requested_at=requested_at,
            applied_at=at,
            position_id=None,
            exit_request_id=None,
            status="NO_POSITION",
            completed_at=at,
        ), None
    if position_status in {PositionStatus.AWAITING_SETTLEMENT, PositionStatus.UNRESOLVED}:
        return OperatorFlatten(
            command_id=command_id,
            principal=command.principal,
            reason=command.reason,
            requested_at=requested_at,
            applied_at=at,
            position_id=entry.request.position_id,
            exit_request_id=None,
            status="AWAITING_SETTLEMENT",
        ), None
    if position_status != PositionStatus.OPEN:
        raise ValueError("Held paper position must have a valid projection")
    if outstanding is not None and (
        outstanding.action != IntentAction.EXIT
        or outstanding.position_id != entry.request.position_id
        or outstanding.basket != entry.request.basket
    ):
        raise ValueError("Operator flatten cannot replace an unrelated request")
    request = outstanding or BasketRequest(
        id=uuid5(entry.request.position_id, "operator-paper-flatten-v1"),
        position_id=entry.request.position_id,
        action=IntentAction.EXIT,
        basket=entry.request.basket,
        scheduled_at=at,
    )
    action = OperatorFlatten(
        command_id=command_id,
        principal=command.principal,
        reason=command.reason,
        requested_at=requested_at,
        applied_at=at,
        position_id=entry.request.position_id,
        exit_request_id=request.id,
        status="ACTIVE",
    )
    return action, request if outstanding is None else None
