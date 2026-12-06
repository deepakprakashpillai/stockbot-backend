#!/usr/bin/env bash
# Daily paper-trial morning step on the VPS (pretend money only; never real orders).
# Installed at /opt/stockbot/paper-morning.sh and run by root's cron on weekdays at
# 08:45 and 09:05 IST. It keeps the live price runtime up, prepares today's NIFTY data
# and records the owner's standing paper-only approval (given 2026-12-06) of that setup.
set -uo pipefail
c="docker compose --env-file /opt/stockbot/research.env -f /opt/stockbot/backend/deploy/compose.yaml --profile live-trials"
once="$c run --rm --no-deps -T live-runtime"
log=/opt/stockbot/paper-logs/morning.log
mkdir -p /opt/stockbot/paper-logs
exec 9>/opt/stockbot/paper-morning.lock
flock -n 9 || exit 0
{
  echo "== $(date -u +%FT%TZ) morning step"
  $c up -d --no-deps live-runtime
  $once python -m app.cli.prepare_option_market prepare --owner local-mvp-user --index NIFTY \
    --spot-key 'NSE_INDEX|Nifty 50' --vix-key 'NSE_INDEX|India VIX' --tick-factor 0.01 \
    --tick-reference 'Upstox option-contracts tick_size is in paise; NSE index option tick 0.05' |
    tail -1
  $once python -m app.cli.approve_option_policies --owner local-mvp-user --index NIFTY \
    --approved-by 'StockBOT owner (standing daily approval given 2026-12-06)' \
    --source 'Paper trial only. Rules: docs/partner-review/2026-12-05-expanded-paper-decisions-D01-D06.md' |
    tr -d '\n' | cut -c1-400
  echo
} >>"$log" 2>&1
