# Phase 8 — Reliability and operator controls

25 November 2026. **Operator controls, local capture-failure checks and short synthetic load checks are implemented and exercised. Phase acceptance remains pending.** No live model was activated, no existing database was migrated, no credentials were read/copied, and no external notification was sent. PostgreSQL, sustained deployed load and operational acceptance still need evidence.

## Independent paper flatten

`app/domain/live/option_operator.py` defines owner-scoped, versioned operator intent. `app/infrastructure/live/option_operator_store.py` queues requests and results in the existing append-only trial journal; no new table or migration is needed. Acceptance checks ownership, current revision, immutable strategy identity and the target position. Idempotency binds the request's action/owner/reason/key; repeating it does not create another operation. A stale revision is not accepted as a new command. Requests and their applied/rejected results remain separate from actual fill confirmation.

The fenced runtime consumes a committed operator barrier and reconciles account cash, ledger and positions before acting. It does not invoke the strategy reducer to flatten. A paused strategy or missing reducer can therefore retain an independent execution path. The market-data capture/execution process must still run: the command can queue while it is down, but no fresh-quote fill is claimed while the entire process is stopped.

For an open position, flatten closes exactly its pinned basket and one contract lot per leg. It uses the common fresh-book, depth, continuous one-second and adverse two-reading execution rules. It has no entry-credit or rupee-loss filter. An already outstanding exit is adopted with its original ID and trigger rather than duplicated. A flat account has pending entries/retries cancelled and its signal finalized without a fabricated trade. Expired/unresolved positions continue through verified settlement rather than acquiring a zero-priced or stale quote exit.

The strategy stays paused after flatten. The operator action, actor, reason, request/application/completion timestamps and position/exit IDs are saved separately from strategy state. Operator decisions and execution notices cite the operator/executor source hash and retain the strategy's source hash for comparison. A later strategy resume cannot silently undo a finalized operator-flatten signal. STOP remains blocked while a position is held or unresolved.

Restart reconciliation preserves pending operator requests and manual exits even without a registered reducer. It binds the new capture stream, resets interrupted qualification and retains the strategy's paused state. Feed recovery still requires 30 healthy seconds; flatten does not bypass gaps or bad books. A manually paused held position can also rebind for settlement bookkeeping without unpausing its strategy. Failed account/checkpoint reconciliation rejects the action, preserves the held projection and records the rejection.

The shared subscription planner now retains held/pending exit legs plus the pinned spot/VIX keys when a daily preparation is stale or its candidate catalogue exceeds capacity. This is an **exit-only** fallback using the saved sourced calendar/session and original contracts. It does not make a stale preparation current for new entries, bypass the actual connection capacity, or create quote books. Missing calendar/feed evidence still prevents a simulated fill.

## Local operator commands

`app/cli/option_controls.py` provides a local database operator interface. Database access is its administrative boundary; it is not a newly published unauthenticated HTTP endpoint. Public authenticated control contracts remain Phase 9 work. The owner must match the immutable expanded strategy owner; legacy Model 2 sessions are not relabelled as expanded sessions.

Queue a paper flatten, then inspect its current state:

```bash
rtk proxy .venv/bin/python -m app.cli.option_controls \
  --trial-id ACTUAL_TRIAL_UUID --owner ACTUAL_OWNER \
  flatten --idempotency-key UNIQUE_OPERATOR_KEY --reason "Manual paper close"

rtk proxy .venv/bin/python -m app.cli.option_controls \
  --trial-id ACTUAL_TRIAL_UUID --owner ACTUAL_OWNER status
```

`--revision` is optional; when omitted, the command reads the current revision under the owner/session lock. The status response distinguishes pending requests, applied/rejected control results and the current manual-exit state. Acceptance is not a fill. The same CLI supports `pause`, `resume` and `stop` through the existing durable command-barrier path, with a required reason and optional idempotency key/revision. These preserve existing execution and policy restrictions.

## Alerts and audit export

Gap/recovery, delayed exit, unresolved settlement, rejected settlement evidence, strategy failure and operator-action notices now also create durable `OPTION_ALERT` records. They point to committed input cuts and are isolated by session/owner/model/index. These are **in-app journal deliveries**, readable with the CLI's `alerts` command. They are not email, Telegram, Slack or SMS deliveries. No external recipient/channel was configured or contacted, and external notification acceptance is not claimed.

`app/cli/export_option_day.py` reads an owner-scoped repeatable-read snapshot for one IST date. Its versioned CSV separates operator/alert events, decisions, quote fills, official settlement and ledger entries; it includes scope/fixture labels, times, provenance and payload checksums. It does not mislabel today's mutable account projection as a historical daily snapshot. Spreadsheet-sensitive text is escaped. The export is bounded to 50,000 rows and 32 MiB, buffered until complete and rejected rather than silently truncated.

