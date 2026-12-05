# Phase 1 — Rules, precedence and baseline

24 November 2026. Requirements and source freeze completed; focused baseline checks passed. Full PostgreSQL/authenticated lifecycle rerun is environment-blocked. Trading questions remain explicitly unresolved. No algorithm or running session was changed or activated.

The [implementation plan](../../multi-model-paper-implementation-plan.md) remains the phase sequence. This record supplements the active workspace handoff for the expanded scope authorized by Deepak on 24 November; it does not replace the current Model 2 handoff or erase historical evidence.

## Frozen artifacts

- [Expanded requirements](../../../contracts/paper-trial/specification-v1-draft1.json), identity `index-options-paper-v1-draft1`, with [canonical checksum](../../../contracts/paper-trial/specification-v1-draft1.sha256).
- [Legacy fingerprints](../../../contracts/paper-trial/legacy-baseline-2026-11-24.json): 50 existing public contract, source, fixture and runtime files.
- [Partner decisions](partner-decisions.md): six bounded questions; no guessed defaults.
- [Baseline verification](baseline-verification.md): exact commands, passed/skipped checks and Docker restriction.

## Source index

Paths below are relative to the parent StockBOT workspace. The machine-readable specification pins each source's raw-file SHA-256.

| ID | Source | Role |
| --- | --- | --- |
| trial | Index Options Models – Live-Market Paper Trial Spec (NIFTY, Sensex, Bank Nifty).pdf | Shared trial v2, 23 November; explicit newer owner decisions |
| model4 | Model 4 – Expiry-Day Defined-Risk Strangle (NIFTY) – Candidate Spec v0.2.pdf | Model 4 details, historical limits and evidence |
| model5 | Model 5 – Expiry-Day Wide-Wing Strangle (NIFTY) – Candidate Spec v0.1.pdf | Includes frozen v0.2 configurations, failed holdout and retention decision |
| model6 | Model 6 – Day-Before-Expiry Wide Put Spread (NIFTY) – Candidate Spec v0.1.pdf | Model 6 and monthly hedge; evidence and research limitations |
| engineering | StockBOT Engineering Checklist – Reliability and Kill Switches.pdf | Reliability requirements; older conflicting trading restrictions do not override trial decisions |
| model2_original | Model 2 – Defined-Risk Overnight Premium Selling (NIFTY) (2).docx | Original rules, subject to dated partner answers |
| model2_round2 | docs/partner-review/Model_2_Clarification_Answers_Round_2_Received_2026-11-17.txt | Historical v1.4 clarification; overrides conflicting original wording |
| model2_approved | docs/partner-review/Model_2_Approved_Reliability_Answers_Received_2026-11-17.txt | Approved historical reliability/overnight amendments |
| model2_paper | docs/partner-review/2026-11-21-model-2-paper-trial-decisions.md | Existing paper policy and 23 November recheck clarifications |

## Precedence and resolved overrides

| Topic | Expanded paper policy | Source | Legacy treatment |
| --- | --- | --- | --- |
| Real orders | Forbidden; live quotes with simulated fills only | trial §§1,19 | Unchanged |
| Model overlap | Models 2/4/5/6 and hedge may coexist independently | trial §1 owner decision 3, §5 | Does not rewrite old overlap restrictions in historical runs |
| Models 5/6 loss limits | No rupee-limit skips or automatic exits, including indirectly through combined limits; still log theoretical max loss | trial §1 owner decision 2, §§11,12,19 | Overrides older candidate/checklist daily-loss exceptions in this scope |
| Model 2 NIFTY hard cap | ₹12,500 including fees, calculated from actual lot and filled credit | trial §§1,9 | Preserve existing identity and behavior |
| Model 2 other-index hard cap | Do not enforce ₹12,500; log MAXLOSS_OVER above it | trial §§4,9,14 | New index behavior only; other filter inheritance is D06 |
| Contract sizes/calendar | Load daily master, pin actual contract and expiry; document examples are not constants | trial §§2,5,14 | Preserve dated historical metadata |
| Model 5 chosen configuration | 5A-v0.2 primary; original and alt shadows; 5B dropped | model5 v0.2 update, trial §11 | Preserve failed holdout, do not retune it |
| Primary paper costs | Bid/ask fills plus ₹100 per leg round trip; no added percentage slippage | trial §8 | Historical percentage-slippage assumptions remain versioned separately |
| Feed recovery | New policy: automatic after 30 healthy seconds; retry due exits, no new entries during gaps | trial §§7,14,17 | Existing manual-resume/close policy stays in old sessions |
| Shadows | Persist separate hypothetical decisions/positions for results; no extra primary position or capital | trial §11 and more explicit §15 | This reconciles “log only, no position” with shadow position records; no new trading rule |
| Settlement timing | Awaiting settlement after close; unresolved at 10:00 next trading day if unverified | trial §§13,14 | No fabricated official price; existing saved results are not rewritten |

The shared trial says nonconflicting model rules remain in force. An omitted old rule is not automatically deleted. In particular Model 2 currently checks 12-point credit, VIX ≤28 and assumed margin, as well as risk counters. The new contract records inherited NIFTY filters and isolates the unclear risk/other-index details as D05/D06.

The shared document's tables continue across pages: Model 2's continuation is at the top of page 9 and Model 4's continuation at the top of page 10. Those rows are not Model 4/5 rules merely because text extraction encounters the next heading first. Pages 9–10 were visually checked during source review.

