# Multi-model paper implementation plan

Prepared 24 November 2026. Phase 1 requirements/source freeze is delivered; trading decisions remain scoped and unanswered. The [Phase 2 foundation](paper-trial/phase-2.md) is implemented and locally checked, with PostgreSQL verification pending Docker-socket access. [Phase 3 preparation/runtime wiring](paper-trial/phase-3.md) is implemented locally; official closes, volatility history/policy and account/feed verification remain pending. [Phase 4 execution/accounting](paper-trial/phase-4.md) includes the engine, restart state, runtime dispatch, durable execution timers and existing-ledger persistence. Final-price acceptance and quote diagnostics are implemented locally; PostgreSQL verification remains pending. [Phase 5](paper-trial/phase-5.md) has local reducers for NIFTY Model 6, the independent monthly hedge, Model 5 and controlled Models 4/2. Public admission, official opening/close ingestion, settlement, PostgreSQL verification and unresolved trading decisions remain outstanding. See the [Phase 1 record](paper-trial/phase-1/README.md) and [verification evidence](paper-trial/phase-1/baseline-verification.md). Phase 5 acceptance remains pending. [Phase 6 settlement/recovery](paper-trial/phase-6.md) is implemented and locally checked, with PostgreSQL and actual exchange-source acceptance pending. [Phase 7](paper-trial/phase-7.md) now has tested scaled selections and controlled Models 5/6/monthly-hedge adapters on Sensex/Bank Nifty; its entry-policy, actual-data and access acceptance remains pending; reviewed-file import and recorded-opening ingestion are implemented locally. [Phase 8](paper-trial/phase-8.md) now has local operator flatten, durable in-app alerts and bounded daily audit export plus controlled capture-failure and short synthetic load checks; database, sustained deployed load and operational acceptance remain pending. [Phase 9](paper-trial/phase-9.md) has authenticated inspection, queued controls, scoped feed observations, reconciled current-account reports and setup/preflight inspection; exact-version drafts and capture-time start admission are implemented locally; period/comparison/measurement/assessment report support, status/schedules and the frontend handoff are implemented/published locally. Phase 10 engineering verification is complete across all ten local and PostgreSQL scenario groups; actual source/market/frontend/operational acceptance remains separate. Existing results and credentials are preserved; no new model is activated.

## Latest local verification — 26 November 2026

Final Phase 9/10 engineering verification: **1,402 passed, zero failed, zero skipped** against an actual isolated PostgreSQL 17.11 database, with all ten local/database scenario groups verified. Migrations, historical synthetic/authenticated Model 2 lifecycle, static/format checks and frozen evidence all passed; source stayed unchanged. A separate local pass was 1,304 passed/98 skipped; those 98 SQL cases subsequently ran successfully. The temporary database was removed without changing application data. [Saved packet](paper-trial/phase-10/verification.json): ENGINEERING_VERIFIED, engineering_verified=true, counted_live_trial_assessed=false. No further manual rerun is needed to establish this result. See [Phase 10](paper-trial/phase-10.md) and the [frontend handoff](expanded-paper-frontend-handoff.md). Remaining acceptance is actual market/source/frontend/operational evidence and unresolved D01–D06, not a failed database regression.

Earlier database result before the final fixture corrections: **1,334 passed, 60 failed, zero skipped** in the user terminal. That earlier failure is superseded by the final 1,402-test passing verification above. The diagnostic wrapper now retains redacted JUnit exception examples instead of losing causes behind a long failed-test list. The same verification command must be rerun to capture those causes; agent-side Docker remains inaccessible. Implementation availability and local tests do not override this observed regression failure.

## Outcome and boundaries

Extend the existing Model 2 backend into a paper-only system for Models 2, 4, 5 and 6, plus a separately tracked monthly hedge, across NIFTY, Sensex and Bank Nifty. Reuse market data, execution, persistence, recovery and reporting. Keep strategies in Python independent of API/provider code. PostgreSQL remains authoritative. Real orders, real capital and deployment are outside this plan.

Work in the existing backend working tree, including its uncommitted implementation. Preserve saved runs, credentials, datasets, historical contracts and unrelated edits. The separate frontend repository is for a subsequent frontend agent. Backend phases proceed through routine implementation and verification without approval between phases. A missing trading decision blocks only affected behavior.

