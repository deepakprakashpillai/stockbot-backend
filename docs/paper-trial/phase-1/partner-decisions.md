# Expanded paper-trial trading decisions

Prepared 24 November 2026 from the frozen sources. These are questions for Aravind; no answers or approval are recorded. Nothing has been sent to anyone. Each decision affects only its listed feature; shared engineering continues.

## D01 — Which price triggers Model 4's stop?

The shared trial §8 says exit triggers use midpoint prices. Model 4's continuation table on page 10 says buy-back shorts at ask and sell wings at bid to determine the 2× credit trigger.

Choose **midpoint basket value** or **executable ask/bid basket value** for the trigger. Execution itself uses the specified adverse two-reading ask/bid policy in both cases. Blocks Model 4 stop activation, not generic basket/state implementation.

## D02 — What is the relative-volatility lookback?

Trial §4 asks for 20 close-to-close log returns and also says previous 20 closes. Twenty returns require 21 closes.

Choose **20 returns from 21 completed daily closes** or **19 returns from 20 completed daily closes**. Also confirm whether the documented R=1.2 fallback applies to an invalid/zero NIFTY-volatility denominator. Compute before the session using only previous completed days and aligned observations. Blocks Bank Nifty's ratio-dependent rule; NIFTY and Sensex entries do not depend on this ratio.

## D03 — How should scaled-width ties and missing wing strikes be handled?

Trial §4 rounds percentage wings to the nearest 100 points; halfway cases are unstated. Sections 8/14 require missing wings to use the nearest listed strike on the far side from spot, but do not state whether a substitution may reduce the planned protective width.

Specify **halfway width rounding** and whether replacement wings must be **at least the intended distance beyond the selected short**. Existing Model 2 NIFTY uses halfway short-strike rounding away from spot and rejects missing contracts; retain that for legacy runs. Blocks new ambiguous scaling/substitution cases only; listed non-tie examples can be implemented and verified.

## D04 — Which inherited Model 4 risk controls remain, on which indices?

Model 4 v0.2 rule 8 inherits a ₹12,500 hard cap, ₹20,000 monthly stop and pause after three losses. Trial §1 retains model rules, but §§4/8 only explicitly describe Model 2's hard cap; non-NIFTY Model 4 widths and lots can exceed ₹12,500.

Confirm Model 4's **per-trade cap and daily/monthly/streak rules for NIFTY, Sensex and Bank Nifty**, including whether counters are independent per model/index. A 14-point credit alone does not guarantee compliance after lot/width scaling. This decision must not impose limits on Models 5/6. Blocks final Model 4 risk activation; strategy calculation/replay infrastructure can proceed.

## D05 — Which Model 2 controls carry into the new policy?

Trial §9 says NIFTY behavior does not change. Existing Model 2 has daily/monthly eligibility counters, a pause after consecutive losses and a VIX-jump emergency exit. The new trial explicitly changes feed recovery and permits models side by side, but does not restate how all inherited controls interact.

Confirm the expanded Model 2 **daily/monthly/streak scope and VIX-jump emergency rule/priority**. Preserve the legacy historical settings and existing NIFTY filters until explicit overrides are recorded. New automatic feed recovery is already specified; no separate permission is needed for that versioned override. Blocks only affected expanded Model 2 control activation.

## D06 — What Model 2 filters apply to the other indices?

Trial §4 scales Models 4/5/6 minimum credits but gives no Model 2 equivalent. Model 2 currently requires 12 points, VIX≤28 and assumed-margin eligibility. Disabling only the explicit maximum-loss check while retaining an implicit margin-based maximum-loss rejection could defeat the new other-index decision.

Specify **Model 2 minimum credit on Sensex/Bank Nifty**, whether the VIX≤28 check uses raw or Bank Nifty-adjusted VIX, and which **assumed-margin checks** remain for those paper entries. Blocks Model 2 entries on the two new indices, not their feeds, calendars or other models.

## Already resolved by explicit newer text

- Models run side by side; no model-slot decision remains for this paper scope.
- Models 5/6 have no rupee loss limits; older kill-switch exceptions do not reintroduce them indirectly.
- The new policy automatically resumes after 30 healthy seconds and attempts due exits. Keep manual-resume behavior on old sessions.
- Shadows have hypothetical decision/position records for measurement (§15), without additional primary cash or exposure (§11). This is record keeping, not a new primary model.

## Engineering/access dependencies, not trading questions

Docker-socket access for the full baseline check; read-only Upstox BSE F&O entitlement/subscription-capacity checks; verified official settlement samples and mapping; 5–10 trading-day feed measurement and approval of the counted policy; matching exchange-data backtests for the new indices. These do not require invented trading defaults or block independent engineering.