## Trading rule matrix

All schedules are IST and use actual exchange expiry/session dates. All quantities are one contract lot from pinned metadata, not a fixed unit count.

| Model/configuration | Entry and strike selection | Wings/minimum credit on NIFTY | Exit | Source and unresolved scope |
| --- | --- | --- | --- | --- |
| Model 2 primary_200 | Previous trading day, 15:20/15:25; call/put ±1.0 sd, sd=V/100/√252 | 200 points; existing 12-point minimum; ₹12,500 cap | 09:15 opening stop, 50% credit target, closing cost ≥2× credit stop, 14:30 time exit; official settlement fallback | trial §9 + Model 2 answers; D05/D06 |
| Model 4 primary_150 | Expiry day, 09:20/09:25; call/put ±0.5 sd | 150 points; minimum 14 points | Closing cost ≥2× entry credit stop, no profit target/time exit; otherwise settlement | trial §10; trigger-price conflict D01, risk D04 |
| Model 5 5A-v0.2 | Expiry day, 09:20/09:25; call/put ±1.0 sd; skip if absolute normalized opening gap <0.2 | 500 points; minimum 10 points | Settlement, no strategy stop/target or rupee loss exit | trial §11; opening gap computed at 09:15, frozen for the day |
| Model 6 6A | Previous trading day, 15:20/15:25; short put S−1.5M, M=S×V/100×√(calendar days/365) | Long put 500 points lower; minimum 0.5 points | Settlement, no strategy stop/target or rupee loss exit | trial §12; D=4 on a Friday-to-Tuesday calendar gap |
| Monthly hedge | First trading day within 30 calendar days of monthly expiry, 15:20/15:25; buy put S−1.5M and sell lower put | 500-point debit spread; no minimum-credit rule applies | Monthly official settlement | trial §§5,12; own position, Model 6 with/without results |

| Index scaling/input | Rule | Source |
| --- | --- | --- |
| NIFTY | Fixed model widths and nominal 50-point steps; actual listed strikes remain required | trial §§2,4 |
| Sensex/Bank Nifty widths | Model 2 0.8% spot (shadow 0.6%); Model 4 0.6% (shadow 0.8%); Models 5/6/hedge 2%; nearest nominal 100-point step, minimum one step | trial §4; tie/substitution D03 |
| Sensex/Bank Nifty minimum credit | Model 4 0.055%, Model 5 0.04%, Model 6 0.002% of entry spot | trial §4; Model 2 unspecified, D06 |
| Volatility | NIFTY/Sensex use India VIX; Bank Nifty uses VIX×R, R bounded 0.8–1.6, missing-closes fallback 1.2 flagged R_DEFAULT | trial §4 and §14; calculation window D02 |
| Sensex ratio | Calculate and log for research, do not apply to volatility | trial §4 |
| Bank Nifty scheduling | Actual monthly contracts only | trial §§2,5 |

## Shared execution and reporting matrix

| Requirement | Frozen rule | Source |
| --- | --- | --- |
| Candle inputs | Last completed five-minute candle; retry uses the next completed candle | trial §7 |
| Fallbacks | VIX under five minutes old; live spot under ten seconds old; otherwise skip with provenance | trial §14 |
| Feed admission | Connected, an instrument message within two seconds, required leg books at most 30 seconds old (provisional) | trial §7 |
| Basket qualification | Every leg usable simultaneously with required best-side lot quantity; wait/recheck one second, restart fully on invalidation | trial §8 + model2_paper P06 |
| Price | Higher ask to buy, lower bid to sell across the two qualifying readings | trial §8 |
| Attempts | 60 seconds each, retry five minutes later only after an unfilled attempt; credit/cap failure skips | trial §8 |
| Exits | Latch trigger, keep trying with fresh qualified books, alert after five minutes; retain trigger/fill times | trial §8 |
| Records | Decision including skips, individual leg readings/fills, position lifecycle, source/config versions, three-year audit and daily CSV | trial §15 |
| Recovery | Persist all state independently of browser; fresh books after interruption; reconcile saved journal on restart | trial §§7,14 |
| Settlement | Verified exchange price and mapping; intrinsic payoff; provisional close kept separate; manual official-price input audited | trial §13 |
| Blocking | Unresolved state blocks only that owner's model/index, not unrelated strategies/indices/users | trial §§13,14; ownership is existing platform isolation |
| Reports | Daily, expiry, weekly, measurement and end-of-trial; primary/shadow and Model 6 with/without hedge; no hedge double counting | trial §16 |
| Measurement | 5–10 trading days per index, quote rates/gaps/spread/depth/basket delay, then fix counted-trial policy | trial §7 |
| Counted trial | 12 completed trades per model/index; ≥90% fill rate, ≥90% matched entry credit, specified exit cost/delay and ±₹300 mean P&L difference; verified settlement | trial §18 |
| Missing comparison | Disclose unmatched trades and absent Sensex/Bank Nifty historical baselines; no assumed pass | trial §18 |
| Research limits | Model 5 holdout failed; Model 6 older-data/crash/statistical limitations remain; execution success does not establish profitability | model5/model6 evidence, trial §18 |

## Next independent work

Phase 2 can implement identities, model/index isolation, two/four-leg state interfaces and backwards-compatible persistence without choosing the unanswered trading settings. Block activation only for the affected rule/configuration. Keep the full database baseline rerun visibly pending until it can run; never substitute the previous 747-test report for new evidence.