## Source documents and precedence

Source PDFs are in the parent StockBOT workspace:

1. Index Options Models – Live-Market Paper Trial Spec (NIFTY, Sensex, Bank Nifty).pdf: shared trial, version 2 dated 23 November 2026.
2. Model 4 – Expiry-Day Defined-Risk Strangle (NIFTY) – Candidate Spec v0.2.pdf.
3. Model 5 – Expiry-Day Wide-Wing Strangle (NIFTY) – Candidate Spec v0.1.pdf: includes subsequent v0.2 decisions and failed holdout.
4. Model 6 – Day-Before-Expiry Wide Put Spread (NIFTY) – Candidate Spec v0.1.pdf: includes monthly hedge and subsequent updates.
5. StockBOT Engineering Checklist – Reliability and Kill Switches.pdf.

Also retain the active workspace handoff at `../../docs/implementation/live-trials/README.md`, original Model 2 specification and dated partner answers. The new trial is the proposed governing specification for the expanded paper scope where its owner decisions explicitly override older instructions. Do not silently apply that policy to existing historical runs or change the active handoff as part of planning.

Explicit new trial decisions: models run side by side; Models 5 and 6 have no rupee loss-limit skips or exits; Model 2's NIFTY maximum-loss skip remains; Model 2 on the other indices logs excess maximum loss rather than skipping. Keep older backtest cost assumptions separate from live bid/ask simulation.

## Existing foundation inspected

- `app/live_runtime.py` and `app/infrastructure/live/model2_*`: existing Model 2 runtime and dispatch.
- `app/application/live/` and `app/domain/live/`: paper fills, decisions, feed handling, policy snapshots and recovery.
- `app/infrastructure/live/upstox/`: market-data transport, decoding and instrument metadata.
- `app/db/models/live.py`, `app/db/repositories/live.py`: persisted live state.
- `app/api/v1/live_trials.py`, `contracts/openapi.json`: existing public interfaces.
- `docs/model2-frontend-handoff.md`: current working-tree handoff, including previously reported 747-test verification. This planning task has not rerun those checks.

The runtime has Model 2-specific paths alongside a generic synthetic adapter. Generalization must cover the actual authenticated runtime path; registering strategy names alone is insufficient.

## Phase 1 — Freeze the expanded rules and preserve the baseline

Deliverables:
- A source-to-rule matrix with exact strategy versions, primary and shadow configurations, costs, thresholds, schedules and override scope.
- A new immutable expanded-trial policy identity. Existing Model 2 historical and paper policy identities remain readable and reproducible.
- A short partner decision list for genuine ambiguities; implement independent work while awaiting answers.
- A baseline verification record for the existing Model 2 authenticated lifecycle and historical compatibility.

Resolve before activating affected behavior; exact questions and feature scope are in [partner decisions](paper-trial/phase-1/partner-decisions.md):
- D01: Model 4 midpoint versus executable ask/bid stop trigger.
- D02: 20 returns from 21 closes versus 19 returns from 20 closes; invalid denominator fallback.
- D03: Scaled-width rounding ties and outward missing-wing substitution.
- D04: Inherited Model 4 risk limits and their per-index scope.
- D05: Expanded Model 2 loss/streak controls and VIX emergency inheritance/priority.
- D06: Model 2 minimum credit, VIX ceiling and assumed-margin behavior on the other indices.

Resolved from explicit newer text: automatic recovery after 30 healthy seconds applies only to the new policy; old sessions retain their old recovery policy. Section 15 explicitly requires hypothetical shadow position records; “no position” means no additional primary position/capital. No extra trading approval question is needed for these two points.

Completion: rules are traceable, baseline evidence is recorded, and every unresolved item has a bounded affected feature. Do not invent trading rules.

## Phase 2 — Shared multi-strategy state and runtime

Deliverables:
- Generalize dispatch and strategy interfaces for scheduled decisions, quote updates, exits and settlement, supporting both two-leg and four-leg structures.
- Persist owner, model, index, configuration, strategy/policy version, expiry, primary/shadow designation and pinned contract metadata.
- Isolate positions, duplicate guards, counters and unresolved blocking by the appropriate model/index/configuration identity. Isolate user/session ownership as well.
- Add migrations that preserve existing sessions. Keep runtime ownership, journal sequencing, idempotency and browser-independent operation.
- Isolate a strategy failure so it does not stop other model/index instances.

