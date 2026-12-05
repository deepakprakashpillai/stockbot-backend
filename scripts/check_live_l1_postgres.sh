#!/usr/bin/env bash
# Isolated local L1 PostgreSQL checks. Creates new test containers; never removes them.
set -euo pipefail
cd "$(dirname "$0")/.."

if ! docker info >/dev/null; then
  printf '%s\n' 'This terminal needs access to Docker. Run this script from your Mac terminal with Docker Desktop open.' >&2
  exit 1
fi
if ! command -v uv >/dev/null 2>&1; then
  printf '%s\n' 'The uv command is not available in this terminal.' >&2
  exit 1
fi

run_id="$(date +%Y%m%d%H%M%S)-$$"
test_container="stockbot-l1-test-${run_id}"
migration_container="stockbot-l1-migration-${run_id}"
printf 'Creating test containers: %s and %s\n' "$test_container" "$migration_container"
for name in "$test_container" "$migration_container"; do
  docker run -d --name "$name" \
    -e POSTGRES_USER=stockbot_test \
    -e POSTGRES_PASSWORD=stockbot_test_only \
    -e POSTGRES_DB=stockbot_test \
    -p 127.0.0.1::5432 postgres:17-alpine >/dev/null
  ready=0
  for attempt in {1..60}; do
    if docker exec "$name" pg_isready -U stockbot_test -d stockbot_test >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 1
  done
  if [ "$ready" -ne 1 ]; then
    printf 'PostgreSQL did not become ready in %s.\n' "$name" >&2
    exit 1
  fi
done

test_port="$(docker port "$test_container" 5432/tcp | head -n 1 | awk -F: '{print $NF}')"
migration_port="$(docker port "$migration_container" 5432/tcp | head -n 1 | awk -F: '{print $NF}')"
if [[ ! "$test_port" =~ ^[0-9]+$ || ! "$migration_port" =~ ^[0-9]+$ ]]; then
  printf '%s\n' 'Could not determine the test database ports.' >&2
  exit 1
fi
export STOCKBOT_TEST_DATABASE_URL="postgresql+psycopg://stockbot_test:stockbot_test_only@127.0.0.1:${test_port}/stockbot_test"
migration_database_url="postgresql+psycopg://stockbot_test:stockbot_test_only@127.0.0.1:${migration_port}/stockbot_test"

printf '\n%s\n' 'Checking migration from the previous revision...'
DATABASE_URL="$migration_database_url" uv run alembic upgrade 20261117_16
# Synthetic legacy row checks that an existing record survives the new revision.
docker exec "$migration_container" psql -v ON_ERROR_STOP=1 -U stockbot_test -d stockbot_test \
  -c "INSERT INTO datasets (id, name) VALUES ('00000000-0000-0000-0000-000000000001', 'L1 synthetic legacy fixture')" >/dev/null
DATABASE_URL="$migration_database_url" uv run alembic upgrade head
legacy_count="$(docker exec "$migration_container" psql -U stockbot_test -d stockbot_test -At \
  -c "SELECT count(*) FROM datasets WHERE id='00000000-0000-0000-0000-000000000001' AND name='L1 synthetic legacy fixture'")"
if [ "$legacy_count" != 1 ]; then
  printf '%s\n' 'Legacy fixture did not survive migration.' >&2
  exit 1
fi
printf '%s\n' 'Legacy fixture survived migration.'
DATABASE_URL="$migration_database_url" uv run python -m scripts.verify_live_migration_guards
printf '\n%s\n' 'Checking the empty migration round trip...'
DATABASE_URL="$migration_database_url" uv run alembic downgrade 20261117_16
DATABASE_URL="$migration_database_url" uv run alembic upgrade head
printf '\n%s\n' 'Checking a fresh database upgrade...'
docker exec "$migration_container" createdb -U stockbot_test stockbot_fresh_test
fresh_database_url="postgresql+psycopg://stockbot_test:stockbot_test_only@127.0.0.1:${migration_port}/stockbot_fresh_test"
DATABASE_URL="$fresh_database_url" uv run alembic upgrade head
printf '\n%s\n' 'Checking live runtime shutdown and recovery in the disposable database...'
coverage_dir="$(mktemp -d "${TMPDIR:-/tmp}/stockbot-live-coverage.XXXXXX")"
export COVERAGE_FILE="$coverage_dir/.coverage"
STOCKBOT_TEST_DATABASE_URL="$fresh_database_url" uv run python -m scripts.verify_live_runtime
printf '\n%s\n' 'Running the backend suite with PostgreSQL, including live trials and historical research...'
uv run coverage run --parallel-mode -m pytest -ra
uv run coverage combine --keep "$coverage_dir"
uv run coverage report
printf 'Coverage data saved at %s\n' "$COVERAGE_FILE"
printf '\n%s\n' 'Checks completed. Copy all output and share it in this chat.'
printf '%s\n' 'The test containers have been left in place; no existing databases were changed.'
