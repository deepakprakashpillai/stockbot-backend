# Phase 9 — Expanded API, reports and frontend handoff

26 November 2026. **Phase 9 implementation is delivered locally: authenticated inspection/status/schedules, controls/admission, current/period/comparison/measurement/assessment reports and CSV. The frontend handoff is published and all ten engineering scenario groups now pass against actual PostgreSQL. Market/source/frontend acceptance remains pending.** Source-matched historical report support requires actual aligned baseline inputs; PostgreSQL and actual source/feed acceptance remain pending. No model was activated, database migrated, credential transferred, external notification sent or frontend modified.

## Published interface

The additive `/api/v1/option-trials` routes use the existing local-session cookie, origin checks, command rate limit and `live_trials_enabled` mutation gate. Owners come from the authenticated principal, never a client-supplied owner. Foreign, missing and legacy sessions without an expanded binding return the same 404. Owned trial and immutable binding/checkpoint validation precede controls.

The separate [expanded OpenAPI contract](../../contracts/paper-trial/expanded-api-v1.json) has a [checksum](../../contracts/paper-trial/expanded-api-v1.sha256). Its response version is `stockbot.expanded-paper-api.v1`. Generate it with:

```bash
rtk proxy .venv/bin/python -m scripts.export_option_openapi
```

This command writes only the new expanded contract. The frozen `contracts/openapi.json`, its checksum and historical Model 2 contracts remain unchanged. The running application's `/openapi.json` includes both old and new routes. Contract verification compares the new document to the running route definitions and checks the frozen public fingerprint.

| Method and path | Behavior |
| --- | --- |
| `GET /api/v1/option-trials` | Saved sessions owned by the caller; filters `model`, `index`, `shadow`, `expiry`; UUID pagination with `limit` and `after_id` |
| `GET /api/v1/option-trials/{trial_id}/status` | Same-snapshot detail, scoped feed health, latest evaluated decision, pinned cycle actions and known execution timers |
| `GET /api/v1/option-trials/{trial_id}` | Validated binding/checkpoint, saved lifecycle, position, execution outcome, outstanding basket, recovery and operator state |
| `GET /api/v1/option-trials/{trial_id}/events` | Append-only audit events and in-app alerts, ascending sequence; `after_sequence` pagination |
| `GET /api/v1/option-trials/{trial_id}/decisions` | Decisions, reasons, outputs and source/code/policy references; compound sequence/ordinal pagination |
| `POST /api/v1/option-trials/{trial_id}/commands` | Queue `START`, `PAUSE`, `RESUME`, `STOP` or `FLATTEN`; return 202 and command identity |
| `GET /api/v1/option-trials/{trial_id}/commands/{command_id}` | Owner-scoped lifecycle or flatten command receipt/result |
| `GET /api/v1/option-trials/{trial_id}/feed` | Scoped provider-update age/generation, capture-gap/recovery observations and global runtime lease status |
| `GET /api/v1/option-trials/{trial_id}/report` | Reconciled current cash, realized results, leg fills, positions, official settlement and ledger evidence |
| `GET /api/v1/option-trials/{trial_id}/report/period` | Reconciled inclusive IST date range, daily/ISO-week buckets and closed-result evidence |
| `GET /api/v1/option-trials/{trial_id}/report/expiry` | Bound expiry plus known cycle activity through the current checkpoint |
| `GET /api/v1/option-trials/{trial_id}/audit.csv` | Complete bounded daily CSV attachment with row count and byte checksum |
| `GET /api/v1/option-trials/{trial_id}/report/measurement` | Bounded scoped committed-input book/gap diagnostics through the evaluated cursor |
| `POST /api/v1/option-trials/reports/assessment` | Exact-version reconciled execution/trial checks with explicit matched, unmatched and mismatched baseline evidence |
| `POST /api/v1/option-trials/reports/compare` | Read-only comparison of 2–8 distinct owned same-index sessions; primary/shadow separation and hedge-once totals |
| `GET /api/v1/option-trials/setups` | Current exact runtime registrations/configurations, hashes, shadow-only requirements and scoped pending trading decisions; optional `index` filter |
| `GET /api/v1/option-trials/preparations` | Latest available owned preparation per index for `day`, defaulting to the current IST date |
| `POST /api/v1/option-trials/preflight` | Read-only inspection of an owned preparation and selected model/configuration/expiry/shadow scope |
| `POST /api/v1/option-trials/versions` | Allocate an owned exact parameter version for a registered model/index/configuration |
| `GET /api/v1/option-trials/versions/{version_id}` | Read an owned version after validating current code/policy/artifact identity |
| `POST /api/v1/option-trials` | Persist an approved-policy draft in `CREATED` state, without starting it |