Completion: two independent strategies can consume the same controlled stream and persist/recover separate positions without duplicate fills or accounting leakage. Existing Model 2 paths remain compatible.

## Phase 3 — Contract data, calendars and causal inputs

Deliverables:
- Daily NSE/BSE contract-master loading with per-expiry lot size, tick size and listed strikes; actual listed expiry dates and holiday/special-session calendars.
- Per-index schedules: expiry-eve entries, expiry-morning checks and entries, time exits and monthly hedge entries, all in IST.
- Completed five-minute spot/VIX candles for decisions and the next completed candle for retries; specified age-limited fallback behavior with provenance.
- Previous official close and opening index/VIX observations for Model 5's gap calculation.
- Bank Nifty relative-volatility input, cap 0.8–1.6, fallback 1.2 and flags; Sensex ratio logged but not applied.
- Subscription planning for candidates, open positions, shadow variants and monthly hedges. Explicitly include selected legs outside the general ±4% band; distant hedges must not disappear from subscriptions.
- Read-only verification of Upstox BSE F&O availability and subscription capacity before enabling Sensex. Confirm current exchange rules from authoritative sources during implementation; document examples are not runtime facts.

Completion: controlled cases select correct contracts, lots and schedules for weekly/monthly and holiday-shifted expiries. Missing BSE access blocks Sensex only.

## Phase 4 — Shared simulated fills and accounting

Deliverables:
- One basket execution service for two and four legs: fresh usable bid/ask, required best-side quantity, continuous one-second qualification, worse of the two readings.
- Entry attempts of 60 seconds, one retry five minutes later, recalculated strikes and distinct skip reasons. Count both attempts as one signal.
- Latched exit trigger, separate trigger/fill timestamps and continued attempts without an entry deadline; alert after five minutes without stopping retries.
- ₹100 per leg round trip, no extra percentage slippage in primary paper fills; retain midpoint/spread diagnostics and separately labeled historical/comparison assumptions.
- Atomic paper basket accounting, correct credit/debit signs and theoretical maximum loss. No simulated partial basket or broker order call.

Completion: controlled cases verify invalidation during the one-second wait, adverse repricing, quantity checks, retry timing, exit persistence, two/four-leg fees and restart without duplicate accounting.

## Phase 5 — Add NIFTY strategies and the monthly hedge

Implement each as an independently testable module using Phases 2–4:

| Strategy | Primary rules | Required comparison |
| --- | --- | --- |
| Model 2 expanded-policy adapter | Existing 1.0 one-day-sd shorts, 200-point wings, NIFTY ₹12,500 max-loss skip; opening stop, 50% credit target, 2× credit closing-cost stop, 14:30 exit | 150-point wing shadow; preserve legacy versions |
| Model 6 / 6A | 15:20 expiry-eve entry; expected move uses calendar days / 365; short put 1.5 moves below spot, long put 500 lower; minimum 0.5 points credit; settlement only | 6B at 2.0 moves |
| Monthly hedge / 6A-H component | Own two-leg debit position, one per index/monthly expiry; first trading day within 30 calendar days, 15:20; buy put 1.5 expected moves below spot and sell put 500 lower; settlement only | Model 6 totals with and without hedge, without double-counting the hedge |
| Model 4 | 09:20 expiry-day entry; 0.5 one-day-sd shorts, 150-point wings, minimum 14 points credit; 2× credit closing-cost stop, no target or time exit; otherwise settlement | 200-point wing and hypothetical held-to-settlement result after a stop |
| Model 5 / 5A-v0.2 | 09:20 expiry-day entry; 1.0 one-day-sd shorts, 500-point wings, minimum 10 points credit; skip absolute opening gap below 0.2 expected one-day moves; settlement only | Original 5A without gap skip; 5A-alt call at 1.25 sd / put at 1.0 sd; 5B remains dropped |

Suggested order inside this phase: retain Model 2, then Model 6, monthly hedge, Model 4, Model 5. Each becomes usable in replay as it is completed.

