# Phase 7 — Sensex and Bank Nifty

25 November 2026. **Scaled calculations and controlled Models 5/6/monthly-hedge reducers implemented; phase acceptance remains pending.** Models 2/4 have tested scaled selections but no new-index entry adapter. D01–D06 remain unanswered. No new live-feed model, public creation path, production registry entry or deployment is enabled.

## Scaled selection

`app/domain/live/scaled_options.py` implements the frozen percentage rules independently from NIFTY. All lots, ticks, strikes and expiry dates come from the supplied immutable daily master. Illustrative lots in tests are fixture metadata, not assertions about current exchange specifications.

| Model | Wing distance | Minimum credit | Remaining policy restriction |
| --- | --- | --- | --- |
| Model 2 | 0.8% of spot; alternative 0.6% | Unspecified; no guessed value | D05/D06 block entries; ₹12,500 is a diagnostic threshold only |
| Model 4 | 0.6%; shadow 0.8% | 0.055% of spot | D01/D04 block new-index stop/risk activation |
| Model 5 | 2.0% | 0.04% of spot | Primary still requires verified opening/previous-close evidence |
| Model 6 | 2.0% | 0.002% of spot | Bank Nifty needs a resolved daily ratio policy |
| Monthly hedge | 2.0% | Debit; no credit minimum | Own sourced monthly expiry and first eligible entry date |

Widths round to the nearest 100 with a minimum of 100. A halfway case that could change the resulting width is blocked by D03. Short/long anchor ties are also blocked. A unique nearest listed anchor can be recorded as substituted; missing protective wings cannot silently reduce the planned width. The frozen Sensex Model 2 example at spot 82,000/VIX 14 reproduces shorts 82,700/81,300 and wings 83,400/80,600. This calculation does not authorize Model 2 entries or choose its unresolved filters.

Models 2/4/5 use the specified one-trading-day move. Model 6/hedge use actual calendar days divided by 365, including holiday gaps. Sensex uses raw India VIX. Bank Nifty uses VIX multiplied by the qualified bounded ratio. Model 6 retains 6A/6B distances and independent identities; the hedge buys its upper put and sells the lower put in a separate debit position. Model 5's asymmetric comparison retains the 1.25-call/1.0-put geometry.

## Daily volatility evidence

`app/domain/live/option_daily_history.py` wraps the existing `option_volatility.relative_volatility` calculation with immutable paired official-close records: index, session date, availability time, source reference/hash and fixture provenance. History must match the index/current session and sourced trading dates. Both series must use the same expected sessions; missing dates are not dropped to manufacture a different horizon. Today's closes, records available after the pre-open freeze or evaluation cut, duplicate revisions, foreign indices and mixed fixture/real evidence are rejected.

There is no default choice between 19 returns/20 closes and 20 returns/21 closes. Controlled Bank Nifty adapters require one explicit hypothesis, and their policy hashes differ. The ratio is clipped to 0.8–1.6. Missing closes use the explicitly specified 1.2 fallback with `R_DEFAULT`; an invalid zero NIFTY-volatility denominator remains blocked by D02. An unanswered lookback is recorded as unavailable rather than being silently treated as missing-close fallback.

The scaled state pins its daily ratio at the first eligible decision and reuses it for retries. The source hash and dates remain attached to the decision. Sensex records its ratio diagnostically when a hypothesis/history is supplied, but never multiplies VIX by it. Missing or invalid Sensex diagnostic history does not become a new entry veto; its unavailable status is recorded.

The official-close consumer was initially implemented without ingestion. The continuation below now adds reviewed CSV import, immutable preparation attachment, refresh preservation and opening-reference derivation from recorded provider candles. It does not download or independently certify actual exchange files. Do not describe fixture imports or controlled fallback cases as verified Bank Nifty market history or counted trials.

## Controlled adapters and shared runtime

`app/domain/live/scaled_strategy.py` and `app/infrastructure/live/scaled_strategy_adapter.py` add exact fixture identities for Models 5/6 and the monthly hedge on each new index. They reuse the existing entry windows, fresh-candle retry, shared quote execution, checkpointing, fees, settlement and recovery. No rupee-loss cap is introduced for Models 5/6 or the hedge.

Model 5 primary consumes its own index's verified official previous close and dated 09:15 opening spot/VIX. Bank Nifty's opening gap uses the same frozen daily ratio as strike selection. Its 09:20 entry references remain separate. Absolute normalized gap 0.19 skips and 0.21 proceeds in controlled cases. Comparison shadows do not depend on opening references. Models 2/4 cannot be constructed through this adapter factory; no stop/risk/minimum-credit hypothesis is silently selected for them.

The existing calendar already enforces Bank Nifty monthly-only expiries and uses actual listed expiry/session records for all indices. Monthly hedge selection additionally checks the declared monthly expiry. NIFTY's adapter still accepts NIFTY only; the new bounded index hook does not broaden old policy identities. Scaled bindings, state schemas, signals, primary/shadow designations and policy/source hashes remain distinct.

The runtime now includes scaled input-deadline timers and saves ratio/selection diagnostics in its decision outputs. Six controlled PostgreSQL scenarios are written for the actual committed journal, entry activation/recheck, independent account cash, restart and awaiting-settlement state. They are skipped here, not verified. The normal adapter registry has not been extended; every scaled adapter also rejects non-fixture bindings.

## Verification and remaining work

