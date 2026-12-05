# Phase 6 — Official settlement and scoped recovery

24 November 2026. **Implementation delivered and locally checked; PostgreSQL acceptance and actual exchange-source verification remain pending.** No existing database was migrated, no saved run or credential was changed, and no real-feed model was activated. Phase 7 is the next independent implementation phase.

## Settlement

`app/domain/live/option_settlement.py` defines immutable, versioned evidence for the official underlying index close. Each record pins index, actual expiry, price, official HTTPS exchange URL, filename/reference, file hash, exact source field, independent official notice reference/hash, reviewing operator, publication/review/availability times, method and fixture provenance. NIFTY/Bank Nifty require an NSE source; Sensex requires BSE. These are reviewed import contracts, not a claim that a production file or a particular exchange column has already been verified here.

`ReviewedSettlementMapping` maps the exact underlying name, dated row and price field in a CSV export and compares the result with the independently reviewed notice price. It rejects wrong file hashes, ambiguous rows, foreign index names, wrong dates, duplicate columns and mismatched prices. A column named `SETTLE_PR` or `SttlmPric` is **not automatically assumed to contain the underlying index price**. No option premium, provider last price or futures daily settlement is substituted for official index expiry settlement. Both exchanges use the same reviewed mapping contract with index-specific source/domain/name checks.

