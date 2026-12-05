"""Bounded live-trial control inputs."""

from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.live.trial import TrialMode


class LiveTrialCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    mode: TrialMode
    algorithm_version_id: UUID
    live_adapter_version: str = Field(min_length=1, max_length=30)
    instrument_manifest_id: UUID
    feature_policy_id: UUID
    paper_policy_id: UUID | None = None
    starting_capital: Decimal | None = Field(default=None, gt=0, max_digits=24, decimal_places=6)
    calendar_snapshot_id: UUID
    approval_references: list[str] = Field(default_factory=list, max_length=16)
    notes: str | None = Field(default=None, max_length=2000)


class LiveCommandBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: Literal["START", "PAUSE", "RESUME", "STOP"]
    expected_revision: int = Field(ge=0, strict=True)
    acknowledged_gap_ids: list[UUID] = Field(default_factory=list, max_length=32)


class LiveVersionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    notes: str | None = Field(default=None, max_length=2000)
    code_version: str = Field(max_length=100)
    parent_version_id: UUID | None = None
    parameters: dict[str, Any] = Field(max_length=16)