`tests/live/test_scaled_options.py` has **52 passing controlled cases** covering all scaled shapes, thresholds and dynamic lots, the frozen Sensex example, missing/tied contracts, both ratio hypotheses/caps, missing-close fallback versus invalid denominator, causal evidence guards, independent reducers, shared retry/deadline behavior, Model 5 opening gaps, Sensex diagnostic independence, and quote execution/official-settlement payoff signs for weekly credit spreads and monthly debit hedges on both indices.

Full regression: **1,022 passed, 58 PostgreSQL-dependent skips, one existing Starlette/httpx warning in 12.27 seconds**. Changed-file Ruff and Mypy across seven application modules passed. Diff whitespace checks passed. Frozen requirements, all nine source hashes and all 50 historical/public fingerprints remain unchanged. No migration was added in this continuation. Docker API access remains permission denied; no existing database or saved run was modified.

Still required before Phase 7 acceptance:

- Resolve D02/D03 and the affected Model 2/4 decisions; implement their new-index adapters using those recorded answers.
- Run the reviewed official-close import and recorded-opening journey against PostgreSQL and actual provider/exchange evidence; the local ingestion implementation is described below.
- Verify Upstox BSE entitlement, actual candidate/open/hedge coverage and subscription capacity independently of NSE access.
- Run the disposable PostgreSQL verifier and actual exchange settlement/source checks. No skipped test or controlled quote is live-feed evidence.
- Complete public admission and reporting in their planned phases; do not enable scaled real-feed starts based on this record.

Independent reliability/operator work can proceed while these scoped decisions and external checks remain pending.

## Official-close import and opening-reference continuation

25 November 2026. The data-input path now has an implementation beyond the earlier consumer schema. `app/domain/live/option_reference_import.py` parses reviewed official-close CSV files for NIFTY, Sensex and Bank Nifty. A manifest pins the exchange URL, exact index name, raw file hash, date/close columns, date format, reviewing operator and review reference. NSE and BSE sources are checked against the intended index. Missing files, changed hashes, wrong schemas, duplicate/revised prices, foreign indices, malformed prices and path traversal names are rejected. At most the last 21 sourced prior sessions are retained; this raw-data bound supports both D02 hypotheses and does not choose between them.

Every imported observation becomes available at the actual import timestamp. Historical publication is not silently backdated. A Bank Nifty ratio still requires history available before the sourced opening boundary. Importing after that freeze does not make the file eligible retrospectively. Partial history remains partial; the existing missing-close fallback is explicit. The provider quote's generic `previous_close` field still cannot qualify as an official close.

`app/cli/import_option_closes.py` attaches an import to the matching owner/index/day preparation. It creates a new immutable revision, retains the raw-source/review manifest and leaves the original preparation unchanged. An identical import is idempotent, including preservation of its first availability time. Same-day refreshes retain reviewed history. Import and refresh writes are serialized per owner/index/day; a delayed refresh cannot roll a newer revision back, and a stale import timestamp is rejected for retry. Runtime selection continues to use only preparation revisions available at its current journal cut.

The manifest schema is `contracts/paper-trial/official-close-import-v1.schema.json`. Place the reviewed CSV files beside the manifest; each filename and hash must match its declared source. Use the existing daily preparation ID and owner:

```bash
rtk proxy .venv/bin/python -m app.cli.import_option_closes \
  --preparation-id ACTUAL_PREPARATION_UUID \
  --owner ACTUAL_OWNER \
  --manifest /absolute/path/reviewed-official-closes.json
```

The command does not start a session, activate a model, choose a volatility lookback, migrate a database or place any order. Its source review and fixture/real designation are explicit manifest fields. No actual source file was imported by this implementation session. Obtaining and reviewing authorized official files remains an operational input; no automatic exchange-file downloader was added.

For Model 5 primary, `OptionMarketRuntime.frame()` now builds the opening reference from the actual previous sourced trading session's imported official close plus committed provider five-minute bars starting at 09:15 and ending at 09:20. It uses the bars' **open** values, not their 09:20 closes or retry opens. It checks stream/epoch/cursor/availability, instrument keys, completed-provider provenance and fixture scope. Missing/conflicting evidence yields a scoped opening-reference status, not a fabricated value or a veto on unrelated models.

The runtime queries the original opening bars separately from the rolling recent-bar window. A retry/new capture fetches the original opening boundary alongside its current entry candle. Re-observing identical opening prices preserves the original reference's availability and journal evidence; changed opening prices or official-close identity remain rejected. Source and journal hashes are saved in the reference and eventual decision/checkpoint. Model 5 retains its existing input deadline and cannot turn a missing reference into an arbitrarily late entry.

Thirty-one new local cases check import scope/hash/schema/time and all-index behavior, opening-versus-closing values, missing/future/foreign/invalid data, conflicts and preservation after re-observation. An additional provider test checks fetching both opening and retry candles. Three PostgreSQL scenarios are written for import idempotency/immutability/as-of selection/refresh, owner rejection and normal runtime opening derivation; they remain skipped. Actual provider candle-open semantics and official-source examples still require market acceptance before claiming readiness.

Latest full regression: **1,054 passed, 61 PostgreSQL-dependent skips, one existing Starlette/httpx warning in 11.92 seconds**. Changed-file Ruff and Mypy across eight application modules passed. Diff whitespace checks passed. Frozen requirements, nine source hashes and 50 historical/public fingerprints remain unchanged. Docker API access remains permission denied. No existing database, saved run, credential or source document was changed, and no skipped check is counted as a pass.