Read endpoints use a repeatable-read, read-only database transaction so projection, queue and result reads share one snapshot. Pages default to 50 rows and are bounded at 200. Session ordering uses UUID, not creation time. Event ordering uses the per-trial event sequence; decision ordering uses `(source_sequence, ordinal)`. Follow the returned cursor without inventing offsets. Each HTTP request gets a new snapshot; a multi-page audit is not a frozen export.

## State and control semantics

The trial's saved lifecycle and execution state are separate. Detail distinguishes `WAITING`, `ENTRY_PENDING`, `OPEN`, `EXIT_PENDING`, `AWAITING_SETTLEMENT`, `UNRESOLVED`, `SKIPPED` and `CLOSED`. A paused strategy can retain an open position or outstanding exit. Settlement/unresolved states take priority over a pending exit. `checkpoint_at`, cursor and revision identify saved progress; a persisted `RUNNING` state alone does not certify a healthy process or fresh feed.

Detail exposes the pinned basket and original per-contract lot sizes. Pending activation/retry time and entry-attempt deadline are separate optional fields; they are not a promise that a trade will fill at that time. A delayed exit has no fabricated completion deadline. All responses retain `fixture_only` and scope/shadow identity, and summaries currently set `counted_trial=false`. This interface does not turn existing controlled sessions into accepted real-feed trials.

Commands require a nonblank `Idempotency-Key`, integer `expected_revision`, supported action and nonblank reason. Use a distinct key for each intended action and preserve the full original body when retrying. Existing lifecycle commands retain their principal-scoped idempotency checks, including revision/body matching. Flatten retains its trial-scoped request identity, permitting an identical retry after the accepted request increments revision. Reusing a key across flatten and lifecycle controls on the same session returns 409. Runtime barrier application still enforces lifecycle and position restrictions; a queued command can later be rejected.

For example, after reading an actual session's current revision:

```http
POST /api/v1/option-trials/<trial-uuid>/commands
Cookie: stockbot_session=<existing-local-session>
Origin: http://localhost:5173
Idempotency-Key: <unique-request-key>
Content-Type: application/json

{"action":"FLATTEN","expected_revision":<current-revision>,"reason":"Manual paper close"}
```

The configured frontend origin must match the request's origin. A successful response contains `command_id`, `action`, `status` and `filled:false`. It acknowledges a durable request, not quote execution. Poll the command route for acceptance/application/rejection and trial detail for the independent `operator_flatten` completion state. The capture/execution process and qualified fresh quotes remain necessary for an ordinary simulated exit; expired positions retain official-settlement handling.

Real orders, client owner overrides, unknown fields, negative/boolean revisions and blank retry keys are rejected. A fresh `START` requires an owned, exact, non-fixture draft in CREATED state. Read validation conflicts and mutation conflicts use sanitized 409 messages; internal exception details do not enter the response. HTTP command acceptance is separate from worker-side capture admission and from an actual paper fill.

## Feed observations and financial readback

The feed endpoint watches the saved held/pending basket and, when present, the validated pinned preparation's candidate keys. It never falls back to an unrestricted latest quote when no scoped keys are known. `scoped_keys` describes this inspection scope, not a claim about currently acknowledged provider subscriptions. Updates on another index cannot refresh the scoped last-update timestamp.

