# Phase 10 — Consolidated engineering verification and trial assessment

26 November 2026. **Phase 10 engineering verification has passed: 1,402 tests, zero failures, zero skips, with all ten local and PostgreSQL scenario groups verified.** This is the final engineering phase in the saved implementation plan. Counted live-feed assessment remains separate and incomplete. No strategy registration, trading rule, production activation, real order, deployment or frontend modification was added during this phase.

The [saved machine-readable verification packet](phase-10/verification.json) is the source of the latest outcome. The [scenario matrix](../../contracts/paper-trial/scenario-matrix-v1.json) names concrete local and database test modules for ten groups. The [frontend handoff](../expanded-paper-frontend-handoff.md) describes the implemented interface.

## Final direct verification

The agent reproduced all four remaining failures against an isolated PostgreSQL database, corrected their causes, and verified the same twelve focused scenarios with zero failures/skips before running the complete gate. Shared fixture construction now reuses identical immutable contract snapshots and paper-policy records, preserving the existing uniqueness constraints. Money assertions compare Decimal values rather than cosmetic string scale. The four-leg exit test now checks the actual adverse initial/recheck leg prices and resulting cash/fees; an independent pure-engine regression confirms the mixed-quote cut's `-270` net result. The execution engine was not changed to force the old optimistic test expectation.

The complete normal verifier was then executed using PostgreSQL 17.11 through the reachable loopback service, in a new empty `stockbot_verify_<uuid>` database. All migrations, the historical synthetic and authenticated Model 2 lifecycle verifiers, the full regression, frozen evidence, static/format checks and every named scenario passed. The agent created and removed only the temporary database; the application database and its contents were untouched. The saved packet records `ISOLATED_LOOPBACK_POSTGRES`, `ENGINEERING_VERIFIED` and unchanged source during verification. The user does not need another manual rerun to establish this result.

## Confirmed database fixture corrections

The saved JUnit exceptions identify two concrete setup failures. The shared `prepare_instance()` helper called `sync_registry()` with its default commit while already inside `factory.begin()`, closing the caller-owned transaction before the next query. It now uses the existing `commit=False` mode. The two post-request rejection scenarios also omitted the ledger/settlement schema that runtime ownership startup needs; they now install the same disposable schema as the successful admission scenarios. Production transaction semantics and all strategy/assertion behavior remain unchanged. Actual PostgreSQL re-execution is still required; the previous user run remains 60 failed until the corrected scenarios execute.

## One verification command

From the backend directory:

```bash
rtk proxy .venv/bin/python -m scripts.verify_expanded_paper
```

The command verifies the frozen specification, all nine source fingerprints and all 50 historical/public fingerprints. It checks the expanded API and relevant source formatting/static types, runs the complete local suite, and checks actual JUnit results for each required scenario module. Missing modules, failed tests and skipped required modules cannot become a successful scenario. It hashes the implementation/contracts/dependency lock before and after verification, rejecting a source change during the run.

By default, when Docker is available, it invokes the existing disposable-database `scripts/check_model2_postgres.sh`, including migrations, the historical synthetic/authenticated lifecycle verifiers and the complete suite. It parses that run's JUnit results and requires the database scenario modules to execute successfully. It does not point at or migrate the user's normal database, start provider capture or deploy anything. For environments without Docker socket access, an operator can explicitly supply `STOCKBOT_PHASE10_ISOLATED_DATABASE_URL` for a newly created empty loopback database named `stockbot_verify_` plus 32 hexadecimal characters. The verifier rejects ordinary application/remote/query-overridden URLs and nonempty public schemas before migrations. This uses the same migration/lifecycle/regression script; the caller owns creation and cleanup. The override URL and credentials are never included in the packet. Default Docker behavior is unchanged.

Results are saved to `docs/paper-trial/phase-10/verification.json`. `--output PATH` selects a different report path. `--local-only` explicitly leaves database acceptance blocked; it cannot produce a full engineering pass. Successful process output is omitted. Failed steps retain and print a bounded diagnostic tail with connection URLs, credentials, sensitive assignments and headers redacted. The disposable-database script emits stage markers so container start, readiness, migration, fixture, HTTP and regression failures can be distinguished. A missing JUnit report is NOT_CREATED with zero executed test counts, not an invented failed test.

