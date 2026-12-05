"""Static readable catalogue for expanded reason codes and partner decisions.

Descriptive only: codes are emitted by strategy, execution and runtime code; this
module never changes behaviour. Unknown codes must still be shown verbatim.
"""

from datetime import date

from app.api.schemas.option_trials import (
    OptionCatalogue,
    OptionPendingDecision,
    OptionReasonEntry,
)

_REASONS: tuple[tuple[str, str, str], ...] = (
    # Entries
    (
        "SCALED_MODEL2_ENTRY_SELECTED",
        "ENTRY",
        "Model 2 selected its Sensex/Bank Nifty entry basket.",
    ),
    (
        "SCALED_MODEL4_ENTRY_SELECTED",
        "ENTRY",
        "Model 4 selected its Sensex/Bank Nifty entry basket.",
    ),
    (
        "STRIKE_SUB",
        "ENTRY",
        "An unlisted strike was replaced by the nearest allowed listed strike (D03).",
    ),
    (
        "OVERLAP_M2",
        "ENTRY",
        "Model 4 entered while a Model 2 position was open (logged only, D04).",
    ),
    ("R_DEFAULT", "ENTRY", "Volatility ratio could not be computed; 1.2 was used (D02)."),
    (
        "WOULD_PAUSE_DAILY",
        "ENTRY",
        "Daily loss limit would have paused entries; logged only on Sensex/Bank Nifty.",
    ),
    (
        "WOULD_PAUSE_MONTHLY",
        "ENTRY",
        "Monthly loss limit would have paused entries; logged only on Sensex/Bank Nifty.",
    ),
    (
        "WOULD_PAUSE_STREAK",
        "ENTRY",
        "Loss-streak pause would have applied; logged only on Sensex/Bank Nifty.",
    ),
    ("MODEL2_EXPANDED_CONTROLLED_ENTRY_SELECTED", "ENTRY", "Model 2 selected its entry basket."),
    ("MODEL4_CONTROLLED_ENTRY_SELECTED", "ENTRY", "Model 4 selected its entry basket."),
    ("MODEL5_ENTRY_SELECTED", "ENTRY", "Model 5 selected its entry basket."),
    ("MODEL6_ENTRY_SELECTED", "ENTRY", "Model 6 selected its entry basket."),
    (
        "MODEL6_ENTRY_SELECTED_SUBSTITUTED",
        "ENTRY",
        "Model 6 selected its basket using the nearest listed substitute strike.",
    ),
    ("MONTHLY_HEDGE_ENTRY_SELECTED", "ENTRY", "The monthly hedge selected its entry basket."),
    ("SCALED_ENTRY_SELECTED", "ENTRY", "A scaled-index basket was selected."),
    ("PAPER_OPENED", "ENTRY", "The simulated entry filled and the paper position opened."),
    ("PAPER_FILL", "ENTRY", "A simulated basket fill was recorded."),
    ("ENTRY_RETRY", "ENTRY", "The first entry attempt failed; one retry is scheduled."),
    ("ENTRY_RETRY_PENDING", "ENTRY", "Waiting for the scheduled entry retry."),
    ("ENTRY_DEADLINE", "ENTRY", "The entry attempt window ended without a fill."),
    ("RETRY_DEADLINE", "ENTRY", "The retry window ended without a fill."),
    ("WAITING_FOR_ENTRY_INPUTS", "ENTRY", "Waiting for the completed candles the entry needs."),
    (
        "WAITING_FOR_MATCHING_EXECUTION_ACCOUNT",
        "ENTRY",
        "Waiting for the paper account that matches this session.",
    ),
    (
        "WAITING_FOR_OPENING_BARS",
        "ENTRY",
        "Waiting for the 09:15 opening candles needed for Model 5's gap check.",
    ),
    (
        "WAITING_FOR_VERIFIED_OPENING_REFERENCE",
        "ENTRY",
        "Waiting for a verified opening reference before Model 5 can decide.",
    ),
    ("SIGNAL_FINALIZED", "ENTRY", "This strategy cycle has finished."),
    # Skips
    ("LOSS_STREAK_PAUSE", "SKIP", "Skipped: paused for 2 cycles after 3 losses in a row."),
    ("DAILY_LOSS_LIMIT", "SKIP", "Skipped: the ₹7,500 daily loss limit was reached."),
    ("MONTHLY_LOSS_LIMIT", "SKIP", "Skipped: the ₹20,000 monthly loss limit was reached."),
    ("LOSS_STREAK_RESUMED", "OPERATOR", "Trading resumed after the loss-streak pause (alert)."),
    ("SKIP_MARGIN", "SKIP", "Skipped: assumed margin was above 40% of capital (₹2,00,000)."),
    ("WAITING_FOR_DAILY_RATIO", "SKIP", "Waiting for the qualified daily volatility ratio."),
    (
        "WAITING_FOR_PRIOR_CYCLE_RESULT",
        "SKIP",
        "Waiting for the previous cycle's result before applying loss limits.",
    ),
    ("SKIP_CREDIT", "SKIP", "Skipped: the credit was below the minimum."),
    ("SKIP_DEBIT", "SKIP", "Skipped: the debit was outside the allowed range."),
    ("SKIP_MAXLOSS", "SKIP", "Skipped: the maximum possible loss exceeded the limit."),
    ("SKIP_DATA", "SKIP", "Skipped: required market data was missing or stale."),
    ("SKIP_LEGS", "SKIP", "Skipped: no usable quotes for every leg in either attempt."),
    ("SKIP_STRIKE", "SKIP", "Skipped: a required strike was not listed."),
    ("SKIP_WINDOW", "SKIP", "Skipped: no basket filled before the retry deadline."),
    ("SKIP_SESSION", "SKIP", "Skipped: the entry or expiry day is not a normal session."),
    ("SKIP_FLAT", "SKIP", "Skipped: the opening gap was under 0.2 expected moves."),
    (
        "SKIP_UNRESOLVED",
        "SKIP",
        "Skipped: an earlier position for this model and index is still unresolved.",
    ),
    ("VIX_LIMIT", "SKIP", "Skipped: India VIX was above the allowed ceiling."),
    ("MAXLOSS_OVER", "SKIP", "Logged: maximum loss is over the NIFTY limit (no skip here)."),
    ("AMBIGUOUS_SHORT_STRIKE_TIE", "SKIP", "Skipped: the short strike fell exactly between two."),
    ("AMBIGUOUS_LONG_STRIKE_TIE", "SKIP", "Skipped: the long strike fell exactly between two."),
    (
        "MISSING_OR_AMBIGUOUS_SHORT_CONTRACT",
        "SKIP",
        "Skipped: the short contract was missing or ambiguous.",
    ),
    ("MISSING_OR_AMBIGUOUS_ANCHOR", "SKIP", "Skipped: the price anchor was missing or ambiguous."),
    ("INVALID_PROTECTIVE_STRUCTURE", "SKIP", "Skipped: the protective wings were not valid."),
    (
        "MISSING_OFFICIAL_HISTORY",
        "SKIP",
        "Waiting/skipped: official daily-close history has not been imported.",
    ),
    ("OPENING_REFERENCE_REJECTED", "SKIP", "Skipped: the opening reference failed verification."),
    # Exits
    (
        "STOP_SHADOW_BIDASK",
        "EXIT",
        "Shadow check: an ask/bid stop would have fired here (no exit taken, D01).",
    ),
    ("MODEL2_STOP_LATCHED", "EXIT", "Model 2's closing-cost stop triggered; exiting."),
    ("MODEL2_STOP_GAP_LATCHED", "EXIT", "Model 2's stop triggered on a price gap; exiting."),
    ("MODEL2_TARGET_LATCHED", "EXIT", "Model 2's profit target was reached; exiting."),
    ("MODEL2_TIME_LATCHED", "EXIT", "Model 2's 14:30 time exit was reached; exiting."),
    ("MODEL2_EMERGENCY_LATCHED", "EXIT", "Model 2's VIX emergency exit triggered; exiting."),
    ("MODEL2_OPENING_STOP_CLEAR", "EXIT", "Model 2's opening stop check passed."),
    (
        "MODEL2_EXIT_REASON_PROMOTED",
        "EXIT",
        "A higher-priority exit reason replaced the pending one.",
    ),
    ("MODEL4_STOP_LATCHED", "EXIT", "Model 4's closing-cost stop triggered; exiting."),
    ("PAPER_CLOSED", "EXIT", "The simulated exit filled and the paper position closed."),
    ("PAPER_EXIT_DELAY_ALERT", "EXIT", "The exit has not filled for five minutes; still trying."),
    ("EXIT_ALERT", "EXIT", "An exit is delayed; attempts continue."),
    # Settlement
    ("AWAITING_OFFICIAL_SETTLEMENT", "SETTLEMENT", "Expired; waiting for official settlement."),
    ("OFFICIAL_SETTLED", "SETTLEMENT", "Settled from the official exchange price."),
    ("UNRESOLVED_SETTLEMENT", "SETTLEMENT", "Official settlement could not be verified."),
    (
        "UNRESOLVED_SETTLEMENT_ALERT",
        "SETTLEMENT",
        "Settlement is still unverified after the 10:00 deadline.",
    ),
    (
        "OFFICIAL_SETTLEMENT_EVIDENCE_REJECTED",
        "SETTLEMENT",
        "Supplied settlement evidence failed verification.",
    ),
    # Feed
    ("VIX_GAP", "FEED", "No valid India VIX reading for the 30-minute emergency comparison."),
    ("OPTION_FEED_GAP", "FEED", "The market feed had a gap."),
    ("EXPANDED_FEED_GAP", "FEED", "The market feed had a gap."),
    ("OPTION_FEED_RECOVERED", "FEED", "The feed was healthy for 30 seconds and resumed."),
    ("OPTION_RECOVERING", "FEED", "Waiting for 30 healthy seconds before resuming."),
    ("CAPTURE_GAP", "FEED", "Capture recorded a gap in incoming data."),
    ("CAPTURE_FAILED", "FEED", "Capture failed; evaluation is held."),
    ("CONNECTION_CHANGED", "FEED", "The provider connection was replaced."),
    ("CLOCK_DISCONTINUITY", "FEED", "The clock check failed; evaluation is held."),
    (
        "OPTION_SUBSCRIPTION_CAPACITY_EXCEEDED",
        "FEED",
        "Too many instruments for the subscription limit.",
    ),
    ("OPTION_SUBSCRIPTION_BLOCKED", "FEED", "Instrument subscription was blocked."),
    # Operator
    ("OPERATOR_PAPER_FLATTEN", "OPERATOR", "The operator requested a paper flatten."),
    ("OPERATOR_PAPER_FLATTEN_CLOSED", "OPERATOR", "The operator flatten closed the position."),
    (
        "OPERATOR_PAPER_FLATTEN_SETTLED",
        "OPERATOR",
        "The flatten found the position already settled.",
    ),
    ("OPERATOR_FLATTEN_REJECTED", "OPERATOR", "The flatten request was rejected."),
    ("OPERATOR_FLATTEN_ALREADY_RECORDED", "OPERATOR", "A flatten was already recorded."),
    ("OPERATOR_FLATTEN_SIGNAL_FINALIZED", "OPERATOR", "The flatten ended this strategy cycle."),
    ("OPERATOR_NO_POSITION", "OPERATOR", "The flatten found no open position."),
    ("OPERATOR_STOP", "OPERATOR", "The operator stopped the session."),
    ("OPERATOR_SHUTDOWN", "OPERATOR", "The session stopped for an operator shutdown."),
    ("OPTION_STRATEGY_PAUSED", "OPERATOR", "The strategy is paused."),
    # Runtime
    ("OPTION_RESTART_RECONCILED", "RUNTIME", "State was reconciled after a restart."),
    ("OPTION_RESTART_REJECTED", "RUNTIME", "Restart reconciliation failed; held for review."),
    (
        "OPERATOR_RESTART_RECONCILIATION_FAILED",
        "RUNTIME",
        "Restart reconciliation failed; held for review.",
    ),
    (
        "EXPLICIT_RESUME_RECONCILIATION",
        "RUNTIME",
        "Resumed after an explicit reconciliation.",
    ),
    ("RECOVERY_REQUIRED", "RUNTIME", "Recovery is required before continuing."),
    ("OPTION_PREPARATION_UNAVAILABLE", "RUNTIME", "Today's market preparation is unavailable."),
    ("OPTION_PREPARATION_INVALID", "RUNTIME", "Today's market preparation failed validation."),
    ("OPTION_PREPARATION_REFRESHED", "RUNTIME", "Today's market preparation was refreshed."),
    ("EXPANDED_STRATEGY_ERROR", "RUNTIME", "The strategy raised an error; this session is held."),
    ("EXPANDED_RECONCILIATION_FAILED", "RUNTIME", "Account reconciliation failed; held."),
    ("INVALID_EXPANDED_CHECKPOINT", "RUNTIME", "The saved checkpoint failed validation."),
    ("EXPANDED_ADMISSION_EVIDENCE_INVALID", "RUNTIME", "Start admission evidence was invalid."),
    (
        "EXPANDED_CAPTURE_PROVENANCE_MISMATCH",
        "RUNTIME",
        "The capture does not match this session's provenance.",
    ),
    ("LEASE_LOST", "RUNTIME", "The runtime lost its lease; another worker may take over."),
    ("OVERLOADED", "RUNTIME", "The runtime is overloaded."),
    ("DATABASE_UNAVAILABLE", "RUNTIME", "The database was unavailable."),
    ("OWNER_MISMATCH", "RUNTIME", "The request belongs to a different owner."),
    # Blocked: access/data gates, plus codes emitted only by pre-2026-12-05 policies
    (
        "SCALED_REAL_FEED_ADMISSION_PENDING_ACCESS_AND_DATA",
        "BLOCKED",
        "Sensex/Bank Nifty real-feed entries await BSE access and data checks.",
    ),
    (
        "D01_D04_MODEL4_REAL_FEED_POLICY_UNRESOLVED",
        "BLOCKED",
        "Older Model 4 policy: real feed not allowed (superseded 2026-12-05).",
    ),
    (
        "D04_MODEL4_RISK_SCOPE_UNRESOLVED",
        "BLOCKED",
        "Older Model 4 policy: risk scope not set (superseded 2026-12-05).",
    ),
    (
        "D05_EXPANDED_MODEL2_REAL_FEED_INHERITANCE_UNRESOLVED",
        "BLOCKED",
        "Older Model 2 policy: real feed not allowed (superseded 2026-12-05).",
    ),
    ("D02_BANK_RATIO_UNAVAILABLE", "BLOCKED", "Older policy: Bank Nifty ratio unavailable."),
    (
        "D02_UNRESOLVED_ZERO_NIFTY_VOLATILITY",
        "BLOCKED",
        "Older policy: NIFTY volatility was zero (now R_DEFAULT).",
    ),
    (
        "D03_MISSING_WING_SUBSTITUTION",
        "BLOCKED",
        "Older policy: unlisted wing blocked (now STRIKE_SUB).",
    ),
    ("D03_SHORT_ROUNDING_TIE", "BLOCKED", "Older policy: short-strike tie blocked."),
    ("D03_WING_ROUNDING_TIE", "BLOCKED", "Older policy: wing-width tie blocked."),
    (
        "SCALED_REAL_FEED_ADMISSION_PENDING_D02_ACCESS_AND_DATA",
        "BLOCKED",
        "Older scaled policy: real feed awaits access and data checks.",
    ),
    (
        "EXPANDED_SCALED_ENTRY_ACCEPTANCE_NOT_IMPLEMENTED",
        "BLOCKED",
        "Scaled-index entry acceptance is not enabled.",
    ),
    ("SENSEX_RATIO_DIAGNOSTIC_UNAVAILABLE", "BLOCKED", "Sensex ratio diagnostic unavailable."),
    # Preflight blockers
    ("LIVE_TRIALS_DISABLED", "PREFLIGHT", "Live trials are switched off on this server."),
    ("RUNTIME_LEASE_UNAVAILABLE", "PREFLIGHT", "The runtime supervisor is not running."),
    ("EXPANDED_ADAPTER_NOT_REGISTERED", "PREFLIGHT", "No strategy code is registered for this."),
    ("CONFIGURATION_NOT_AVAILABLE", "PREFLIGHT", "This configuration does not exist here."),
    ("CONFIGURATION_REQUIRES_SHADOW", "PREFLIGHT", "This configuration runs only as a shadow."),
    ("D01_UNRESOLVED", "PREFLIGHT", "No longer emitted: answered 2026-12-05."),
    ("D02_UNRESOLVED", "PREFLIGHT", "No longer emitted: answered 2026-12-05."),
    ("D03_UNRESOLVED", "PREFLIGHT", "No longer emitted: answered 2026-12-05."),
    ("D04_UNRESOLVED", "PREFLIGHT", "No longer emitted: answered 2026-12-05."),
    ("D05_UNRESOLVED", "PREFLIGHT", "No longer emitted: answered 2026-12-05."),
    ("D06_UNRESOLVED", "PREFLIGHT", "No longer emitted: answered 2026-12-05."),
    ("PREPARATION_NOT_YET_AVAILABLE", "PREFLIGHT", "The market preparation is not ready yet."),
    ("PREPARATION_DATE_MISMATCH", "PREFLIGHT", "The market preparation is for another day."),
    ("EXPIRY_NOT_LISTED", "PREFLIGHT", "That expiry is not listed."),
    ("EXPIRY_NOT_MONTHLY", "PREFLIGHT", "The monthly hedge needs a monthly expiry."),
    ("NO_ENTRY_SCHEDULE_ON_PREPARATION_DAY", "PREFLIGHT", "No entry is scheduled today."),
    ("SCHEDULE_REQUIRES_SKIP", "PREFLIGHT", "Today's schedule requires a skip."),
    ("ENTRY_WINDOWS_PASSED", "PREFLIGHT", "Today's entry windows have passed."),
    ("STRATEGY_CYCLE_ALREADY_EXISTS", "PREFLIGHT", "A session for this cycle already exists."),
    ("NO_APPROVED_FEATURE_POLICY", "PREFLIGHT", "No approved feature policy matches."),
    ("NO_APPROVED_CALENDAR_POLICY", "PREFLIGHT", "No approved calendar policy matches."),
    (
        "NO_APPROVED_INSTRUMENT_MANIFEST_POLICY",
        "PREFLIGHT",
        "No approved instrument manifest matches today's preparation.",
    ),
    ("NO_APPROVED_PAPER_POLICY", "PREFLIGHT", "No approved paper policy matches."),
    (
        "DRAFT_VERSION_AND_APPROVED_POLICIES_REQUIRED",
        "PREFLIGHT",
        "Checked when the draft is created.",
    ),
    ("CAPTURE_TIME_ADMISSION_REQUIRED", "PREFLIGHT", "Checked against live capture at START."),
    ("OPTION_BOOKS_NOT_EVALUATED", "PREFLIGHT", "Option quotes are checked only at START."),
)

