# Expanded paper backend — frontend handoff

## Contract 1.2.0 — partner decisions D01–D06 resolved, 5 December 2026

The partner answered D01–D06 on 5 December 2026 ([decision record](../../docs/partner-review/2026-12-05-expanded-paper-decisions-D01-D06.md)). Contract changes are additive; `info.version` moves to 1.2.0 and the response version is unchanged.

- `GET /catalogue`: every `pending_decisions` row is now `status: "RESOLVED"` with new fields `resolved_on` (`2026-12-05`) and `record` (path of the decision record).
- `GET /setups`: `pending_decisions` is `[]` everywhere. Preflight no longer emits `D0x_UNRESOLVED`; those codes stay in the catalogue only so older sessions read correctly.
- Sensex and Bank Nifty preflight now always includes `SCALED_REAL_FEED_ADMISSION_PENDING_ACCESS_AND_DATA`: BSE access and data checks are still outstanding, which is not a partner decision. Their adapters remain unregistered for real feed.
- New reason codes (all in the catalogue): `STRIKE_SUB`, `OVERLAP_M2`, `R_DEFAULT`, `STOP_SHADOW_BIDASK`, `VIX_GAP`, `SKIP_MARGIN`, `MAXLOSS_OVER`, `WOULD_PAUSE_DAILY`, `WOULD_PAUSE_MONTHLY`, `WOULD_PAUSE_STREAK`, `WAITING_FOR_DAILY_RATIO`, `WAITING_FOR_PRIOR_CYCLE_RESULT`, `SCALED_MODEL2_ENTRY_SELECTED`, `SCALED_MODEL4_ENTRY_SELECTED`. `WOULD_PAUSE_*` and `MAXLOSS_OVER` are logged-only flags (no trade was blocked); show them as warnings, not skips. `STOP_SHADOW_BIDASK` is a shadow measurement, never an exit.
- `EntryAcceptance` (inside basket requests) gains optional `margin_multiple` and `maximum_margin_inr`.
- `GET /{id}/report` gains optional `open_margin`: owner-wide total margin of open simulated positions on the checkpoint day, by basis (`ASSUMED` or provider), with per-position rows (`RECORDED`, `DERIVED` or `MISSING` source). `audit.csv` ends with an `open_margin_total` row plus one `open_margin_position` row per open position (D06).
- `LOSS_STREAK_RESUMED` is an operator alert raised once when trading resumes after a loss-streak pause (D05). Model 5 on NIFTY also has a partner version now.
- The assessment request's baseline rows accept an optional `maximum_loss_inr`. For partner policies the baseline is replayed through the same loss limits and pauses (Section 18), and paused cycles that paper also skipped count as matched (`baseline_pauses` in the result).
- NIFTY setups for Models 2, 4, 6 and the monthly hedge now report the partner policy versions (suffix `-partner-2026-12-05`). Older versions stay registered so saved sessions replay unchanged.

## Contract 1.1.0 additions — 5 December 2026

These close the gaps the frontend agent recorded in `stockBOT-frontend/docs/expanded-paper-contract-gaps.md`. All changes are additive: existing fields keep their names and meaning, the response version stays `stockbot.expanded-paper-api.v1`, and the contract `info.version` moves from 1.0.0 to 1.1.0.

