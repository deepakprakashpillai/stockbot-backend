#!/usr/bin/env bash
# Paper-trading day helper (pretend money only; never sends real orders).
#
#   scripts/paper_day.sh start "Your Name"   # each trading morning, before 9:15 IST
#   scripts/paper_day.sh status
#   scripts/paper_day.sh save                # after 3:30 pm: saves the day's logs
#   scripts/paper_day.sh stop                # stops backend + live runtime (data is kept)
set -euo pipefail
cd "$(dirname "$0")/.."

PY=.venv/bin/python
OWNER=local-mvp-user
DAY=$(TZ=Asia/Kolkata date +%F)
LOGS="data/paper-logs/$DAY"
RUN=data/paper-logs/.run
COMPOSE=(docker compose -f compose.yaml -f compose.local-ports.yaml)
export LIVE_DATA_ENABLED=true LIVE_TRIALS_ENABLED=true LIVE_PAPER_ENABLED=true
# NIFTY needs about 170 option prices at once; Upstox "full" mode allows far more.
export OPTION_MAX_INSTRUMENTS=300

say() { printf '\n== %s\n' "$*"; }
running() { [[ -f "$RUN/$1.pid" ]] && kill -0 "$(cat "$RUN/$1.pid")" 2>/dev/null; }

start_bg() { # name, command...
  local name=$1; shift
  if running "$name"; then echo "$name already running"; return; fi
  nohup "$@" >>"$LOGS/$name.log" 2>&1 &
  echo $! >"$RUN/$name.pid"
  echo "$name started (log: $LOGS/$name.log)"
}

stop_all() {
  for name in runtime api; do
    if running "$name"; then kill "$(cat "$RUN/$name.pid")" && echo "$name stopped"; fi
    rm -f "$RUN/$name.pid"
  done
}

case "${1:-}" in
start)
  NAME=${2:-}
  [[ ${#NAME} -ge 2 ]] || { echo 'Usage: scripts/paper_day.sh start "Your Name"'; exit 2; }
  mkdir -p "$LOGS" "$RUN"

  say "1/6 Database"
  "${COMPOSE[@]}" up -d --wait postgres redis
  .venv/bin/alembic upgrade head

  say "2/6 Upstox sign-in (tokens expire every morning)"
  if ! $PY -m scripts.check_upstox_connection 2>/dev/null | grep -q '"exchange_status"'; then
    $PY -m app.cli.upstox_login
  else
    echo "Today's Upstox sign-in already works."
  fi
  $PY -m scripts.check_upstox_connection | tee -a "$LOGS/upstox-check.log"

  say "3/6 Today's NIFTY market setup (option list, holidays, timings)"
  $PY -m app.cli.prepare_option_market prepare --owner "$OWNER" --index NIFTY \
    --spot-key "NSE_INDEX|Nifty 50" --vix-key "NSE_INDEX|India VIX" \
    --tick-factor 0.01 \
    --tick-reference "Upstox option-contracts tick_size is in paise; NSE index option tick 0.05" \
    | tee -a "$LOGS/preparation.log"

  say "4/6 Your approval of today's paper setup (partner rules of 5 Dec 2026)"
  $PY -m app.cli.approve_option_policies --owner "$OWNER" --index NIFTY \
    --approved-by "$NAME" | tee -a "$LOGS/approval.log"

  say "5/6 Backend and live price runtime"
  start_bg api .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
  start_bg runtime $PY -m app.cli.supervise_live_runtime
  for _ in $(seq 1 30); do curl -sf http://127.0.0.1:8000/ready >/dev/null && break; sleep 1; done
  curl -s http://127.0.0.1:8000/ready; echo

  say "6/6 Next"
  echo "Website:  cd ../stockBOT-frontend && npm run dev   (then open http://localhost:5173)"
  echo "In the website, create and start each NIFTY model you want to test for today's expiry."
  echo "Models 2 and 6 enter at 3:20 pm on the day before expiry; Models 4 and 5 at 9:20 am on expiry day."
  echo "Logs today: $LOGS   (run 'scripts/paper_day.sh save' after the close)"
  ;;
status)
  for name in api runtime; do running "$name" && echo "$name: running" || echo "$name: stopped"; done
  curl -s http://127.0.0.1:8000/ready || echo "backend not answering"; echo
  [[ -f "$LOGS/runtime.log" ]] && tail -n 5 "$LOGS/runtime.log"
  ;;
save)
  mkdir -p "$LOGS"
  "${COMPOSE[@]}" exec -T postgres psql -U stockbot -d stockbot -At -c \
    "SELECT session_id FROM option_strategy_instances WHERE owner = '$OWNER'" |
    while read -r trial; do
      [[ -n "$trial" ]] || continue
      if $PY -m app.cli.export_option_day --trial-id "$trial" --owner "$OWNER" --day "$DAY" \
        >"$LOGS/trial-$trial.csv" 2>>"$LOGS/save-errors.log"; then
        echo "saved $LOGS/trial-$trial.csv"
      else
        rm -f "$LOGS/trial-$trial.csv"; echo "could not save $trial (see save-errors.log)"
      fi
    done
  echo "Everything is also kept in the database; this folder is a copy for review: $LOGS"
  ;;
stop) stop_all ;;
*) sed -n 2,8p "$0"; exit 2 ;;
esac