| Exit | Meaning |
| --- | --- |
| 0 | Required local and disposable PostgreSQL scenario checks passed against unchanged source |
| 1 | A fingerprint, static, regression or required scenario check failed |
| 2 | Local checks passed, but PostgreSQL acceptance is blocked/unrequested |

`engineering_verified` and `counted_live_trial_assessed` are deliberately separate fields. Even a future engineering pass does not claim authorized provider/BSE access, measured policy approval, successful deployed operation or twelve qualifying live trades. The packet lists these external acceptance items explicitly. Its scenarios include controlled implementations and unresolved-rule guards; they do not activate the blocked configurations.

## Current verified result

- **Complete PostgreSQL run: 1,402 passed, zero failed, zero skipped.** The existing Starlette/httpx deprecation warning remains.
- Separate local run: 1,304 passed, 98 database-dependent skips. Those 98 cases were subsequently executed successfully in the PostgreSQL run; they are not an outstanding acceptance gap.
- All ten local and database scenario groups passed: identity/admission; NIFTY models/payoffs; calendars/inputs/scaling; atomic baskets/depth/recheck/retry; settlement/recovery; containment/fencing/operator controls; authenticated status/accounting; period/comparison/audit; measurement/historical assessment; historical/API compatibility.
- Ruff check and format passed over 92 expanded option/verifier files; Mypy passed over six modules. All nine original source hashes, all 50 historical/public fingerprints and the frozen specification match. Code remained unchanged during verification.
- Migrations and the synthetic/authenticated historical Model 2 lifecycle checks passed against a fresh isolated PostgreSQL 17.11 database. It was removed after verification. Docker socket access remains unavailable to the agent, but it no longer blocks actual database verification because the loopback service was reachable.

Current packet status: **ENGINEERING_VERIFIED**, with `local_engineering_verified=true`, `engineering_verified=true` and `counted_live_trial_assessed=false`. The verifier exited 0. Prior failure records below document the now-corrected journey; they do not override this final result.

## Completed reporting support

Phase 9's remaining independent report implementation is now included:

- `GET /api/v1/option-trials/{id}/report/measurement?from_day=...&to_day=...` reads bounded scoped journal evidence across the trial's retained capture bindings, through its evaluated cursor. It reports observed IST days/minutes, book update counts, inter-update gaps, spread/depth summaries and committed capture gaps. Initial snapshots, unrelated keys and non-book updates do not count as forward book observations. Spread reconstruction cannot cross a gap, connection generation or stale field boundary. Missing minutes/days are not assumed covered. At most 50,000 inputs and 1,000 scoped keys are examined; excess or invalid evidence rejects the complete report.
- `POST /api/v1/option-trials/reports/assessment` reconciles 1–100 distinct owned sessions from one exact parameter/code/policy/artifact/configuration/index/shadow/fixture scope. It returns entry-fill counts, one signal per observed strategy cycle including pre-execution skips, first-qualified/fill delays, pending/filled quote-exit delays, official settlement counts, same-date/expiry/basket/policy baseline matches and explicit missing/mismatched/unused rows. The completed report includes 12-trade, 90% fill, 90% credit, exit-cost allowance, 60/300-second and ±₹300 mean P&L checks, with pending/not-applicable states instead of assumed passes.
- Source-matched baseline inputs require a named aligned version, completed-candle causal timing declaration, source reference/hash and exact entry day/expiry/contract-side/quantity/policy identity. Scaled-index exit-cost comparisons also require matched spot. Unknown, duplicate, nonfinite or misaligned evidence cannot silently qualify. Supplied baseline source identities are explicitly client-declared, not independently downloaded/verified. Actual matching exchange-data backtests remain a separate acceptance input.
- Fixtures can meet controlled numerical criteria but remain `counted_trial=false`. Normal-capture results also retain the outstanding measurement/counted-policy acceptance requirement. Profitability is not an execution pass criterion. Official settlement remains distinct from a quote exit, with reconciliation performed before assessment.