| Gap | What changed |
| --- | --- |
| 1. Policy IDs could not be discovered | `POST /preflight` now returns `policy_candidates`: approved, non-fixture FEATURE / CALENDAR / INSTRUMENT_MANIFEST / PAPER policies that pass the same checks draft creation applies, newest approval first. `selection` holds the four draft field values when exactly one candidate exists per kind; otherwise it is null and the operator chooses from the lists. Draft creation still revalidates. |
| 2. Preflight never said ready | `POST /preflight` now returns `readiness`: `eligible`, `blocking` (every blocker that can be checked now, plus `NO_APPROVED_<KIND>_POLICY` when a kind has no candidate) and `deferred_to_start` (checks that can only run at capture-time admission). `can_create`/`can_start` remain always false and are marked deprecated. `eligible` is not a start authorization; START is revalidated at the capture barrier. (Since 1.2.0 no D01–D06 blocker is emitted.) |
| 3. Open-object payloads | Typed schemas: preparation items (`OptionPreparationSummary`), decision rows (`OptionDecision`, now with `available_at`), audit events (`OptionAuditEvent`; `payload` remains event-specific), report `fills`/`positions`/`ledger`/`settlements` (`OptionFillRecord` etc.), `measurement` (`OptionMeasurement`) and `assessment` (`OptionAssessment`). Record schemas allow extra fields so future columns do not break clients. Measurement distribution values (gap, spread, quantity) are now decimal strings like every other amount. |
| 4. No reason-code catalogue | `GET /catalogue` lists reason codes with a category and a one-line summary. It is descriptive only: show any unknown code verbatim. |
| 5. No replay marker | Every trial summary now carries `provenance`: `SYNTHETIC` (controlled fixture) or `REAL_FEED` (bound to provider capture). Replays are read-only diagnostics and are never saved as sessions, so `REPLAY` cannot occur in this API. |
| 6. No candle history | `GET /{id}/candles?from_day=YYYY-MM-DD&to_day=YYYY-MM-DD&series=SPOT` (or `VIX`) returns committed provider-completed index bars for the session's prepared spot or VIX key, latest revision per bar start, through the evaluated cursor. Ranges are at most 31 days and 5,000 rows (`truncated` flags the cap). `instrument_key` is null and `items` empty when the session has no market preparation. Bars without full OHLC are counted in `incomplete_bars_skipped`, never invented. |
| 7. Pending decisions were bare IDs | `GET /catalogue` returns `pending_decisions` with title, what each blocks, and status (all six `RESOLVED` since contract 1.2.0). `/setups` returns the bare IDs, now empty. |
| 8. Frontend pinned contract | Frontend-side: re-pin `contracts/paper-trial/expanded-api-v1.json` and regenerate types. The legacy 0.1.3/0.2.0 contract is unchanged. |
| 9. No seed path for open-position sessions | Not added. Holding states are exercised by the backend's PostgreSQL fixtures; a production seed path would bypass the approval/admission rules. Keep fixture-based frontend tests for those states. |

**Verification, 5 December 2026.** `python -m scripts.verify_expanded_paper` with a disposable Docker PostgreSQL: lint, format, Mypy and the local suite passed (1,314 passed, 100 database-only skips); the database run had **1,408 passed and 6 failed**, so the packet reads FAILED. The 6 failures are a pre-existing date dependency, not this change: they create drafts or run real START admission for the fixture expiry of 1 December 2026, which production code now correctly rejects as expired. The committed code `7777846` fails the same tests today. Another 38 fixtures failed for the same reason because a test helper stamped START with the real clock; the helpers now use a clock clamped to 20 November 2026, a test-only change. Making the remaining 6 durable needs the controlled preparation fixture regenerated relative to the current date.


26 November 2026. Integrate against the current `stockBOT-backend` working tree at `/Users/deepakprakash/Documents/StockBOT/stockBOT-backend`, based on commit `25ba7d658730eafc8d8595e60982431c68989cf0`. That commit alone does not contain the uncommitted/untracked implementation. Preserve this working tree. The frontend remains the separate `stockBOT-frontend` checkout; this work did not modify it.

