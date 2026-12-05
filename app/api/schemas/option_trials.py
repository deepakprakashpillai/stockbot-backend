"""Versioned inspection and queued paper controls for saved expanded sessions."""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.application.live.option_assessment import HistoricalBaseline
from app.domain.live.option_parameters import ExpandedParameters
from app.domain.live.option_strategy import (
    BasketRequest,
    OptionIndex,
    OptionModel,
    OptionPosition,
    StrategyBinding,
    StrategyScope,
)

VERSION: Final = "stockbot.expanded-paper-api.v1"


class OptionCommandBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["START", "FLATTEN", "PAUSE", "RESUME", "STOP"]
    expected_revision: int = Field(ge=0, strict=True)
    reason: Annotated[str, Field(min_length=1, max_length=500, pattern=r"^\S(?:.*\S)?$")]


class OptionTrialSummary(BaseModel):
    trial_id: UUID
    scope: StrategyScope
    fixture_only: bool
    counted_trial: Literal[False] = False
    state: str
    reason: str | None
    revision: int
    sequence: int
    definition_hash: str


class OptionTrialPage(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    items: list[OptionTrialSummary]
    next_after_id: UUID | None


class OptionTrialDetail(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    trial: OptionTrialSummary
    binding: StrategyBinding
    checkpoint_at: datetime | None
    position: OptionPosition | None
    execution_status: Literal[
        "WAITING",
        "ENTRY_PENDING",
        "OPEN",
        "EXIT_PENDING",
        "AWAITING_SETTLEMENT",
        "UNRESOLVED",
        "SKIPPED",
        "CLOSED",
    ]
    outcome: str | None
    recovery_blocked: bool
    outstanding_request: BasketRequest | None
    pending_activation_or_retry_at: datetime | None
    entry_deadline_at: datetime | None
    pending_flatten_command_id: UUID | None
    latest_flatten_result: dict[str, Any] | None
    operator_flatten: dict[str, Any] | None


class OptionCommandReceipt(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    trial_id: UUID
    command_id: UUID
    action: str
    status: str
    filled: Literal[False] = False
    result: dict[str, Any] | None = None


class OptionAuditPage(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    items: list[dict[str, Any]]
    next_after_sequence: int | None


class OptionDecisionPage(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    items: list[dict[str, Any]]
    next_cursor: dict[str, int] | None


class OptionLatestDecision(BaseModel):
    id: UUID
    source_sequence: int
    ordinal: int
    available_at: datetime
    type: str
    reasons: list[str]
    outputs: dict[str, Any]
    input_references: dict[str, Any]
    feature_references: dict[str, Any]
    code_digest: str
    policy_digest: str | None


class OptionStatusTimer(BaseModel):
    kind: str
    at: datetime
    overdue: bool
    lifecycle_enabled: bool


class OptionCycleAction(BaseModel):
    kind: str
    at: datetime
    attempt: int
    skip_reason: str | None


class OptionScheduleStatus(BaseModel):
    basis: Literal["PINNED_CALENDAR"] = "PINNED_CALENDAR"
    calendar_hash: str | None
    availability: Literal["AVAILABLE", "UNAVAILABLE"]
    reason: str | None
    actions: list[OptionCycleAction]
    next_calendar_action_at: datetime | None
    timers: list[OptionStatusTimer]
    execution_qualification_evaluated: Literal[False] = False


class OptionFinancialReport(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    trial: OptionTrialSummary
    checkpoint_at: datetime | None
    currency: Literal["INR"] = "INR"
    account_initialized: bool
    reconciliation: Literal["MATCHED", "NOT_STARTED"]
    starting_capital: Decimal
    cash: Decimal | None
    realized_gross: Decimal
    realized_fees: Decimal
    realized_net: Decimal
    held_entry_cash: Decimal
    unrealized_net: None = None
    equity: None = None
    quote_closed_count: int
    official_settlement_count: int
    fills: list[dict[str, Any]]
    positions: list[dict[str, Any]]
    settlements: list[dict[str, Any]]
    ledger: list[dict[str, Any]]


class OptionPeriodAmounts(BaseModel):
    cash_flow: Decimal
    entry_cash_flow: Decimal
    realized_gross: Decimal
    realized_fees: Decimal
    realized_net: Decimal
    quote_closed_count: int
    official_settlement_count: int


class OptionPeriodBucket(OptionPeriodAmounts):
    bucket_start: date
    included_from_day: date
    included_to_day: date


class OptionClosedResult(BaseModel):
    position_id: UUID
    method: Literal["QUOTE_EXIT", "OFFICIAL_SETTLEMENT"]
    entry_at: datetime
    realized_at: datetime
    entry_cash: Decimal
    closing_cash: Decimal
    fees: Decimal
    gross: Decimal
    net: Decimal
    entry_source_sequence: int
    exit_source_sequence: int | None
    official_evidence: dict[str, Any] | None


class OptionPeriodReport(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    trial: OptionTrialSummary
    checkpoint_at: datetime | None
    report_kind: Literal["DATE_RANGE", "EXPIRY_CYCLE"]
    from_day: date
    to_day: date
    group_by: Literal["DAY", "ISO_WEEK"]
    currency: Literal["INR"] = "INR"
    account_initialized: bool
    reconciliation: Literal["MATCHED", "NOT_STARTED"]
    current_position_status: str | None
    realization_basis: Literal["QUOTE_EXIT_OR_OFFICIAL_APPLICATION"] = (
        "QUOTE_EXIT_OR_OFFICIAL_APPLICATION"
    )
    totals: OptionPeriodAmounts
    buckets: list[OptionPeriodBucket]
    closed_trades: list[OptionClosedResult]


class OptionComparisonBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trial_ids: list[UUID] = Field(min_length=2, max_length=8)
    from_day: date
    to_day: date
    group_by: Literal["DAY", "ISO_WEEK"] = "DAY"

    @model_validator(mode="after")
    def unique_trials(self) -> "OptionComparisonBody":
        if len(set(self.trial_ids)) != len(self.trial_ids):
            raise ValueError("Select each trial once")
        return self


class OptionAssessmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trial_ids: list[UUID] = Field(min_length=1, max_length=100)
    baselines: list[HistoricalBaseline] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def unique_identities(self) -> "OptionAssessmentBody":
        if len(set(self.trial_ids)) != len(self.trial_ids):
            raise ValueError("Select each session once")
        if len({row.position_id for row in self.baselines}) != len(self.baselines):
            raise ValueError("Select each baseline position once")
        return self


class OptionAssessmentReport(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    trials: list[OptionTrialSummary]
    assessment: dict[str, Any]


class OptionMeasurementReport(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    trial: OptionTrialSummary
    checkpoint_at: datetime | None
    from_day: date
    to_day: date
    measurement: dict[str, Any]


class OptionComparisonItem(BaseModel):
    trial: OptionTrialSummary
    checkpoint_at: datetime | None
    current_position_status: str | None
    account_initialized: bool
    totals: OptionPeriodAmounts
    buckets: list[OptionPeriodBucket]


class OptionOpenExposure(BaseModel):
    index: OptionIndex
    key: str
    expiry: date
    option_type: str
    strike: Decimal
    buy_units: int
    sell_units: int
    net_units: int
    trial_ids: list[UUID]


class OptionComparisonReport(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    as_of: datetime
    from_day: date
    to_day: date
    group_by: Literal["DAY", "ISO_WEEK"]
    currency: Literal["INR"] = "INR"
    fixture_only: bool
    counted_trial: Literal[False] = False
    items: list[OptionComparisonItem]
    primary_totals: OptionPeriodAmounts
    model6_without_hedge: OptionPeriodAmounts | None
    model6_with_hedge: OptionPeriodAmounts | None
    selected_primary_hedge_count: int
    primary_open_exposure: list[OptionOpenExposure]
    exposure_basis: Literal["CURRENT_CHECKPOINT_CONTRACT_UNITS"] = (
        "CURRENT_CHECKPOINT_CONTRACT_UNITS"
    )
    aggregation_basis: Literal["SELECTED_UNIQUE_PRIMARY_TRIALS_ONLY"] = (
        "SELECTED_UNIQUE_PRIMARY_TRIALS_ONLY"
    )
    historical_comparison_status: Literal["NOT_EVALUATED_NO_MATCHED_BASELINE"] = (
        "NOT_EVALUATED_NO_MATCHED_BASELINE"
    )
    equity: None = None
    unrealized_net: None = None


class OptionFeedStatus(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    trial: OptionTrialSummary
    as_of: datetime
    stream_id: UUID | None
    status: Literal[
        "WAITING",
        "UNKNOWN_SCOPE",
        "RECEIVING",
        "STALE",
        "INTERRUPTED",
        "RECOVERING",
        "ENDED",
        "CLOCK_INVALID",
    ]
    runtime_lease_valid: bool
    checkpoint_at: datetime | None
    last_scoped_update_at: datetime | None
    last_scoped_update_sequence: int | None
    connection_generation: int | None
    recovery_blocked: bool
    scoped_keys: list[str]
    freshness_window_ms: Literal[2000] = 2000
    execution_qualification_evaluated: Literal[False] = False


class OptionStatusPanel(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    as_of: datetime
    detail: OptionTrialDetail
    feed: OptionFeedStatus
    latest_decision: OptionLatestDecision | None
    schedule: OptionScheduleStatus


class OptionSetupConfiguration(BaseModel):
    configuration: str
    shadow_required: bool


class OptionSetup(BaseModel):
    model: OptionModel
    index: OptionIndex
    adapter_registered: bool
    code_version: str | None
    adapter_version: str | None
    policy_version: str | None
    policy_hash: str | None
    artifact_hash: str | None
    configurations: list[OptionSetupConfiguration]
    pending_decisions: list[str]
    public_start_supported: bool = False


class OptionSetupPage(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    items: list[OptionSetup]


class OptionPreparationPage(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    as_of: datetime
    day: date
    items: list[dict[str, Any]]


class OptionPreflightBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preparation_id: UUID
    model: OptionModel
    configuration: Annotated[str, Field(min_length=1, max_length=100, pattern=r"^\S(?:.*\S)?$")]
    expiry: date
    shadow: bool = Field(default=False, strict=True)


class OptionScheduledAction(BaseModel):
    kind: str
    at: datetime
    attempt: int
    skip_reason: str | None


class OptionPreflightResult(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    as_of: datetime
    scope: StrategyScope
    setup: OptionSetup
    preparation_id: UUID
    preparation_hash: str
    preparation_day: date
    preparation_current: bool
    scheduled_actions: list[OptionScheduledAction]
    next_entry_at: datetime | None
    existing_cycle_trial_id: UUID | None
    unresolved_trial_id: UUID | None
    blockers: list[str]
    can_create: Literal[False] = False
    can_start: Literal[False] = False
    execution_qualification_evaluated: Literal[False] = False


class OptionVersionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(min_length=1, max_length=200, pattern=r"^\S(?:.*\S)?$")]
    parameters: ExpandedParameters


class OptionVersionView(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    id: UUID
    version_number: int
    name: str
    parameters: ExpandedParameters
    code_version: str
    identity: dict[str, str]
    fixture_only: Literal[False] = False


class OptionDraftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    algorithm_version_id: UUID
    preparation_id: UUID
    expiry: date
    feature_policy_id: UUID
    calendar_policy_id: UUID
    instrument_manifest_id: UUID
    paper_policy_id: UUID
    starting_capital: Decimal = Field(gt=0, allow_inf_nan=False, max_digits=28, decimal_places=10)


class OptionDraftReceipt(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    trial_id: UUID
    state: Literal["CREATED"]
    revision: int
    definition_hash: str
    identity_hash: str
    fixture_only: Literal[False] = False
    shadow: bool
    started: Literal[False] = False
