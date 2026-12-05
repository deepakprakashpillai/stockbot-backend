#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

stage() {
  printf 'STOCKBOT_POSTGRES_STAGE=%s\n' "$1"
}

if [[ -n "${STOCKBOT_PHASE10_ISOLATED_DATABASE_URL:-}" ]]; then
  stage isolated_database_validation
  .venv/bin/python - <<'PY'
import os
from scripts.verify_expanded_paper import ISOLATED_DATABASE_ENV, validate_isolated_database
validate_isolated_database(os.environ[ISOLATED_DATABASE_ENV])
PY
  export STOCKBOT_TEST_DATABASE_URL="$STOCKBOT_PHASE10_ISOLATED_DATABASE_URL"
  export DATABASE_URL="$STOCKBOT_TEST_DATABASE_URL"
else
stage docker_probe
if ! docker info >/dev/null 2>&1; then
  printf '%s\n' 'Open Docker Desktop, wait for it to start, then run this command again.' >&2
  exit 1
fi
stage environment_check
if [[ ! -x .venv/bin/python || ! -x .venv/bin/alembic ]]; then
  printf '%s\n' 'The backend Python virtual environment is missing.' >&2
  exit 1
fi

container="stockbot-model2-check-$(date +%Y%m%d%H%M%S)-$$"
stage container_start
printf 'Starting disposable PostgreSQL container %s\n' "$container"
docker run -d --name "$container" \
  -e POSTGRES_USER=stockbot_test \
  -e POSTGRES_PASSWORD=stockbot_test_only \
  -e POSTGRES_DB=stockbot_test \
  -p 127.0.0.1::5432 postgres:17-alpine >/dev/null
trap 'docker stop "$container" >/dev/null || true' EXIT

ready=0
stage database_ready
for attempt in {1..60}; do
  if docker exec "$container" pg_isready -h 127.0.0.1 -U stockbot_test -d stockbot_test >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
if [[ "$ready" != 1 ]]; then
  printf 'PostgreSQL did not become ready in %s\n' "$container" >&2
  exit 1
fi

stage port_binding
binding="$(docker port "$container" 5432/tcp)"
if [[ ! "$binding" =~ ^127\.0\.0\.1:([0-9]+)$ ]]; then
  printf '%s\n' 'Could not determine the disposable PostgreSQL loopback port.' >&2
  exit 1
fi
port="${BASH_REMATCH[1]}"
export STOCKBOT_TEST_DATABASE_URL="postgresql+psycopg://stockbot_test:stockbot_test_only@127.0.0.1:${port}/stockbot_test"
export DATABASE_URL="$STOCKBOT_TEST_DATABASE_URL"
fi
export STOCKBOT_ENV=test
export LIVE_DATA_ENABLED=false LIVE_TRIALS_ENABLED=false LIVE_PAPER_ENABLED=false

printf '%s\n' 'Applying migrations to the disposable database...'
stage migrations
.venv/bin/alembic upgrade head
printf '%s\n' 'Verifying the Model 2 synthetic lifecycle and delayed exit...'
stage model2_fixture
.venv/bin/python -m scripts.verify_model2_postgres_fixture
printf '%s\n' 'Verifying authenticated Model 2 paper lifecycle and feed recovery...'
stage model2_http
.venv/bin/python -m scripts.verify_model2_http_lifecycle
printf '%s\n' 'Running PostgreSQL and backend contract tests...'
stage regression
.venv/bin/python -m pytest -ra --tb=short
printf '%s\n' 'MODEL2_POSTGRES_CHECKS_PASSED'
stage complete
