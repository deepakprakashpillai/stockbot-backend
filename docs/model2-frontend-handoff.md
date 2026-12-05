# Model 2 paper trading frontend handoff

Use the current `stockBOT-backend` working tree in the StockBOT workspace. It includes uncommitted and untracked live implementation files on top of commit `25ba7d658730eafc8d8595e60982431c68989cf0`. A clean checkout of that commit alone lacks the paper runtime. The API spec is [OpenAPI 0.2.0](../contracts/openapi.json), with its [SHA-256](../contracts/openapi.sha256). The Model 2 live adapter is `model2-paper-v1`. The frontend is a separate checkout.

## Start the backend locally

Use the existing local PostgreSQL, Redis and private Upstox token file. The API and runtime must point to the same migrated PostgreSQL database. The runtime reads the token file on connection and on candle requests. Keep the token out of API responses, browser storage and client configuration.

For host processes with working PostgreSQL and Redis URLs already in the backend's `.env`, run:

```bash
export MODEL2_ENABLED=true AUTHENTICATION_REQUIRED=true
export LIVE_DATA_ENABLED=true LIVE_TRIALS_ENABLED=true LIVE_PAPER_ENABLED=true
.venv/bin/alembic upgrade head
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

In a separate terminal with those same exports, run:

```bash
.venv/bin/python -m app.cli.supervise_live_runtime
```

For the local Compose stack, the equivalent commands are:

```bash
docker compose run --rm --build api alembic upgrade head
docker compose run --rm --service-ports \
  -e MODEL2_ENABLED=true -e AUTHENTICATION_REQUIRED=true \
  -e LIVE_DATA_ENABLED=true -e LIVE_TRIALS_ENABLED=true -e LIVE_PAPER_ENABLED=true api
```

Run the runtime separately. The Compose service mounts the token read-only. Set `STOCKBOT_UPSTOX_TOKEN_PATH` externally only if the local token is stored at a non-default path.

```bash
docker compose --profile live-trials run --rm --build \
  -e MODEL2_ENABLED=true -e LIVE_DATA_ENABLED=true \
  -e LIVE_TRIALS_ENABLED=true -e LIVE_PAPER_ENABLED=true live-runtime
```

## Prepare one expiry-eve setup

On the entry date in IST, provision an expiry whose weekly slot is confirmed by the NSE schedule. The command checks Upstox's NFO timings and exact option contracts. It snapshots a bounded list of candidate strikes using reference spot and VIX, and pins contract size and tick metadata. Option keys can be supplied explicitly as positional arguments. The strategy uses the completed 15:15–15:20 spot and VIX bars for strike selection when the session runs. If those strikes fall outside the pinned list, the strategy skips the entry.

```bash
.venv/bin/python -m app.cli.prepare_model2_paper \
  --expiry YYYY-MM-DD --schedule-reference '<NSE expiry calendar reference>'
```

For Compose, run the same module and arguments with:

```bash
docker compose --profile live-trials run --rm -e MODEL2_ENABLED=true live-runtime \
  python -m app.cli.prepare_model2_paper \
  --expiry YYYY-MM-DD --schedule-reference '<NSE expiry calendar reference>'
```

The setup covers the entry day and its expiry day. Prepare a new setup for the next cycle. The paper risk counters carry forward from that user's previous Model 2 session. The primary preset uses one lot, 200-point wings and ₹5 lakh of simulated capital. The backend also records a separate 2% adverse-slippage comparison.

## Frontend integration

Prefix each route with `/api/v1`. Use cookie credentials on API calls. Sign in with `POST /auth/session` and `{"access_key":"…"}` through the existing login flow. Store the returned HttpOnly cookie through the browser. In local development, use the configured CORS origin, typically `http://localhost:5173`, and use `localhost` consistently for the API URL as well.

