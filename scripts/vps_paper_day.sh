#!/usr/bin/env bash
# Paper-trading day on the VPS, run from this Mac (pretend money only; never real orders).
#
#   scripts/vps_paper_day.sh start "Your Name"  # each trading morning, before 9:15 IST
#   scripts/vps_paper_day.sh status
#   scripts/vps_paper_day.sh save               # after 3:30 pm: copies the day's logs here
#   scripts/vps_paper_day.sh stop               # stops the live price runtime (data kept)
#
# Upstox sign-in happens on this Mac (the API key stays here); only the day's access
# token is copied to the server, readable by root only.
set -euo pipefail
cd "$(dirname "$0")/.."

HOST=${STOCKBOT_VPS:-hostinger-vps}
PY=.venv/bin/python
OWNER=local-mvp-user
DAY=$(TZ=Asia/Kolkata date +%F)
TOKEN=data/credentials/upstox-token.json
REMOTE_TOKEN=/opt/stockbot/secrets/upstox-token.json
COMPOSE='docker compose --env-file /opt/stockbot/research.env -f /opt/stockbot/backend/deploy/compose.yaml --profile live-trials'
RUN_ONCE="$COMPOSE run --rm --no-deps -T live-runtime"

say() { printf '\n== %s\n' "$*"; }
remote() { ssh -o BatchMode=yes "$HOST" "$@"; }

case "${1:-}" in
start)
  NAME=${2:-}
  [[ ${#NAME} -ge 2 ]] || { echo 'Usage: scripts/vps_paper_day.sh start "Your Name"'; exit 2; }

  say "1/4 Upstox sign-in (tokens expire every morning)"
  if $PY -m scripts.check_upstox_connection 2>/dev/null | grep -q '"exchange_status"'; then
    echo "Today's Upstox sign-in already works."
  else
    $PY -m app.cli.upstox_login
    $PY -m scripts.check_upstox_connection
  fi

  say "2/4 Copy today's Upstox token to the server"
  remote "install -d -m 700 /opt/stockbot/secrets && cat > $REMOTE_TOKEN.tmp && chmod 600 $REMOTE_TOKEN.tmp && mv -f $REMOTE_TOKEN.tmp $REMOTE_TOKEN" <"$TOKEN"
  echo "Token copied."

  say "3/4 Live price runtime"
  remote "$COMPOSE up -d --no-deps live-runtime && $COMPOSE ps live-runtime --format '{{.Name}} {{.Status}}'"

  say "4/4 Today's NIFTY setup and your approval (partner rules of 5 Dec 2026)"
  remote "$RUN_ONCE python -m app.cli.prepare_option_market prepare --owner $OWNER --index NIFTY \
    --spot-key 'NSE_INDEX|Nifty 50' --vix-key 'NSE_INDEX|India VIX' --tick-factor 0.01 \
    --tick-reference 'Upstox option-contracts tick_size is in paise; NSE index option tick 0.05'"
  remote "$RUN_ONCE python -m app.cli.approve_option_policies --owner $OWNER --index NIFTY \
    --approved-by $(printf %q "$NAME")"

  say "Ready"
  echo "Open the website, choose NIFTY, and start each model for the nearest expiry."
  echo "Models 2 and 6 enter at 3:20 pm the day before expiry; Models 4 and 5 at 9:20 am on expiry day."
  ;;
status)
  remote "$COMPOSE ps --format '{{.Name}} {{.Status}}'; curl -s http://127.0.0.1:18080/ready; echo; $COMPOSE logs --tail 5 live-runtime"
  ;;
save)
  mkdir -p "data/paper-logs/$DAY"
  remote "set -e; dir=/opt/stockbot/paper-logs/$DAY; install -d -m 700 \$dir
    for t in \$(docker exec stockbot-postgres-1 psql -U stockbot -d stockbot -At -c \"SELECT session_id FROM option_strategy_instances WHERE owner = '$OWNER'\"); do
      if $RUN_ONCE python -m app.cli.export_option_day --trial-id \$t --owner $OWNER --day $DAY > \$dir/trial-\$t.csv 2>/dev/null; then echo saved \$t; else rm -f \$dir/trial-\$t.csv; echo skipped \$t; fi
    done"
  scp -q -o BatchMode=yes "$HOST:/opt/stockbot/paper-logs/$DAY/*.csv" "data/paper-logs/$DAY/" 2>/dev/null || true
  echo "Copied to data/paper-logs/$DAY (everything also stays in the server database)."
  ;;
stop)
  remote "$COMPOSE stop -t 12 live-runtime"
  ;;
*) sed -n 2,10p "$0"; exit 2 ;;
esac