`RECEIVING` means a scoped `WS_UPDATE` is at most two seconds old, in the latest observed connection generation, with a valid global runtime lease. The two-second observation window does not change the execution engine's provisional quote-age rule. Initial snapshots do not count as forward updates. `STALE`, `WAITING`, `UNKNOWN_SCOPE`, `INTERRUPTED`, `RECOVERING`, `CLOCK_INVALID` and `ENDED` remain distinct. The latest stream-wide gap applies to the scoped session; a gap beyond its saved cursor cannot look recovered merely because new prices have arrived. The runtime lease field is global liveness evidence, not proof that this basket has qualified. `execution_qualification_evaluated=false` is explicit. Market hours and complete quote/depth eligibility still belong to the strategy/execution checks.

The report endpoint reads the validated execution checkpoint and compares complete evidence multisets to persisted fills, ledger, positions and official settlements in the same read-only snapshot. It checks identities, amounts, fee rows, leg quantities/sides/prices and quote-source references. Duplicate rows and compensating amount changes cannot hide behind an equal ledger total. Numeric comparison tolerates PostgreSQL's decimal scale without rounding financial values. Settlement readback checks the saved publication body/hash, index/expiry/fixture identity and its result; it returns separate intrinsic cash flows and official source references without creating quote-exit fills.

Cash must reconcile to starting capital plus closed net results plus the cash flow of a still-held entry. For example, an open credit entry with ₹750 cash flow raises a ₹500,000 account's cash to ₹500,750 while realized profit and realized fees remain zero. Closing or settling books the round-trip fees once. Open debit hedge cash has the opposite sign. `held_entry_cash` is separate from `realized_net`; `equity` and `unrealized_net` remain null because this endpoint does not compute a current market valuation. Amounts are JSON decimal strings.

The response distinguishes quote-closed trade count from official settlement count. It includes per-leg fills, position links, settlement publications/results and ledger rows so the frontend can inspect provenance. Each evidence section is bounded to 10,000 rows; excess or inconsistent evidence returns a sanitized 409 rather than a partial report. An execution-enabled session without a funded account or any effects returns `NOT_STARTED` and `cash=null`; missing account evidence for a pending or executed operation is rejected. A session without expanded execution configuration returns 409. These are current account snapshots, not historical daily/weekly performance reports.

## Setup discovery and preflight inspection

Setup discovery reads the exact server runtime registry. It reports registered NIFTY Model 5, Model 6 and monthly-hedge code/policy/artifact identities and their permitted configurations. Model 6 `6B` and Model 5 comparison configurations retain their shadow-only constraints. Controlled Model 2/4 and scaled-index implementations are not relabelled as registered production adapters. The catalogue also shows their affected D01–D06 decisions. It does not invent a configuration for an unregistered adapter or silently select among multiple executable versions. `public_start_supported=true` now identifies the three registered NIFTY model routes; it does not certify a selected draft, live connection or basket. Unregistered model/index routes retain false.

Preparation discovery returns at most three validated summaries, one per index. Selection is owner-scoped and excludes revisions whose preparation timestamp is later than the database clock. A requested date selects records to inspect; it does not override the server's current time. An explicit future preparation may be inspected through preflight but receives `PREPARATION_NOT_YET_AVAILABLE`. Foreign and missing preparation IDs both return 404.

Preflight accepts only `preparation_id`, `model`, `configuration`, `expiry` and `shadow`. Owner is derived from authentication and index from the validated preparation. It checks source hash/calendar identity, current IST date, preparation capacity blockers, listed/monthly expiry classification, configuration and shadow constraints, feature gate, runtime lease, scheduled entry/skip/windows and existing/unresolved strategy scope. Schedules come from the sourced calendar, including retries and special-session skip reasons; no weekday or monthly classification is inferred. `next_entry_at` identifies the next future scheduled entry/retry, not a guaranteed fill or complete strategy-status schedule.

Cycle conflicts follow the existing primary/shadow uniqueness boundary. Unresolved checks share the same repository scope helper used by the runtime: owner/model/index/shadow, plus configuration for shadows. Read-only preflight does not reserve a cycle or provide a concurrency guarantee for a later creation request. Current preparation date does not itself imply sufficient data or executable option books.

For example:

```http
POST /api/v1/option-trials/preflight
Cookie: stockbot_session=<existing-local-session>
Origin: http://localhost:5173
Content-Type: application/json

{"preparation_id":"<owned-preparation-uuid>","model":"MODEL6","configuration":"6A","expiry":"<listed-expiry-date>","shadow":false}
```

