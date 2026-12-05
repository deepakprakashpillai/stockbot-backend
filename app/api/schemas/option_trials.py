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


Provenance = Literal["SYNTHETIC", "REAL_FEED"]


class OptionTrialSummary(BaseModel):
    trial_id: UUID
    scope: StrategyScope
    fixture_only: bool
    provenance: Provenance = Field(
        description="SYNTHETIC for controlled fixture sessions, REAL_FEED for sessions bound to "
        "provider capture. Replays are read-only diagnostics and are never saved as sessions."
    )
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


class OptionAuditEvent(BaseModel):
    sequence: int
    type: str
    version: str
    payload: dict[str, Any] = Field(description="Event-type specific audit payload")
    created_at: datetime


class OptionAuditPage(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    items: list[OptionAuditEvent]
    next_after_sequence: int | None


class OptionDecision(BaseModel):
    id: UUID
    source_sequence: int
    ordinal: int
    available_at: datetime = Field(description="When the deciding input became available")
    type: str
    reasons: list[str] = Field(description="Reason codes; see GET /option-trials/catalogue")
    outputs: dict[str, Any]
    input_references: dict[str, Any]
    feature_references: dict[str, Any]
    code_digest: str
    policy_digest: str | None


class OptionDecisionCursor(BaseModel):
    after_sequence: int
    after_ordinal: int


class OptionDecisionPage(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    items: list[OptionDecision]
    next_cursor: OptionDecisionCursor | None


class OptionLatestDecision(OptionDecision):
    pass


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


class OptionFillRecord(BaseModel):
    model_config = ConfigDict(extra="allow")
    session_id: UUID
    intent_id: UUID
    leg_ordinal: int
    stream_id: UUID
    book_sequence: int
    instrument_key: str
    side: Literal["BUY", "SELL"]
    units: int
    price: Decimal
    observed_at: datetime
    filled_at: datetime
    recorded_at: datetime
    simulator_version: str


class OptionPositionRecord(BaseModel):
    model_config = ConfigDict(extra="allow")
    session_id: UUID
    id: UUID
    entry_intent_id: UUID
    exit_intent_id: UUID | None
    settlement_id: UUID | None = None
    status: Literal["OPEN", "CLOSED", "UNRESOLVED"]
    realized_gross: Decimal | None
    realized_net: Decimal | None


class OptionLedgerRecord(BaseModel):
    model_config = ConfigDict(extra="allow")
    session_id: UUID
    sequence: int
    intent_id: UUID | None
    settlement_id: UUID | None = None
    ordinal: int
    kind: Literal["CASH_FLOW", "FEE"]
    amount: Decimal


class OptionSettlementRecord(BaseModel):
    model_config = ConfigDict(extra="allow")
    session_id: UUID
    id: UUID
    position_id: UUID
    publication_id: UUID
    stream_id: UUID
    input_sequence: int
    applied_at: datetime
    result: dict[str, Any] = Field(description="Settlement result including official evidence")


class OptionOpenMarginPosition(BaseModel):
    trial_id: UUID
    position_id: UUID
    model: str
    index: str
    margin: Decimal | None = Field(description="Null when no margin or maximum loss was recorded")
    margin_basis: str | None = Field(description="ASSUMED (maximum loss x 1.5) or provider")
    margin_source: Literal["RECORDED", "DERIVED", "MISSING"]
    shadow: bool = False


class OptionOpenMargin(BaseModel):
    """D06: margin over every simulated position open at the end of the report day."""

    total_margin: Decimal
    currency: Literal["INR"] = "INR"
    open_position_count: int
    missing_margin_count: int
    complete: bool
    by_basis: dict[str, Decimal]
    positions: list[OptionOpenMarginPosition]
    as_of_day: date | None = None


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
    fills: list[OptionFillRecord]
    positions: list[OptionPositionRecord]
    settlements: list[OptionSettlementRecord]
    ledger: list[OptionLedgerRecord]
    open_margin: OptionOpenMargin | None = None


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


CriterionResult = Literal["PASS", "FAIL", "PENDING", "NOT_APPLICABLE"]


class OptionAssessmentCriteria(BaseModel):
    model_config = ConfigDict(extra="allow")
    minimum_completed_trades: CriterionResult
    entry_fill_rate: CriterionResult
    historical_alignment: CriterionResult
    entry_credit: CriterionResult
    exit_cost: CriterionResult
    mean_pnl_delta: CriterionResult
    exits_within_60_seconds: CriterionResult
    all_exits_within_300_seconds: CriterionResult
    official_settlement_reconciliation: CriterionResult


class OptionAssessmentPosition(BaseModel):
    model_config = ConfigDict(extra="allow")
    position_id: UUID
    entry_day: date
    expiry: date
    basket_hash: str
    policy_hash: str


class OptionAssessmentMatch(OptionAssessmentPosition):
    paper_entry_cash_points: Decimal
    paper_exit_cost_points: Decimal | None
    paper_net_pnl_inr: Decimal
    baseline: HistoricalBaseline


class OptionPreExecutionSkip(BaseModel):
    trial_id: UUID
    reason: str


class OptionEntryDelay(BaseModel):
    trigger_to_first_qualified_seconds: Decimal
    trigger_to_fill_seconds: Decimal


class OptionAssessment(BaseModel):
    model_config = ConfigDict(extra="allow")
    scope: StrategyScope
    fixture_only: bool
    counted_trial: Literal[False] = False
    criteria: OptionAssessmentCriteria
    criteria_met: bool
    live_acceptance_status: Literal[
        "CONTROLLED_ONLY", "MEASUREMENT_AND_COUNTED_POLICY_ACCEPTANCE_REQUIRED"
    ]
    baseline_provenance: str
    baseline_bundle_hash: str
    entry_signal_basis: str
    pre_execution_skips: list[OptionPreExecutionSkip]
    entry_delays: dict[str, OptionEntryDelay] = Field(description="Keyed by position id")
    entry_signals: int
    filled_entries: int
    completed_trades: int
    official_settlements: int
    quote_exit_delays: dict[str, Decimal | None] = Field(
        description="Seconds from exit trigger to fill keyed by position id; null while pending"
    )
    matched: list[OptionAssessmentMatch]
    unmatched: list[OptionAssessmentPosition]
    mismatched: list[OptionAssessmentPosition]
    unused_baseline_position_ids: list[UUID]
    mean_paper_minus_backtest_pnl_inr: Decimal | None
    mean_exit_cost_excess_points: Decimal | None
    mean_exit_cost_allowance_points: Decimal | None
    profitability_is_execution_pass_criterion: Literal[False] = False


class OptionAssessmentReport(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    trials: list[OptionTrialSummary]
    assessment: OptionAssessment


class OptionDistribution(BaseModel):
    min: Decimal
    median: Decimal
    max: Decimal


class OptionBookMeasurement(BaseModel):
    model_config = ConfigDict(extra="allow")
    updates: int
    first_at: datetime
    last_at: datetime | None
    updates_by_ist_minute: dict[str, int]
    gap_seconds: OptionDistribution | None
    spread_points: OptionDistribution | None
    bid_quantity: OptionDistribution | None
    ask_quantity: OptionDistribution | None


class OptionCaptureGap(BaseModel):
    model_config = ConfigDict(extra="allow")
    sequence: int
    at: datetime
    payload: dict[str, Any]


class OptionMeasurement(BaseModel):
    model_config = ConfigDict(extra="allow")
    coverage: Literal["OBSERVED_COMMITTED_INPUTS_ONLY"]
    execution_qualification_evaluated: Literal[False] = False
    policy_acceptance: Literal["PARTNER_REVIEW_REQUIRED"]
    quote_max_age_ms_provisional: int
    observed_ist_days: list[date]
    observed_day_count: int
    unobserved_minutes: Literal["NOT_ASSUMED_COVERED"]
    rows_examined: int
    scoped_keys: list[str]
    keys_without_book_updates: list[str]
    books: dict[str, OptionBookMeasurement] = Field(description="Keyed by instrument key")
    capture_gaps: list[OptionCaptureGap]


class OptionMeasurementReport(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    trial: OptionTrialSummary
    checkpoint_at: datetime | None
    from_day: date
    to_day: date
    measurement: OptionMeasurement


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


class OptionPreparationSummary(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: UUID
    owner: str
    index: OptionIndex
    session_date: date
    prepared_at: datetime
    data_prepared: bool
    blockers: list[str]
    required_instruments: int
    subscription_cap: int
    option_books_verified: Literal[False] = False
    strategy_activation: Literal[False] = False
    body_hash: str
    scheduled_actions: int
    official_close_history_imported: bool


class OptionPreparationPage(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    as_of: datetime
    day: date
    items: list[OptionPreparationSummary]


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


class OptionPolicyCandidate(BaseModel):
    id: UUID
    version: str
    body_hash: str
    approval_identity: str
    approval_at: datetime


class OptionPolicyCandidates(BaseModel):
    basis: Literal["APPROVED_REAL_POLICIES_PASSING_DRAFT_CHECKS"] = (
        "APPROVED_REAL_POLICIES_PASSING_DRAFT_CHECKS"
    )
    feature: list[OptionPolicyCandidate]
    calendar: list[OptionPolicyCandidate]
    instrument_manifest: list[OptionPolicyCandidate]
    paper: list[OptionPolicyCandidate]
    selection: dict[str, UUID] | None = Field(
        description="feature_policy_id, calendar_policy_id, instrument_manifest_id and "
        "paper_policy_id when exactly one candidate exists for every kind; otherwise null "
        "and the operator chooses. Draft creation revalidates the chosen identities."
    )


class OptionPreflightReadiness(BaseModel):
    eligible: bool = Field(
        description="True when no blocking check remains. START is still revalidated against "
        "the committed capture, so this is not a start authorization."
    )
    blocking: list[str]
    deferred_to_start: list[str] = Field(
        description="Checks that can only run at capture-time admission"
    )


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
    can_create: Literal[False] = Field(
        default=False, description="Deprecated; always false. Read readiness.eligible."
    )
    can_start: Literal[False] = Field(
        default=False, description="Deprecated; always false. Read readiness.eligible."
    )
    readiness: OptionPreflightReadiness
    policy_candidates: OptionPolicyCandidates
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


class OptionReasonEntry(BaseModel):
    code: str
    category: Literal[
        "ENTRY", "SKIP", "EXIT", "SETTLEMENT", "FEED", "OPERATOR", "RUNTIME", "BLOCKED", "PREFLIGHT"
    ]
    summary: str


class OptionPendingDecision(BaseModel):
    id: str
    title: str
    affects: str
    status: Literal["AWAITING_PARTNER", "RESOLVED"]
    resolved_on: date | None = Field(
        default=None, description="Date of the partner answer that resolved this decision."
    )
    record: str | None = Field(
        default=None, description="Workspace path of the dated partner decision record."
    )


class OptionCatalogue(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    reasons: list[OptionReasonEntry]
    pending_decisions: list[OptionPendingDecision]
    unknown_code_guidance: str


class OptionCandle(BaseModel):
    start: datetime
    end: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None
    revision_sequence: int


class OptionCandlePage(BaseModel):
    version: Literal["stockbot.expanded-paper-api.v1"] = VERSION
    trial_id: UUID
    series: Literal["SPOT", "VIX"]
    instrument_key: str | None
    interval: Literal["PROVIDER_COMPLETED_BAR"] = "PROVIDER_COMPLETED_BAR"
    basis: Literal["COMMITTED_JOURNAL_THROUGH_EVALUATED_CURSOR"] = (
        "COMMITTED_JOURNAL_THROUGH_EVALUATED_CURSOR"
    )
    from_day: date
    to_day: date
    provenance: Provenance
    items: list[OptionCandle]
    truncated: bool
    incomplete_bars_skipped: int = Field(
        description="Committed bars without open/high/low/close, omitted from items"
    )
