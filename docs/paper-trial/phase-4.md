# Phase 4 — Shared basket execution and accounting

24 November 2026. **In progress:** execution/accounting, journal-referenced restart state, expanded runtime dispatch, durable execution timers and existing-ledger persistence are implemented locally. Final-price entry acceptance and quote diagnostics are now implemented locally. PostgreSQL integration/rollback/rejection verification remains outstanding. No expanded adapter is activated.

## Implemented

`app/domain/live/option_execution.py` supports two-leg put spreads, debit monthly hedges and four-leg protected baskets, using pinned lot/tick sizes and existing book validation without altering legacy Model 2 execution.

- Every committed cut checks all legs, execution-side quantity, complete fresh WebSocket book fields, causal ordering, connection and feed health. The caller must rebuild books within the current connection and advance every cut; endpoint checks alone do not prove continuous qualification.
- Missing, stale, crossed, shallow or interrupted books reset the complete one-second wait. Fills use the worse of two qualifying readings, adverse tick rounding and zero percentage slippage. Prices and saved causal evidence validate on restore.
- Entry deadlines use the scheduled attempt, not delayed activation. After 60 seconds the first attempt returns a retry due five minutes after the original schedule; the second expires with a final skip. The caller must fetch new completed candles, recalculate strikes and create the retry request; stale decisions are not automatically reused.
- Exit triggers remain latched with their original timestamp, have no entry deadline and emit a single alert flag at five minutes. Interruptions reset quote qualification while preserving the exit request.
- Immutable account transitions admit the entire basket, reject duplicate request/position identities and close only the exact held basket. Credit/debit signs, ₹100 per leg round-trip fees, realized P&L and bounded theoretical maximum loss cover both structures. No rupee loss cap is imposed. Intrinsic payoff is a helper, not verified settlement.
- `app/application/live/option_execution_checkpoint.py` saves versioned account/attempt state using exact journal stream/epoch/hash/sequence references. Restore rejects future/changed evidence and retains duplicate-accounting guards and an in-progress quote wait.

## Runtime and persistence integration

`app/infrastructure/live/option_execution_store.py` connects an explicitly opted-in expanded session to the existing paper accounts, intents, fills, positions and ledger. `OptionRuntime` stages the adapter request, emits its committed activation, reconstructs current-connection books through the existing validated reader and advances the common engine. The strategy receives execution feedback and the updated position. Checkpoint, decisions, staged intents and completed fills share the existing fenced transaction; no table migration was needed for this step.

Execution is opt-in through the immutable algorithm definition's `option_execution` record, containing a policy UUID/body hash, explicit capital and (only for controlled fixtures) an explicit market window. The referenced PAPER policy has body `{"version":"stockbot.option-paper.v1","max_quote_age_ms":30000}` for the controlled cases. The quote-age value is an explicit input, not a newly approved market measurement. Primary execution must match the session's existing paper policy and capital. Hypothetical shadow execution has its own per-session virtual account and pinned policy reference; it does not alter generic SHADOW admission or share primary cash. Existing stage-only expanded fixtures retain their old behavior when this opt-in is absent. No public creation/admission path or production adapter was enabled.

Requests pin a timezone-aware scheduled time and attempt number. Activation cannot move an entry deadline. First-attempt expiry saves one retry signal with the same position identity at +5 minutes. The retry must be a new request with the same signal/window; the adapter must recalculate contracts from the new completed candles. The engine does not clone old strikes. A retry that is never submitted expires explicitly. The pending source, active wait, retry signal and last outcome are checkpointed; conflicting pending operations and replayed requests are rejected.

`OptionRuntime.due()` is connected to the normal timer merger. It emits bounded, journal-deduplicated activations, one-second rechecks, entry deadlines, retry deadlines and delayed-exit alerts. Real execution uses the saved calendar window plus the appropriate exchange segment status. Fixture market windows cannot be used by a real binding. Entry requests validate pinned contract rows; real entries additionally validate their daily preparation membership, index, owner, timing, raw record, strike, lot and tick identity. Fill persistence verifies both quote readings against committed instrument/connection evidence and uses the existing append-only fill/ledger tables. Round-trip fees are booked once at close. A stop without a held position cancels the outstanding entry and clears its execution projection together.

## Remaining before Phase 4 completion