Preflight is a 200 inspection result even when blockers exist; invalid input, ownership and corrupted preparation errors retain 422/404/409 respectively. POST retains the existing cookie-origin and command-rate restrictions but does not mutate state. Its feature flag and lease failures appear as blockers so they can be inspected while disabled. It explicitly returns `can_create=false`, `can_start=false` and `execution_qualification_evaluated=false`: this limited selection request does not include the version and approved policies required for actual draft creation. `DRAFT_VERSION_AND_APPROVED_POLICIES_REQUIRED` identifies that missing input. `CAPTURE_TIME_ADMISSION_REQUIRED` identifies the separate worker check against a bound draft and committed capture. This selection-only endpoint does not authorize a start. Actual basket/quote/depth qualification remains executor work.

## Exact parameter versions and session drafts

Version creation takes a name and strict `parameters` containing model, index, configuration and shadow designation. Only configurations accepted by the exact current registry adapter are permitted; controlled Model 2/4 hypotheses, scaled unregistered adapters and shadow-only primary selections remain unavailable. Server code supplies schema, adapter, policy and artifact hashes. The stored creator context binds owner and the parameter hash. Archived, foreign, changed-parameter or stale-code versions cannot define a new draft. The new `option_paper_<model>` catalog records stay inactive; allocating metadata does not activate trading.

```http
POST /api/v1/option-trials/versions
Cookie: stockbot_session=<existing-local-session>
Origin: http://localhost:5173
Idempotency-Key: <unique-version-key>
Content-Type: application/json

{"name":"NIFTY Model 6A","parameters":{"model":"MODEL6","index":"NIFTY","configuration":"6A","shadow":false}}
```

Draft creation requires `algorithm_version_id`, `preparation_id`, `expiry`, `feature_policy_id`, `calendar_policy_id`, `instrument_manifest_id`, `paper_policy_id` and decimal `starting_capital` (pretend funds). Owner and primary/shadow mode come from the authenticated version, not a second client override. Creation checks owned exact version/preparation, listed expiry/monthly classification, preparation hash/capacity/availability and the existing real-policy approval evidence. It does not fabricate, approve or transfer policy records. If those reviewed policy records do not exist, creation returns 409.

The feature policy must pin `strategy_policy_hash`; the calendar policy body must match the sourced preparation calendar; manifest membership must exactly match its snapshots. The paper policy must use `stockbot.option-paper.v1` and the currently provisional 30,000 ms quote age. Fixture policies and future/missing approval evidence are rejected. This does not settle the pending feed measurement/acceptance of that provisional age. Capital is exact and positive, including separate shadow simulation capital; no real capital or new strategy risk limit is introduced.

The saved trial pins the exact binding, policies, sourced contracts and preparation. Its initial checkpoint is bound to the saved parameter version and has no capture stream, cursor, entry or fill. The response reports `state=CREATED`, `started=false` and `fixture_only=false`: it is a draft intended for a future qualified real-feed paper capture, not a completed real-feed trial. Shadow drafts keep core SHADOW capital fields empty and retain their separate simulated account settings in the expanded definition. Counts remain unaccepted (`counted_trial=false`).

Both creation operations require the existing mutation feature gate, cookie-origin check, command rate limit and `Idempotency-Key`. Durable creation receipts use owner plus operation-specific key scope; identical retries return the original creation response, and changed bodies conflict. A later read should be used for current lifecycle state. Version allocation locks its catalog row before allocating a number. Trial binding and receipt persist in the same transaction; the existing primary/shadow cycle uniqueness rejects duplicate drafts and rolls back partial creation. No new table or migration was added.

The public command body now accepts START after static draft checks. It does not bypass capture-time admission, source/feed qualification or the remaining Phase 8/9 acceptance. The original fixture paths remain separate and cannot be started through this new public real-feed draft route.

## Authenticated start and capture admission