Use [expanded-api-v1.json](../contracts/paper-trial/expanded-api-v1.json) and its [checksum](../contracts/paper-trial/expanded-api-v1.sha256), rather than replacing the historical Model 2 contract. Current contract SHA-256: `f0e3b6918a8dd852ba9dc03023c53b37e4199e89c270c23ea9d291b1336873c4` (contract version 1.2.0, 5 December 2026; see [1.2.0](#contract-120--partner-decisions-d01d06-resolved-5-december-2026) and [1.1.0 additions](#contract-110-additions--5-december-2026)). Response version: `stockbot.expanded-paper-api.v1`. The running `/openapi.json` includes both API families. There are 22 expanded paths. [Phase 9](paper-trial/phase-9.md) records semantics and remaining acceptance work.

## Local startup

Prerequisites: installed backend `.venv`, the existing private `.env` settings, reachable PostgreSQL and Redis, and an operator-provisioned Upstox token file for normal capture. API and runtime must use the same database. Keep existing secrets on the server. No token, local access key or provider credential belongs in frontend configuration or responses.

From the backend directory, the API terminal uses:

```bash
export AUTHENTICATION_REQUIRED=true
export LIVE_DATA_ENABLED=true LIVE_TRIALS_ENABLED=true LIVE_PAPER_ENABLED=true
rtk proxy .venv/bin/alembic upgrade head
rtk proxy .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

In a second terminal, use the same environment/database and run the persistent capture/evaluation supervisor:

```bash
export AUTHENTICATION_REQUIRED=true
export LIVE_DATA_ENABLED=true LIVE_TRIALS_ENABLED=true LIVE_PAPER_ENABLED=true
rtk proxy .venv/bin/python -m app.cli.supervise_live_runtime
```

These are startup instructions, not commands executed during this handoff. Migrations and actual startup still require database acceptance. `DATABASE_URL`, `REALTIME_REDIS_URL`, `STOCKBOT_LOCAL_ACCESS_KEY`, `UPSTOX_TOKEN_FILE` and `CORS_ORIGINS` come from the existing local configuration. The usual development origin is `http://localhost:5173`; use `localhost` consistently for the browser API URL. `MODEL2_ENABLED` is the separate historical Model 2 feature gate; do not infer expanded registrations from it.

For the single disposable-database verification entry point:

```bash
rtk proxy .venv/bin/python -m scripts.verify_expanded_paper
```

This command verifies frozen fingerprints, static/format checks, the full local suite and the named scenario matrix, then runs disposable PostgreSQL migrations, historical lifecycle checks and the complete regression. The final agent-run gate passed using an isolated loopback PostgreSQL 17.11 database: **1,402 passed, zero failed, zero skipped**, with all ten local/database groups verified. A separate local pass reported 1,304 passed and 98 skipped; those 98 database cases subsequently executed successfully. Ruff check/format passed over 92 files and Mypy over six modules. The packet at `docs/paper-trial/phase-10/verification.json` now reports ENGINEERING_VERIFIED and exit 0.

The agent reached the local PostgreSQL service independently of Docker control, created a fresh empty `stockbot_verify_<uuid>` database, ran the same script with the guarded `STOCKBOT_PHASE10_ISOLATED_DATABASE_URL` override, then removed that database. The override rejects application/remote/query-overridden URLs and nonempty public schemas. The normal command still uses Docker by default. Credentials are not included in the packet. The application database was untouched. No additional user rerun is required for this result. Actual deployment, provider trial and frontend journey remain separate acceptance work.

## Authentication and setup

Use the existing `POST /api/v1/auth/session` login flow and HttpOnly `stockbot_session` cookie. Browser fetches need `credentials: "include"`. Every cookie-authenticated POST, including read-only preflight/comparison, must carry the trusted browser origin. Mutations also retain the existing feature/rate gates. Never send an owner override.

The production runtime registry currently exposes NIFTY Model 5, Model 6 and the independent monthly hedge. Models 2/4 in this expanded lane and scaled-index implementations remain controlled or blocked; discover availability through `/setups`. Existing historical Model 2 remains a separate journey.

| Step | Request under `/api/v1/option-trials` | Frontend behavior |
| --- | --- | --- |
| Discover code/configurations | `GET /setups?index=NIFTY` | Honor registration, configuration, shadow requirements and pending decisions |
| Discover prepared market data | `GET /preparations?day=YYYY-MM-DD` | Empty means an operator must prepare market inputs |
| Inspect selection | `POST /preflight` | Show blockers; this read-only inspection does not reserve or authorize a start |
| Allocate exact version | `POST /versions` | Persist returned version UUID with the selected configuration |
| Read exact version | `GET /versions/{version_id}` | A stale code/policy/artifact identity produces a conflict |
| Create approved-policy draft | `POST /` | Save `trial_id`, revision and immutable identity; state is CREATED |
| Request start | `POST /{trial_id}/commands` | Save command ID; 202/PENDING is an acknowledgment |
| Read application | `GET /{trial_id}/commands/{command_id}` | Wait for APPLIED or REJECTED and display fixed result/reason |

Provider preparation is an operator/backend task. Its existing command is `python -m app.cli.prepare_option_market prepare` with required `--owner`, `--index`, `--spot-key`, `--vix-key`, `--tick-factor` and `--tick-reference`; use reviewed identifiers and source references. This command captures market inputs and never starts a strategy. Approved FEATURE, CALENDAR, INSTRUMENT_MANIFEST and PAPER policy UUIDs must already exist and match the exact draft/preparation. The frontend cannot create approval evidence or substitute fixture policies. No approved setup is fabricated merely to make a button available.

Example version request body, using a configuration actually returned by setup discovery:

```json
{"name":"NIFTY Model 6 6A","parameters":{"model":"MODEL6","index":"NIFTY","configuration":"6A","shadow":false}}
```

Version creation and draft creation require distinct nonblank `Idempotency-Key` values. A draft body is:

```json
{
  "algorithm_version_id":"<owned-version-uuid>",
  "preparation_id":"<owned-preparation-uuid>",
  "expiry":"YYYY-MM-DD",
  "feature_policy_id":"<approved-feature-uuid>",
  "calendar_policy_id":"<approved-calendar-uuid>",
  "instrument_manifest_id":"<approved-manifest-uuid>",
  "paper_policy_id":"<approved-paper-uuid>",
  "starting_capital":"500000"
}
```

For `POST /{trial_id}/commands`, use the current revision and a new command key:

```json
{"action":"START","expected_revision":1,"reason":"Begin paper capture"}
```

Other supported actions are PAUSE, RESUME, STOP and FLATTEN. Preserve the original key and full body on network retries. Refresh a conflicting revision before forming a new action. FLATTEN queues an independent paper close and can operate while paused; execution completion is separate from command receipt. START/RESUME are revalidated at the committed capture barrier. APPLIED/RUNNING does not imply fresh quotes or a filled basket.

## Status panel, chart and readback

| Request | Use |
| --- | --- |
| `GET /` with model/index/shadow/expiry filters | Restore saved owned sessions; follow UUID pagination |
| `GET /{id}/status` | One read-only snapshot containing detail, scoped feed status, latest saved decision and schedule |
| `GET /{id}` | Full validated binding, position, pending basket, retry/deadline and operator state |
| `GET /{id}/decisions` | Decision history; pass both sequence and ordinal cursor values |
| `GET /{id}/events` | Audits and durable in-app alerts; follow event-sequence cursor |
| `GET /{id}/feed` | Scoped connection/update evidence, separate from executable basket qualification |
| `GET /{id}/report` | Reconciled cash, realized results, individual fills, positions and official settlement evidence |

Poll status while the screen is active; 1–2 seconds is a frontend refresh choice, not an execution clock. Keep the last good response visible when a request fails, label it stale and avoid overlapping polls. Closing the page does not stop the supervisor. Dates/times are ISO 8601; display schedule times in IST. Monetary amounts are decimal strings: use decimal arithmetic or format for display without binary-float accounting.

Execution status distinguishes WAITING, ENTRY_PENDING, OPEN, EXIT_PENDING, AWAITING_SETTLEMENT, UNRESOLVED, SKIPPED and CLOSED. Lifecycle PAUSED/STOPPED is independent of an open/unresolved holding. `latest_decision` is null before a saved decision and includes the input availability time and journal sequence/ordinal. It is bounded by the trial's evaluated cursor. Feed health can advance beyond an older decision; show those timestamps separately.

Schedule `actions` come from the immutable pinned calendar, including skip reasons and sourced holiday/special-session behavior. `next_calendar_action_at` is a descriptive calendar action, independent of lifecycle/quote eligibility. It excludes another entry while holding and completed cycles. It can be null without implying an error. `timers` identify activation, recheck, entry/retry/input deadlines, exit alert and settlement eligibility where known; `overdue` and `lifecycle_enabled` are separate. An exit alert is not an exit deadline. Paused holdings retain settlement eligibility. Missing controlled calendars return UNAVAILABLE rather than guessed dates. A current preparation and actual capture-time checks still govern execution.

Use `GET /{id}/candles` (contract 1.1.0) for committed index candles; do not synthesize price candles from decision timestamps or use a server token in browser requests. The status panel, decisions, trades and reports can integrate independently of chart work.

Label the screen **Provisional paper simulation** and retain fixture/shadow labels. `counted_trial=false` remains explicit. Feed RECEIVING is a scoped transport observation, not execution approval. Use a neutral empty state for no prepared setup or no trade; do not imply a missed entry is an application fault.

## Reports, comparison and CSV

Use `/report/period?from_day=YYYY-MM-DD&to_day=YYYY-MM-DD&group_by=DAY` or `ISO_WEEK`, and `/report/expiry` for the known expiry cycle through the current checkpoint. Ranges are inclusive IST dates, at most 366 days. Cash movement and entry cash are separate from realized profit. Quote exits realize on closing fill; official settlement realizes on application, possibly after expiry. Current position/exposure does not reconstruct historical opening or closing equity. Fees are booked once on closure/settlement. Open equity and unrealized P&L remain null.

`POST /reports/compare` is a read-only cookie-authenticated POST with trusted Origin. Example:

```json
{"trial_ids":["<owned-model6-uuid>","<owned-hedge-uuid>"],"from_day":"YYYY-MM-DD","to_day":"YYYY-MM-DD","group_by":"DAY"}
```

Select 2–8 distinct owned trials from one index and one fixture/non-fixture provenance class. Every account reconciles before a result is returned. Items retain individual primary/shadow scope, code binding through trial identity, checkpoint and period buckets. Primary totals exclude all shadows. Model 6 with-hedge totals add selected primary hedges once across the selected period; do not add those totals to primary totals again. No hedge is automatically allocated repeatedly to weekly cycles. An absent selected hedge returns null for the with-hedge comparison. Results are descriptive selected-period totals, not a source-matched acceptance verdict. `historical_comparison_status` explicitly reports NOT_EVALUATED_NO_MATCHED_BASELINE.

`primary_open_exposure` shows current held contract quantities by index/key/expiry/type/strike, including gross buy/sell quantities, net units and contributing trial IDs. It excludes shadows and closed positions. Offsetting legs can have zero net units while gross quantities remain visible. It is not marked portfolio value, margin, maximum loss or a new risk limit.

Download `/audit.csv?day=YYYY-MM-DD` with cookie credentials. Use the returned attachment filename and expose the response as a browser download. On success, inspect `X-Export-Rows` and `X-Content-SHA256`; the latter hashes exact downloaded bytes. The backend completes a bounded 50,000-row/32-MiB export before returning CSV. Failures return JSON, so check status/content type before saving a file. Exports retain per-row scope/provenance/content hashes and include command actors, decisions, fills, official settlements and ledger evidence. HTTP delivery does not establish a retention/backup process.

## Error handling and remaining acceptance

401 means sign in; 403 means origin/access was rejected; 404 covers missing, foreign and legacy-incompatible sessions equally; 409 means a saved-state/policy/reconciliation/control conflict; 422 means an invalid request; 429 means rate limiting. Do not automatically retry an action with a new key after an uncertain network response. Read its original receipt first. Error messages deliberately omit private internal details.

The frontend can integrate the implemented NIFTY slice now. Measurement, delay and exact-version trial assessment report support is implemented. Actual measurement/source-matched baseline evidence and Model 4 stop-versus-settlement acceptance still require the corresponding sources and trading decisions. PostgreSQL scenarios, actual approved source/feed/BSE access, sustained operational checks, D01–D06 and a real frontend-to-backend journey remain pending. No live-market acceptance, real order or deployment is implied by local tests or this handoff.


## Measurement and final assessment endpoints

`GET /{id}/report/measurement?from_day=YYYY-MM-DD&to_day=YYYY-MM-DD` returns observed committed forward book updates, IST days/minutes, gap/spread/depth summaries and scoped capture gaps. It shares the 366-day range limit, uses the evaluated cursor and retained stream bindings, and rejects more than 50,000 inputs or 1,000 scoped keys. Initial snapshots and unrelated instruments do not count as forward observations. Missing intervals are not assumed covered, and observed day counts do not approve the provisional quote-age policy.

`POST /reports/assessment` requires trusted Origin and accepts this read-only body:

```json
{"trial_ids":["<owned-trial-uuid>"],"baselines":[]}
```

Select up to 100 distinct sessions from one exact parameter/code/policy/artifact/configuration/model/index/shadow/fixture scope. Start with an empty baseline list: the report returns missing match keys rather than a false pass. An aligned baseline row has `position_id`, `entry_day`, `expiry`, `basket_hash`, `policy_hash`, `baseline_version`, `source_reference`, `source_sha256`, `timing:"COMPLETED_CANDLE_CAUSAL"`, `entry_cash_points`, nullable `exit_cost_points`, `net_pnl_inr` and optional positive `spot` (required for scaled-index quote-exit cost comparison). Use decimal strings. Baseline identities and finite values are validated; duplicates, mismatches and unused rows remain explicit. Source references/hashes are client-declared and do not imply independent file/source verification.

The report exposes one signal per observed strategy cycle, including pre-execution skips, filled entries, first-qualification/fill delays, pending/filled quote-exit delays, official settlement counts and numerical criterion states. A retry remains the same signal. No quote-exit timing is invented for official settlement. Keep `criteria_met`, `counted_trial`, fixture identity, source provenance and live-acceptance status distinct in the UI. A controlled numerical pass does not establish live-trial acceptance or profitability. See [Phase 10](paper-trial/phase-10.md) for current verification and acceptance limits.