The exchange settlement basis was checked against [NSE Clearing's settlement-price description](https://www.nseclearing.in/clearing-settlement/equity-derivatives/settlement-price), [NSE's settlement mechanism](https://www.nseindia.in/static/products-services/equity-derivatives-settlement-mechanism), [NSE's published file-format references](https://www.nseindia.com/static/resources/forms-formats-members), and [BSE's equity-derivatives master circular](https://www.bseindia.com/markets/MarketInfo/DownloadAttach.aspx?attachedId=c45f2255-6083-4225-a9f1-087bcd043c77&id=20250501-7). These references do not certify an imported daily file. The first-expiry source/field/notice review required by the frozen specification remains an operational prerequisite.

`app/cli/resolve_option_settlement.py` imports reviewed evidence into an immutable publication table. It requires both the raw source and independent notice file to match their reviewed hashes. `VERIFIED_SOURCE` supports automatic application by the running backend once that publication is available; `MANUAL_OFFICIAL` records an explicit operator resolution. A later manual resolution can resolve conflicting automatic prices without rewriting earlier evidence. Conflicting automatic prices remain untrusted and generate an evidence-rejection decision. There is no unverified network scraper or default source mapping.

The mapping contract is published at `contracts/paper-trial/settlement-source-mapping-v1.schema.json`. Operator invocation, with actual reviewed files and an aware publication timestamp:

```bash
rtk proxy .venv/bin/python -m app.cli.resolve_option_settlement \
  --mapping /absolute/path/reviewed-mapping.json \
  --source-file /absolute/path/official-source.csv \
  --notice-file /absolute/path/official-notice.pdf \
  --source-url https://nsearchives.nseindia.com/ACTUAL_OFFICIAL_FILE \
  --published-at 2026-12-01T18:00:00+05:30 \
  --method MANUAL_OFFICIAL
```

Use `--fixture` only for controlled evidence; fixture publications cannot settle a real binding. The command does not start or activate a strategy, migrate the database, or place any order. It is a local operator tool, not a newly published authenticated API; public setup/admission/reporting remains Phase 9.

At the sourced expiry close, the shared executor cancels unfinished quote exits and exposes `AWAITING_SETTLEMENT`. It retains the exact held contracts and lots. A completed provider close candle can produce a separately labelled provisional net estimate; it never books cash or authorizes settlement. An after-close REST-only reference fetch works without opening a market-data socket. Missing provisional data remains absent. On a restart after the provider's intraday-history date has passed, a missed provisional close is not fabricated.

The next trading day comes from the sourced calendar, including holidays. With no verified price at 10:00 IST, the position becomes `UNRESOLVED` and emits a once-only unresolved alert decision. If coverage cannot establish the next trading day, the executor keeps awaiting settlement rather than inventing a calendar date. Such a position blocks new entries only in its owner/model/index scope; shadows retain their independent configuration scope. This guard runs at actual entry staging as well as start/resume. Other models, indices and owners continue.

Settlement applies signed call/put intrinsic payoff per leg, the pinned lot size, original credit/debit cash and ₹100 per-leg round-trip charges. A settled trade is a separate account record, not a manufactured `OptionFill`. It clears the held projection and updates cash, realized result, per-leg settlement ledger entries and the immutable settlement record in the same fenced transaction. Duplicate position/result application is rejected. Pending exits are cancelled without losing their earlier trigger/decision evidence. Settlement can run while the strategy is manually paused and without healthy quote books.

## Recovery and restart

`app/domain/live/option_recovery.py` supplies `stockbot.option-auto-recovery.v1`, used only on the expanded execution path. It persists gap start/end times and journal cuts, stream/epoch/connection identity and the healthy countdown in the checkpoint. Legacy Model 2 domain, dispatch, recovery policy and historical results remain unchanged.

A capture gap or socket-generation change invalidates the current one-second quote qualification and blocks trading. Fresh usable current-connection books and an open sourced session must remain healthy for 30 continuous seconds. Stale/unusable observations, a second gap, a new connection or more than two seconds between healthy cuts reset the countdown. Pending-entry/retry windows retain their original schedule; recovery cannot extend them. Pending exits retain their request, position and original trigger, keep their delayed-exit alert, and try again after recovery. A feed gap alone does not create a strategy exit.

For an abandoned expanded session, the runtime first reconciles saved account cash, the complete append-only ledger and position/result identities. It preserves original fill evidence, binds the new capture stream, resets interrupted book qualification and records `OPTION_RESTART_RECONCILED`. A resumed pending operation has a new activation-generation key while keeping the same request identity, so a previously consumed activation cannot strand it. Corrupt/rejected reconciliation stays paused and produces an audit event; a strategy-level failure does not stop siblings. Shared database or lease failures still propagate to the capture supervisor.

Runtime process interruptions can resume automatically through this reconciliation path, then require the 30 healthy seconds. An explicit strategy `PAUSE` is not automatically undone. `RESUME` requires owner, adapter/checkpoint and ledger validation; it begins the same recovery countdown. `STOP` remains blocked while a position is open or unresolved. Existing production start/preflight restrictions and unanswered trading-policy guards are retained.

## Persistence and verification

Migration `20261124_23` adds immutable official publications and per-position settlement evidence, and extends the existing paper ledger and position constraints to distinguish quote exits from settlement. Zero intrinsic payoffs are valid ledger values; they are not zero-priced quote fills. Previous exit and ledger constraints remain valid for legacy records. Downgrade refuses to discard settlement publications/results. Offline PostgreSQL SQL generation passed; applying/upgrading/downgrading against a disposable PostgreSQL instance is still unverified.

Controlled checks cover payoff regions for two/four legs and debit hedges, actual pinned lots and fees, duplicate settlement after checkpoint restore, source/date/fixture/availability guards, reviewed-file matching, awaiting/unresolved transitions, paused resolution without books, provisional-only valuation, scoped entry blocking, 30-second recovery/reset/reconnect and REST-only close references. Six new PostgreSQL cases cover weekly/monthly settlement before/after unresolved state and restart before/after entry, but remain skipped without a disposable database. They are not counted as passes. Historical PostgreSQL fixtures now pin their accelerated-clock windows explicitly rather than depending on today's date.

The existing single verifier discovers the migration and all new database cases:

```bash
rtk proxy bash scripts/check_model2_postgres.sh
```

Docker API access is permission denied in this session, and no local PostgreSQL server was available. No attempt was made to repurpose an existing database. Actual exchange files/notices, feed access and live-market recovery remain operational acceptance work, not evidence supplied by synthetic fixtures.

Latest full regression: **970 passed, 52 PostgreSQL-dependent skips, one existing Starlette/httpx warning in 9.84 seconds**. Ruff and Mypy across 15 changed application modules passed. Offline upgrade SQL generation and diff whitespace checks passed. Frozen requirements, all nine source hashes and all 50 historical/public fingerprints remain unchanged. No skipped check is counted as passed.