A new START key requires a fresh CREATED checkpoint, an owned exact version, matching approved policy snapshots and matching paper/shadow account settings. Existing key retries retain the command identity after application or rejection instead of trying to start a running session again. Cookie-origin, feature-gate, rate-limit and revision checks remain in force. The response is 202/PENDING with `filled=false`; it does not claim a connected feed or entry.

```http
POST /api/v1/option-trials/<draft-uuid>/commands
Cookie: stockbot_session=<existing-local-session>
Origin: http://localhost:5173
Idempotency-Key: <unique-start-key>
Content-Type: application/json

{"action":"START","expected_revision":<draft-revision>,"reason":"Begin paper capture"}
```

The normal worker consumes the durable command through its existing committed operator barrier. Admission checks the actual stream epoch, decoder and normal-mode config/metadata hashes, non-fixture provenance, stream lifetime and database clock. It revalidates the parameter version, approval/policy body hashes, manifest and draft binding at the barrier cut. Version, trial and policy records must already be available at that cut. A version archived after HTTP acceptance can therefore produce a durable rejection rather than starting with stale code.

A flat start/resume additionally requires a causal current-day preparation for the same owner/index/profile, no preparation blockers, an eligible sourced entry session, an unexpired entry/retry window and unchanged entry/expiry calendar semantics. Model 5 v0.2 requires imported official non-fixture close history; its actual opening reference is still obtained through the existing committed provider-bar path. No future opening, fabricated quote or scaled-policy hypothesis is substituted. Existing owner/model/index/shadow capacity and unresolved-position checks remain at command application.

Successful application advances both lifecycle and checkpoint to the command cut and records `stockbot.option-capture-admission.v1`, preparation identity/hash, capture/sequence and an admission-code fingerprint. `quote_qualification=DEFERRED_TO_EXECUTOR` is explicit. RUNNING describes the strategy/capture lifecycle, not a qualified basket; `/feed`, decisions and fills remain separate evidence. The still-empty account can correctly report `NOT_STARTED` until an execution account is staged. Freshness/depth, protective legs, one-lot quantities and the continuous one-second/adverse-price checks are unchanged.

Command readback now includes its durable `result`: APPLIED admission details or a fixed rejection reason. Restart of real-feed expanded sessions also validates normal capture identity. Held-position resume preserves the exit/settlement path after entry expiry, with reconciliation and recovery checks; it does not require a fresh entry window. Independent operator flatten remains available while the strategy is paused. Real orders and counted-trial acceptance remain outside this implementation run.

## Period reports and daily CSV · 26 November continuation

The following owner-scoped, authenticated, read-only routes extend the current-account report. They use the same repeatable-read snapshot and preserve the fixture, shadow, model, index and configuration labels. Reports reconcile the entire current account against saved fills, positions, ledger and official settlement evidence before selecting activity for a period. A matching partial range cannot hide a corrupt account elsewhere.

| Route under `/api/v1/option-trials/{trial_id}` | Parameters | Result |
| --- | --- | --- |
| `/report/period` | `from_day`, `to_day`, optional `group_by=DAY` or `ISO_WEEK` | Inclusive IST date range, at most 366 days; zero-activity days included |
| `/report/expiry` | Optional `group_by` | Known entry/closing/application dates plus the bound expiry, through the current checkpoint; same 366-day bound |
| `/audit.csv` | `day`, optional `max_rows` | Complete UTF-8 daily audit, at most 50,000 rows and 32 MiB |

Example suffixes for an existing owned session:

```text
/report/period?from_day=2026-11-30&to_day=2026-12-02&group_by=DAY
/report/period?from_day=2026-11-30&to_day=2026-12-06&group_by=ISO_WEEK
/report/expiry?group_by=DAY
/audit.csv?day=2026-12-01
```

`cash_flow` records entry cash on the fill day and closing cash less fees on the quote-exit or official-application day. `entry_cash_flow` identifies the entry component. Realized gross, fees and net are attributed only when a quote exit closes or verified official settlement is applied. An overnight entry credit or held hedge debit therefore has cash activity without realized profit. Delayed official settlement belongs to its application day, with the original expiry and official source evidence retained. It does not become a quote exit. Decimal values serialize as strings without forcing a cosmetic decimal scale.