# All answered 2026-12-05; see DECISIONS_RECORD. Update only from a dated partner
# answer recorded in docs/partner-review.
DECISIONS_RESOLVED_ON = date(2026, 12, 5)
DECISIONS_RECORD = "docs/partner-review/2026-12-05-expanded-paper-decisions-D01-D06.md"
_DECISIONS: tuple[tuple[str, str, str], ...] = (
    ("D01", "Which price triggers Model 4's stop", "Model 4 stop activation"),
    ("D02", "Relative-volatility lookback length", "Bank Nifty ratio-dependent rules"),
    ("D03", "Scaled-width ties and missing wing strikes", "Sensex/Bank Nifty strike scaling"),
    ("D04", "Model 4 inherited risk controls per index", "Model 4 risk activation"),
    ("D05", "Model 2 controls in the new policy", "Expanded Model 2 controls"),
    ("D06", "Model 2 filters on Sensex/Bank Nifty", "Model 2 entries on Sensex/Bank Nifty"),
)


def catalogue() -> OptionCatalogue:
    return OptionCatalogue(
        reasons=[
            OptionReasonEntry(code=code, category=category, summary=summary)  # type: ignore[arg-type]
            for code, category, summary in _REASONS
        ],
        pending_decisions=[
            OptionPendingDecision(
                id=ident,
                title=title,
                affects=affects,
                status="RESOLVED",
                resolved_on=DECISIONS_RESOLVED_ON,
                record=DECISIONS_RECORD,
            )
            for ident, title, affects in _DECISIONS
        ],
        unknown_code_guidance="Show unknown codes verbatim; the catalogue is descriptive only.",
    )