Model 4's existing primary/held-to-settlement shadow configurations can be inspected separately through comparison reporting. Actual stop-versus-settlement acceptance remains blocked by D01/D04 and valid counterpart evidence; the implementation does not guess the stop trigger or fabricate a counterfactual trade.

## What is still required for sign-off

1. Engineering/database verification is now complete for the current working tree. Reverification is needed after future implementation changes, not as another manual step for this result.
2. Exercise the subsequent frontend against the published backend working tree and contract. This task did not implement the frontend.
3. Supply/verify authorized actual feed access, BSE entitlement where relevant, official settlement source availability, subscription capacity and same-date aligned historical baselines. Preserve D01–D06 restrictions.
4. Complete the prescribed 5–10 trading-day per-index measurements around real decision times, obtain the partner's fixed policy, then collect twelve completed qualifying trades per model/index. Measurement reports provide observed evidence; day counts alone do not prove complete window coverage or approve quote age.
5. Complete sustained full-runtime/database load, retention/export operation and any separately authorized external notification delivery. Existing short synthetic queue/book checks do not establish deployed capacity.

These remaining items are acceptance/access/trading decisions and real-market observations. They are not silently marked complete by local replay success. Real-money activation remains outside this project scope.


## User-terminal failure and diagnostic correction

The user-terminal run on 26 November passed all local/static checks and reached the PostgreSQL script, which exited 1 before producing its JUnit report. The original wrapper discarded the subprocess output and incorrectly represented an absent test report as one failed database test. The exact database cause is therefore not recoverable from that saved packet; it is not evidence that a PostgreSQL assertion failed.

The wrapper now preserves redacted failure diagnostics, prints the failing stage and distinguishes missing/invalid JUnit from executed tests. Five added diagnostic regression cases pass. The [separate local diagnostic-fix verification](phase-10/diagnostic-verification.json) reports 1,296 passed, 98 skips, all ten local groups and static checks passed. It used explicit local-only mode to preserve the user's failed `verification.json`; the agent's Docker access remains denied. Rerun the original single verification command in the user terminal to capture the actual PostgreSQL error. No underlying database failure has been claimed fixed without that evidence.


## Migration 21 syntax correction

The next user-terminal run identified the actual failure: PostgreSQL rejected the unparenthesized `CASE` on the right of `saved.mode IS DISTINCT FROM` inside `live_validate_option_instance()`. Migration `20261124_21` now encloses that expression in parentheses, preserving the existing PAPER/SHADOW identity rule. A scan of the migrations found no other instance of the same unparenthesized pattern. No new migration or application behavior was introduced; this fixes creation of the previously unapplied trigger function.

The focused migration/version/verifier checks pass. The consolidated local-only gate is rerun into `phase-10/diagnostic-verification.json`; this does not substitute for executing the corrected SQL on PostgreSQL. Agent-side Docker remains permission denied. Rerun the same normal verifier from the user terminal to apply the corrected migration in its disposable test database and proceed to the previously unexecuted database scenarios.


## PostgreSQL regression reached: 60 failures

After the migration-21 correction, the user-terminal verifier completed migration/startup and the preceding synthetic/authenticated lifecycle steps, then reached the full regression. Actual result: **1,334 passed, 60 failed, zero skipped**. These are executed database regression failures, not missing access or skipped tests. Engineering acceptance remains false.

The process-output tail retained only the list of failed test names; the temporary JUnit file was removed after counts were extracted. The underlying exceptions cannot be inferred reliably from that list. The verifier now saves bounded redacted JUnit exception messages and trace excerpts, deduplicated by module/cause, before deleting temporary reports; it prints sample exceptions after the process tail. Two regression cases cover long failure lists and direct exception retention. Agent-side Docker remains inaccessible, so the next user-terminal run of the same command is needed to capture and fix the actual shared and individual causes. No application or test assertion was weakened based on guesses.