Daily buckets use IST midnight boundaries; ISO weeks start on Monday with explicitly clipped first/last included dates. Closed results include entry and realization timestamps, cash, fees, source sequences and official evidence where applicable. `current_position_status` describes the current checkpoint, even for a past reporting range. This is activity attribution from the current reconciled checkpoint, not reconstruction of historical opening/closing account balances or equity. An expiry-cycle response does not imply a still-held or unresolved position is completed. No combined primary/shadow or Model 6/hedge totals are inferred.

HTTP and CLI exports now share the bounded SQL reader. Daily audit rows include applied/rejected lifecycle commands alongside existing operator alerts, decisions, fills, settlement and ledger records; committed command evidence retains the actor, request and barrier time. Pending commands are not fabricated as applied events. The existing column schema, formula escaping and per-row scope/content hashes remain unchanged. HTTP completes the export in a temporary spool before returning any CSV bytes; row/byte-limit failure returns a sanitized JSON error rather than a partial download. Success provides `Content-Disposition`, `X-Export-Rows`, `X-Content-SHA256` for the exact downloaded bytes and `Cache-Control: no-store`. These response headers are exposed for the frontend. SQL/export failures cannot return partial CSV; persistence/retention operation remains a separate acceptance item.

## Status, selected comparisons and handoff · 26 November continuation

`GET /{trial_id}/status` combines detail, scoped feed observations, the latest decision bounded by the evaluated cursor, and schedules in one read-only snapshot. Decision order is source sequence then ordinal, not insertion wall time; source availability time is retained. A session with no decisions returns null. A healthy or newer provider update does not turn an older decision into a fresh one.

Schedule actions come from the pinned policy calendar and its hash, scoped to this model/expiry. Holiday-shifted prior sessions, special-session skips and monthly hedge boundaries use the existing calendar rules. `next_calendar_action_at` is descriptive, independently of lifecycle/quote qualification; entries are excluded while holding, and completed cycles have no next action. Missing controlled calendar evidence reports UNAVAILABLE rather than guessed dates. Known activation/recheck, entry/retry/input deadlines, exit alerts and settlement-eligibility timers retain separate overdue/lifecycle-enabled flags. An exit alert is not a deadline. Paused held positions retain settlement eligibility. No strategy or scheduler behavior was changed.

`POST /reports/compare` accepts 2–8 unique owned trial UUIDs, an inclusive IST period and daily/ISO-week grouping. Cookie POST origin checks remain in force even though comparison is read-only. Every selected owner boundary resolves before financial reads. Each complete account reconciles before attribution. Mixed indices or fixture/non-fixture results are rejected rather than inferring a cross-index hedge. Individual items retain scope, checkpoint, current position status, initialization and period totals/buckets. Primary totals exclude shadows; shadow results remain individually inspectable.

Model 6 without-hedge totals include selected primary Model 6 sessions. With-hedge totals add selected primary hedge sessions once across the period, with an explicit unique-hedge count; absence returns null rather than fabricating a hedge. These are selected-period descriptive totals, not allocations of one monthly hedge to every weekly cycle. Current primary open exposure retains gross buy/sell and net contract units plus contributing trial IDs by instrument identity; shadows and closed positions are excluded. Offsetting net units do not hide gross holdings. It does not compute equity, mark-to-market, margin, theoretical portfolio loss or a new risk cap. Historical status is explicitly NOT_EVALUATED_NO_MATCHED_BASELINE.

The [expanded frontend handoff](../expanded-paper-frontend-handoff.md) now gives the current base revision/working-tree requirement, exact contract checksum, startup/settings/migration instructions without secrets, a single disposable-PostgreSQL verification command, version/draft/start examples, setup/approval prerequisites, polling/error handling, period/comparison/CSV semantics and chart/data limits. It permits integration of the implemented NIFTY slice while acceptance remains pending. Neither startup commands nor migrations were executed as part of writing the handoff; no frontend was changed.

## Measurement and exact-version trial assessment · final implementation