- Run the real PostgreSQL entry/exit, restart, reconciliation and rollback cases; skipped tests are not verification. Docker socket access was retried and remains permission denied. No existing database was migrated or repurposed.
- Verify final-price rejection, zero fill/ledger effects and no retry in PostgreSQL. Local acceptance checks now pass. Do not enable a strategy merely because its basket can be priced. D01–D06 remain scoped to their affected adapters.
- Verify retry strike recalculation and explicit skip reporting through real adapters in Phase 5, alongside the persisted retry contract built here. Add broader owner/model/index/shadow failure-isolation and simultaneous-expiry database scenarios.
- Reconcile checkpoint and ledger projections during the recovery work. Feed gaps currently retain the existing expanded pause behavior; automatic healthy-feed recovery remains Phase 6. Unbounded exit requests are preserved, but a paused strategy does not resume automatically yet.

These outstanding items prevent Phase 4 from being labeled complete or production adapters being enabled.

Controlled execution checks: 13 passing cases cover two/four legs, fees/signs, hedge debit risk, adverse pricing, six intermediate invalidation causes, deadlines/retry, continuing exits/alert, journal order and restart/duplicate rejection. Final full-suite evidence is recorded in the main plan.

Continuation checks: 9 local store-boundary cases passed, in addition to the 13 pure execution cases. Four PostgreSQL cases were added for two/four-leg runtime entry/exit, restart, exact cash/fee reconciliation, duplicate delivery and full rollback when fill persistence fails; these remain skipped without a disposable database. Final full-suite evidence is recorded in the plan.

Full local regression: **815 passed, 39 PostgreSQL-dependent skips, one existing Starlette/httpx warning in 10.37 seconds**. Changed-file Ruff, Mypy on the six changed application modules and diff whitespace checks passed. The requirements checksum, nine source hashes and 50 historical/public fingerprints remain unchanged. No actual database migration, real-feed paper trade or deployment was performed.

## Final-price acceptance continuation

`BasketRequest.entry_acceptance` now pins an explicit credit/debit direction, minimum credit or optional maximum debit, optional maximum-loss rejection and an independent flag-only loss threshold. Values must be finite and valid for the direction. Entry limits cannot be attached to exit requests. Existing stage-only and execution fixtures without limits remain readable; real-feed entry staging requires explicit acceptance.

The engine assesses the worse-price, tick-rounded basket after the full one-second qualification and before account/ledger changes. Maximum loss includes ₹100 per leg round-trip fees. Equality passes minimum-credit and maximum-loss/debit boundaries; loss flags apply only above the threshold. Credit, debit or maximum-loss rejection ends the attempt without a fill or retry. The store marks the intent REJECTED, saves the price assessment/reason and completes the expiry signal. Neither changing the request UUID nor changing its position UUID can turn that rejection into another signal. Normal missing-book expiry still offers its one prescribed retry. Successful entry also completes the single signal while preserving exit management.

Acceptance state, signal identity/completion and rejection evidence survive checkpoint serialization. The account refuses a rejected prospective fill even if a caller bypasses the attempt helper. Accepted fills and rejected candidates retain midpoint/spread diagnostics from both qualifying cuts; diagnostics never substitute for executable bid/ask prices. Rejection decisions carry the request/position IDs and source-cut references without pretending a fill occurred.

The runtime enforces the explicit NIFTY minimum credits (Model 2: 12 points; Model 5: 10; Model 6: 0.5) and Model 2's ₹12,500 fee-inclusive maximum-loss cap. Models 5/6 cannot add a rupee-loss skip. The monthly hedge does not invent a debit or rupee-loss cap. Model 4 real-feed admission remains blocked by D04, and other indices remain blocked at the scaled-entry acceptance boundary until their Phase 7 policy is implemented. Controlled fixtures can supply clearly hypothetical thresholds to exercise the generic engine; they do not resolve trading questions or activate a real adapter.

Validation: 20 new local cases cover boundaries, adverse repricing, flag-only loss reporting, debit direction/optional limits, no fill/ledger/retry after rejection, restored rejection state, invalid limits and scope guards. The PostgreSQL suite now includes six execution cases, adding credit/max-loss rejection with zero cash/fill/ledger effects and no retry after restart. Those database cases remain skipped.

Latest full regression: **835 passed, 41 PostgreSQL-dependent skips, one existing Starlette/httpx warning in 10.24 seconds**. Mypy across five changed application modules and changed-file Ruff checks passed. Canonical requirements, all nine source hashes and all 50 historical/public fingerprints remain unchanged. Docker readiness was retried and returned permission denied on the existing socket. No database was repurposed, no production adapter was registered and no live-feed trade was claimed.

Resume with independent Phase 5 NIFTY Model 6 engineering while keeping Phase 4 database verification explicitly pending. Phase 4 is implemented locally, not PostgreSQL verified or activated.