Completion: every primary strategy completes entry, skip, management and settlement paths through the common runtime. Verify Model 5 gap 0.19 versus 0.21 and Model 6 D=1 versus D=4. Trading ambiguities block only the relevant adapter/configuration activation.

## Phase 6 — Verified settlement and scoped recovery

Deliverables:
- Exchange-specific settlement adapters with source, field, expiry mapping, verification evidence and idempotent application. NSE option expiry settlement fields must not be mistaken for option premiums.
- Per-leg intrinsic payoff, credit/debit P&L, fees and current lot size for all structures.
- Awaiting-settlement state after close, visibly provisional valuation, unresolved state and alert by 10:00 IST next trading day if official settlement remains unavailable.
- Audited manual official-price resolution, including operator, source and time.
- An unresolved position blocks only the affected model/index; other models and indices continue.
- Persisted feed-gap intervals, fresh connection books, versioned recovery behavior, restart reconciliation and manual pause/resume controls. Under the new policy, recover after 30 continuously healthy seconds and retry due exits; a gap alone does not invent a strategy exit.

Completion: restart mid-entry, mid-exit and awaiting settlement yields exactly one result. Official settlement reconciles, and missing settlement blocks only its intended scope.

## Phase 7 — Extend all strategies to Sensex and Bank Nifty

Deliverables:
- Scale wings to spot: Model 2 0.8% (alternative 0.6%), Model 4 0.6% (shadow 0.8%), Models 5/6 and hedge 2.0%; round using the resolved listed-strike policy.
- Scale minimum credits: Model 4 0.055%, Model 5 0.04%, Model 6 0.002% of spot.
- Apply Bank Nifty adjusted VIX, calendar-day expected moves where required, and monthly-only expiry scheduling from actual contracts.
- Model 2 maximum-loss-over flag without a ₹12,500 skip on these two indices.
- Enable each index independently after its feed and settlement requirements pass; missing Sensex access must not hold back NIFTY/Bank Nifty engineering.

Completion: all model/index combinations pass deterministic strikes, pricing, schedule and payoff examples, including simultaneous NIFTY/Bank Nifty monthly expiry and a lot-size change by expiry.

## Phase 8 — Reliability, operator controls and observability

Deliverables:
- Independent pause and paper flatten controls, including flattening when the strategy worker is stopped. Manual intervention is recorded separately from normal strategy exits.
- Tested duplicate protection, one-lot size cap, valid protective legs and stale-data admission rules. Never pretend an exit filled on stale data.
- Risk controls scoped according to Phase 1; no automatic rupee limit on Models 5/6.
- Non-blocking ingestion, scheduling and exit evaluation; overload, lease-loss and storage-failure handling.
- Auditable alerts for feed gaps/recovery, delayed exits, runtime errors, unresolved settlement and operator actions.
- Append-only event history, version/config hashes, daily CSV export and at least three-year retention requirements. Current position projections may update; their history must remain reconstructable. Do not introduce credential transfers or unauthorized backups.
- Frozen historical examples and strict typing checks for changed trading/execution/risk code, extending coverage as those modules are generalized.

Completion: force failures and verify containment, alert delivery through an authorized configured channel, restart correctness, emergency control availability and absence of real-order paths. No messages are sent merely to prepare this plan.

## Phase 9 — Public API, reports and frontend handoff

Status: in progress. Saved-session inspection, queued operator HTTP controls, scoped feed observations and current-account reports are implemented; see [the Phase 9 record](paper-trial/phase-9.md). Setup discovery and read-only preflight inspection are implemented. Exact parameter versions and approved-policy drafts are implemented. Capture-time start admission is implemented locally. Status/schedule summaries, period reports and selected-session primary/shadow/Model 6/hedge comparisons are implemented locally; the [frontend handoff](expanded-paper-frontend-handoff.md) is published. Feed-measurement and exact-version trial assessment support is implemented, including explicit matched/unmatched/mismatched aligned baseline inputs. Actual historical/counterfactual evidence, D01/D04 and PostgreSQL/source/feed acceptance remain pending.