| Action | Route | What to use |
| --- | --- | --- |
| Find a paper setup | `GET /live-algorithms/model2_overnight_iron_condor/paper-setups` | Read `items[].trial_create` and display `entry_session` and `expiry`. An empty list means no setup is available. |
| Check readiness | `POST /live-trials/preflight` | Send `trial_create`. Read `ready`, `blockers` and `warnings`. |
| Create the trial | `POST /live-trials` | Send the same body and an `Idempotency-Key`. Save the returned `id` and `revision`. |
| Start or control the trial | `POST /live-trials/{id}/commands` | Send `command`, `expected_revision`, and, on resume, `acknowledged_gap_ids`. Use a new `Idempotency-Key` for each distinct command. A 202 means the command was accepted for processing. |
| Read the command outcome | `GET /live-trial-commands/{command_id}` | Poll for `APPLIED` or `REJECTED`, then refresh the trial. Display `result.reason` when rejected. On a stale revision, refresh before resubmitting. |
| Restore a session | `GET /live-trials` and `GET /live-trials/{id}` | Use `effective_state`, `reason`, `revision`, `feed.status`, `feed.last_update_at`, `latest_decision` and `gaps`. |
| Read decision history | `GET /live-trials/{id}/decisions` | Each row includes `type`, `reasons`, `inputs`, `features`, and `outputs`. For pagination, pass both elements of `next_cursor` as `after_sequence` and `after_ordinal`. |
| Read positions | `GET /live-trials/{id}/positions` | Display `OPEN`, `CLOSED`, or `UNRESOLVED`. Use entry and exit intent IDs to match `/intents` to the position. `PAPER_OPENED` and `PAPER_CLOSED` decisions include fills. |
| Read results | `GET /live-trials/{id}/report` | Read account cash, realized P&L, fees, position counts and `reconciled`. `PAPER_CLOSED.outputs` includes the adverse-price comparison, planned exit time and delay. Currency and price amounts use decimal strings. |

Poll the trial during an active session. The API and runtime persist all state independently of the browser. Feed statuses are `WAITING`, `RECEIVING`, `STALE`, `INTERRUPTED`, `MARKET_CLOSED`, and `ENDED`. Book freshness uses server receipt time. After a gap, refresh the trial, show the recorded gap IDs, and submit `RESUME` once fresh quotes are arriving. With an open position, the runtime then tries to close the basket using fresh quotes. An unresolved position blocks another paper start. Closing the page leaves the session running.

Label the experience **Provisional paper simulation**. The quote age is provisionally 30 seconds. The runtime requires a recent instrument update, correct best-side depth on all four legs, and a second qualifying check at least one second later. No order leaves StockBOT. Times are ISO 8601 timestamps. Present the schedule in IST.

## Verification and remaining inputs

The authenticated PostgreSQL verification is part of:

```bash
bash scripts/check_model2_postgres.sh
```

It uses a disposable PostgreSQL container and controlled prices. The authenticated verifier uses the public API for sign-in, preflight, create, start, recovery, position and report. It injects controlled input into the PostgreSQL journal using an accelerated exchange clock. It checks a target exit and a separate interruption and resume journey. Deepak ran this check on 23 November 2026. It printed `MODEL2_AUTHENTICATED_HTTP_LIFECYCLE_PASSED` and `MODEL2_POSTGRES_CHECKS_PASSED`. The suite reported 747 passed in 43.77 seconds and one Starlette TestClient deprecation warning.

No deployment or completed user-started Upstox paper session was verified in this work. A real-feed run needs a currently usable token and an eligible open-market window. A counted trial additionally needs the partner's approval of the measured quote-age and basket-readiness policy after the agreed 5–10 session measurement. Automatic settlement requires a verified NSE source with a sample expiry record, exact field, mapping and availability for an expiring NIFTY position. Until then, a position without a qualifying exit at expiry is recorded as unresolved.

Provider references: [Upstox Market Data Feed V3](https://upstox.com/developer/api-documentation/v3/get-market-data-feed/), [Upstox intraday candles](https://upstox.com/developer/api-documentation/v3/get-intra-day-candle-data/), [Upstox option contracts](https://upstox.com/developer/api-documentation/get-option-contracts/) and [Upstox market timings](https://upstox.com/developer/api-documentation/get-market-timings/).