```bash
rtk proxy .venv/bin/python -m app.cli.export_option_day \
  --trial-id ACTUAL_TRIAL_UUID --owner ACTUAL_OWNER \
  --day YYYY-MM-DD > daily-paper-audit.csv
```

This is an explicit export command, not a configured recurring job or an authorized backup. Existing append-only journal/fill/ledger protections remain in place. The minimum retention requirement is three years; no pruning or evidence-deletion task was introduced. Capacity planning, deployed retention operation, scheduled export configuration and authorized external notification delivery remain operational acceptance work.

## Capture failures and transaction fencing

The capture progress cursor now records successful journal commits before evaluation-backlog admission. A count/byte/age overload therefore cannot falsely report a durable input as lost or evaluated. Shared storage and lease errors terminate capture; a scoped reducer/domain error pauses its own strategy lane and permits a healthy sibling to continue. The tests distinguish these boundaries without treating mocked lane checks as SQL rollback evidence.

Ingress rejects a packet containing negative or future local monotonic timestamps before admitting any of its rows. A wall-clock discontinuity prevents further strategy evaluation while preserving the true journal cursor. Quality-gap persistence clamps a declared future start to the current database time and retains the original declaration for audit. Intentional shutdown drains committed work without starting stale evaluations or misreporting the skipped work as an overload.

Restart scheduling excludes previously committed normal restart attempts before applying its 16-session bound. Failed held projections cannot repeatedly occupy the first page and starve later sessions. An operator flatten queued after a rejected normal restart uses a command-specific restart identity. If that reconciliation fails, it records a rejected operator result and a durable error alert rather than leaving a permanently pending command.

Every expanded mutating evaluation/control/recovery transaction flushes staged checkpoint, ledger and audit changes, then rechecks the runtime lease against a fresh database clock before commit. Storage or lease failures propagate as shared failures rather than becoming a strategy-only pause. SQL rollback after an actual staged fill remains a written PostgreSQL acceptance scenario, not a locally executed claim.

## Short synthetic load observations

Both commands completed all expected inputs through the real capture queue and in-memory book-validation callback:

| Command arguments | Inputs evaluated | Effective updates/s | Evaluation p95 | Evaluation maximum |
| --- | ---: | ---: | ---: | ---: |
| `--rate 200 --seconds 5` | 1,000 | 199.88 | 27.006 ms | 28.931 ms |
| `--rate 1000 --seconds 3` | 3,000 | 997.57 | 29.371 ms | 30.702 ms |

Run with `rtk proxy .venv/bin/python -m scripts.benchmark_live_trials` plus the arguments above. Scope is `SYNTHETIC_IN_MEMORY_CAPTURE_AND_BOOK_VALIDATION`: this exercises queueing and a simple quote-quality callback, with in-memory journal assignment. It does not measure PostgreSQL commits, full multi-strategy reduction, real provider latency, sustained service operation or deployed capacity. The results are observations, not an acceptance threshold or a trading-performance claim.

## Verification and resume

Twenty-six local controlled cases cover protected two/four-leg and debit structures, one-lot preservation, stable exit IDs, adoption, pending-entry cancellation, awaiting settlement, reducer-independent paused execution, checkpoint restore, exactly-once fees/results, invalid-book timeout behavior, operator validation, CSV provenance/checksums/formula escaping and row/byte bounds.

Nineteen additional controlled local cases cover shared storage/lease failures, evaluation count/byte/age overload, durable cursor accuracy, wall-clock discontinuity, atomic rejection of invalid monotonic timestamps, gap clamping, shutdown draining, scoped reducer failures, foreign capture rejection and restart identity. These pass locally.

Eleven Phase 8 PostgreSQL cases are written: the original seven cover owner/idempotency isolation, paused flatten without a reducer, restart mid-flatten, pending-entry cancellation, daily audit SQL and exit-only stale/blocked subscriptions. Four additional cases cover rollback after ledger persistence on storage failure or lease expiry, operator flatten after rejected restart, and scheduling 20 damaged held projections across the 16-session bound. They remain skipped without a disposable test database. They are not actual database or market acceptance.

Full regression: **1,099 passed, 72 PostgreSQL-dependent skips, one existing Starlette/httpx warning** (`rtk proxy .venv/bin/python -m pytest --tb=short -q`). Ruff check/format passed across eight changed files; Mypy passed across the five changed application/domain/infrastructure modules. Frozen requirements, all nine source hashes and all 50 historical/public fingerprints remain unchanged. The existing single `scripts/check_model2_postgres.sh` entry point discovers the new database tests; Docker API access remains permission denied here.

Remaining Phase 8 acceptance is PostgreSQL execution, sustained full-runtime load, authorized external notification delivery and deployed retention/export operation. Continue independent Phase 9 public API/reports/frontend handoff while retaining these acceptance gaps. Keep D01–D06, actual exchange/source/feed/BSE verification and deployment status explicit. No skipped check, queued command, synthetic quote or in-app alert is evidence of a real-feed completed trial.