Deliverables:
- Backward-compatible versioned interfaces for model/index selection, setup availability, preflight, commands, feed state, decisions, leg fills, positions, settlement and reports.
- Distinct waiting/skipped/open/exit-pending/awaiting-settlement/unresolved outcomes, scheduled next action and readable reasons. Separate synthetic, replay and real-feed results.
- Daily, expiry, weekly, feed-measurement and trial reports, including primary/shadow comparisons, feed gaps, execution delay, Model 4 stop-versus-settlement, and Model 6 with/without hedge.
- Combined exposure and configurable model combinations computed from saved results without double-counting hedges or mixing shadow cash into primary results. The referenced Combination Book was not among the five PDFs; do not invent its exact format.
- Same-date historical comparisons with explicit matched/unmatched trades, data provenance and policy version. Preserve legacy historical results; publish a new aligned backtest version for completed-candle timing where needed.
- A runnable backend working-tree handoff, migration/settings instructions without secrets, API examples and one local verification command. Expose the NIFTY slice earlier if ready; do not wait for every market-data measurement to begin frontend integration.

Frontend scope for the subsequent agent: model/index filters, candle chart, latest decision/feed status, position/trade details, reports and operator controls. Keep this phase's implementation inside the backend repository.

Completion: authenticated API scenarios can select and run each model/index, restore sessions after reopening and reconcile report values. Contracts and example responses are sufficient for the separate frontend agent. After its work, verify the actual frontend-to-backend journey required by the trial spec.

## Phase 10 — Full replay verification, then live-feed measurement

Status: implementation and all ten local scenario groups complete; see [Phase 10](paper-trial/phase-10.md). Full engineering verification has passed against isolated PostgreSQL; counted live-feed assessment remains pending. The single gate records each separately and exits nonzero when required database scenarios are skipped.

Engineering completion:
- One verification entry point covers the spec's scenario matrix: strategy entries/skips/exits, payoff regions, holiday D=4, monthly hedge dates, scaling, ratio caps/fallback, quantity/recheck/retry behavior, recovery, simultaneous expiries, settlement/manual resolution and paper-only enforcement.
- Run focused checks throughout earlier phases; at the end run the required broader PostgreSQL, migration, historical-compatibility and API-contract checks. Report exact commands/results and outstanding limits.
- Use accelerated clocks and controlled or recorded inputs while the exchange is closed. Engineering completion does not require waiting months for Bank Nifty trades.

Market-dependent work:
- Confirm authorized feed access, actual BSE entitlement, settlement availability and subscription limits.
- Measure 5–10 trading days around each applicable decision time, separately per index: update rates, gaps, spreads, best-side quantity and time to a valid basket. Keep the 30-second quote age provisional until partner-approved measurement fixes it.
- Freeze counted-trial policy; then collect 12 completed trades per model/index. Bank Nifty may need about 12 months; other indices proceed independently.
- Judge execution: entry fill rate at least 90%, mean entry credit at least 90% of matched backtest, exits at least 90% within one minute and all within five minutes, exit-cost allowance and ±₹300 mean P&L difference as specified, verified settlement match.
- Keep trying delayed exits even when the execution timing criterion fails. Report profit/loss without claiming the trial proves profitability. Sensex/Bank Nifty price-result comparison remains pending until matching exchange-data backtests exist; do not manufacture baselines.
- Preserve Model 5's failed holdout and Model 6's statistical/older-data limitations in research reporting. Historical validation and older-data work can continue independently; do not retune frozen rules to rescue results. Real-money activation is a separate future scope.

Completion has two labels: **engineering verified** and **counted live-feed trial assessed**. Do not conflate replay success, observed quotes, completed live-feed paper trades or deployment.

## Delivery order

1. Rules and baseline.
2. Shared runtime/state.
3. Contract/calendar/input support.
4. Shared fills/accounting.
5. NIFTY Model 6, hedge, Model 4 and Model 5 alongside existing Model 2.
6. Settlement/recovery.
7. Sensex/Bank Nifty rollout.
8. Reliability controls.
9. API/reports/frontend handoff.
10. Full replay evidence, measurement and counted trial.

Tests, persistence, safety and contract work accompany each phase; the later phases consolidate them rather than postponing correctness. No duration estimate is committed before Phase 1 confirms the remaining implementation gaps and trading decisions.
