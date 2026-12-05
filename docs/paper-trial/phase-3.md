# Phase 3 — Contract preparation and runtime inputs

24 November 2026. Daily collection, immutable preparation storage and expanded runtime wiring are implemented locally. Phase 3 remains **in progress** for verified official prior closes, volatility history/policy and actual account/feed verification. No expanded strategy is activated.

## Implemented

- `option_calendar.py`: actual listed expiries, monthly classification, holiday-shifted schedules, opening checks, entries, time exits, hedge entries and settlement events. Special entries skip without a make-up retry. Hedge dates require complete 30-day coverage. Bank Nifty requires explicitly monthly contracts.
- `option_contracts.py`, `option_metadata.py`: full daily immutable contract views, per-expiry lots/ticks, exact lookups, ±4% candidates and validation against raw provider records/hashes. Subscriptions include held/pending contracts and the monthly put catalogue on hedge-entry days, with explicit capacity blockers.
- `option_inputs.py`: causal completed five-minute entry/retry references, age-limited spot/VIX fallbacks and opening-gap calculations. `option_volatility.py`: capped paired-return ratio and flagged missing-history fallback; no default resolves D02.
- `option_preparation.py`: read-only option-contract, derivative-session and holiday collection for explicit NSE/BSE profiles. Exact keys and documented tick conversion are required. Expiry/weekly flags are validated without guessed weekdays. Special-session intervals and raw timing evidence are retained. Provider calls run in bounded background work.
- `option_preparation_store.py`, `option_market.py`, migration `20261124_22`: append-only owner/index/day preparation, canonical hashes, contract snapshots, reference quotes, candidate keys and blockers. Latest preparations are listed independently per index. Existing manifests are preserved.
- `app/cli/prepare_option_market.py`: `prepare` and `list` commands with sanitized summaries and existing private server-token configuration. Provider collection requires `LIVE_DATA_ENABLED`. Preparations require database migrations through revision 22; none were applied to an existing database by this work.
- `option_market_runtime.py`: targeted durable timers, causal preparation lookup, same-owner/index/profile daily refresh and reducer input frames with committed bars/current-connection prices and provenance. Timer IDs survive restart and emit in bounded batches. Invalid preparation diagnostics are isolated per strategy.
- `option_provider.py` and normal `app/live_runtime.py`: one connection shared with legacy Model 2, unioned subscriptions, completed-candle entry/retry requests and nonblocking preparation refresh. Candle timestamps reflect admission. Explicit union-capacity failure blocks expanded scopes and preserves the legacy feed.
- `OPTION_MAX_INSTRUMENTS` defaults to 32 with a ceiling of 1500. The legacy manifest limit remains 32. A higher setting does not prove account access or complete candidate coverage.
- Expanded reducer frames carry causal observations and market-context hashes. Non-fixture entry requests require a current unblocked preparation. Actual expanded starts remain rejected until adapters, execution and preflight are connected.

## Operating commands

From `stockBOT-backend`, after database verification/migration and normal private configuration:

```bash
rtk proxy .venv/bin/python -m app.cli.prepare_option_market prepare \
  --owner OWNER --index NIFTY \
  --spot-key VERIFIED_SPOT_KEY --vix-key VERIFIED_VIX_KEY \
  --tick-factor VERIFIED_FACTOR --tick-reference DOCUMENTED_SOURCE
rtk proxy .venv/bin/python -m app.cli.prepare_option_market list --owner OWNER
```

Values above are placeholders, not verified provider keys or approved conversion factors. The CLI stores data without starting strategies. Background refresh uses profiles already pinned by bound expanded sessions; it does not invent profiles or create all three index sessions.

## Evidence and remaining work

Controlled tests cover all three profiles, invalid expiry classifications, denied access, a shared connection, cleanup, capacity blocking and exact retry candles. Full local regression before Phase 4: **793 passed, 35 PostgreSQL-dependent skips, one existing Starlette/httpx warning**. Offline migration SQL generation passed; no database migration was applied. New PostgreSQL preparation/timer tests remain skipped without a test database.

Provider quote `ohlc.close` is saved only before the current session close with an explicit source label and response hash. It is **not a verified official previous close or settlement**. After close it may describe today's close, so no previous-close value is inferred. Model 5 still needs the verified prior-close path. Daily close collection for relative volatility, D02's return window/zero denominator, and D03's affected rounding/substitution behavior remain pending.

Actual BSE F&O access, candidate coverage, live books and account limits remain unverified. Phase 2 database verification remains separately pending. No new paper trade, official settlement or deployment is claimed.

Primary provider references checked: [option contracts](https://upstox.com/developer/api-documentation/get-option-contracts/), [market timings](https://upstox.com/developer/api-documentation/get-market-timings/), [market holidays](https://upstox.com/developer/api-documentation/get-market-holidays/), [full quote](https://upstox.com/developer/api-documentation/get-full-market-quote/), [V3 feed](https://upstox.com/developer/api-documentation/v3/get-market-data-feed/). References do not establish account entitlements.