The final Phase 9 reporting support is implemented and verified through the [Phase 10 gate](phase-10.md). The measurement endpoint reads scoped committed journal rows across retained session captures, bounded at 50,000 inputs and 1,000 keys, with inclusive IST range validation and the evaluated cursor as its upper evidence bound. It reports only observed forward book updates, days/minutes, gaps, spreads and quantities. Snapshots and unrelated updates cannot inflate forward counts. Connection/gap/stale-field boundaries prevent misleading spread reconstruction. Missing minutes remain unobserved rather than assumed covered. Diagnostics do not approve quote age or certify a continuously qualified basket.

The assessment endpoint accepts 1–100 distinct owned sessions from one exact parameter version, model/index/configuration/shadow/code/policy/artifact/fixture scope. Every account is reconciled before assessment. One observed strategy cycle contributes one entry signal even when data fails before basket creation; retries do not add signals. First-qualification/fill and quote-exit delays are separate, pending exits remain in the denominator, and official settlement remains distinct. Sample, fill-rate, credit, exit-cost, timing and mean P&L checks use exact decimal arithmetic and explicit PENDING/NOT_APPLICABLE states.

Aligned historical inputs require position identity, entry date, expiry, contract-side/quantity basket hash, strategy policy hash, aligned baseline version, completed-candle timing declaration and source reference/hash. Scaled-index exit-cost comparison additionally requires matched spot. Missing, mismatched and unused historical rows are returned explicitly, alongside the expected match keys. Supplied source identities remain client-declared and are not independently verified by a read-only POST. No old historical result is overwritten. A matching controlled numerical result cannot become a counted live trial; actual measured policy, approved data/feed and qualifying real trades remain acceptance inputs. No profitability pass criterion was introduced.

Model 4 primary/held-to-settlement shadow comparison support remains available through individual comparison items, with actual stop/counterpart evidence blocked by D01/D04. No hypothetical trade is fabricated. The separate expanded contract now has twenty paths.

## Verification and remaining work

Local cases cover authentication before database access, missing/foreign trial non-disclosure, cookie origin, mutation feature gate, command rate limit, command schema restrictions, sanitized conflicts and rollback, cross-family retry-key rejection, settlement/unresolved status, skip/retry and pending-exit separation. A separate contract test verifies the published expanded schema and frozen public document.

Seven PostgreSQL HTTP scenarios are written: the original three cover actual owner isolation/filtering/pagination, durable lifecycle-command retries/conflicts/readback, and paper-flatten queue/detail/audit/decision pagination. Four new cases cover credit/debit held-account reports, unrelated-index feed updates, cash mismatch rejection and official settlement reports for Model 6/monthly hedge. These require the disposable PostgreSQL test environment; mocked HTTP and pure projection tests do not establish SQL or concurrency acceptance. The existing `scripts/check_model2_postgres.sh` discovers them.

Final consolidated engineering gate: **1,402 passed, zero failures, zero skips** against PostgreSQL 17.11, after a separate local run of 1,304 passed/98 database skips. All ten local and PostgreSQL scenario groups passed. The historical synthetic/authenticated lifecycle checks and migrations passed. Ruff check/format passed across 92 option/verifier files, Mypy across six modules, source remained unchanged during verification, and frozen specification/nine source/50 historical fingerprints match. The isolated verification database was removed without altering the application database. See the [Phase 10 record](phase-10.md) and [verification packet](phase-10/verification.json).

Remaining Phase 9 acceptance and dependent evidence:

- PostgreSQL admission/restart/financial/API scenarios have passed. Actual authorized source/feed acceptance and D01–D06 remain distinct, with exact version/policy restrictions preserved.
- Collect actual decision-window measurements and review the counted policy; supply independently verified aligned historical baselines. Report implementations now expose missing evidence explicitly.
- Model 4 stop-versus-settlement comparison when its pending trading decisions permit it; retain D01/D04 isolation.
- Exercise the published handoff with the subsequent frontend. Database status/comparison/period/export and admission/restart scenarios have passed; they do not establish the actual frontend journey.

Phase 8 database scenarios now pass; sustained full-runtime load and operational acceptance remain open. Actual exchange/source/feed/BSE evidence is separate from local implementation. Continue independent engineering without guessing trading decisions or treating skipped tests as acceptance.
