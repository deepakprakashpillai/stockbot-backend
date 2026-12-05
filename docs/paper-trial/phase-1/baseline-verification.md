# Phase 1 baseline verification — 24 November 2026

## Scope and protected state

This verification was run against the existing backend working tree, including its pre-existing uncommitted implementation. No application code, strategy behavior, migrations, API contracts, runtime configuration, saved sessions, credentials or market data were changed in Phase 1. Only the expanded requirements/phase records and plan status were added or updated.

The historical Model 2 internal revision remains `2026-11-17-r1`, specification digest `755096fd04fc4fda345673e8b08685cedf3f5d82db5b8f98c7dce6c222c188fa`. Existing paper admission remains `model2-paper-v1`; its provisional paper and feature settings were not edited. The new `index-options-paper-v1-draft1` requirements identity is not loaded by admission or registered as a runtime algorithm.

[Legacy fingerprint record](../../../contracts/paper-trial/legacy-baseline-2026-11-24.json) captures 50 public files. Source PDFs/Word/partner records are separately fingerprinted by the expanded specification. The digest verification must recompute canonical JSON of the `specification` body, not hash the pretty-printed wrapper.

## Focused historical, paper and contract checks

Working directory: `stockBOT-backend`.

```bash
rtk proxy .venv/bin/python -m pytest -ra --tb=short \
  tests/model2 \
  tests/live/test_model2_basket.py \
  tests/live/test_model2_runtime_dispatch.py \
  tests/live/test_policy_snapshots.py \
  tests/test_model2_compatibility_baseline.py \
  tests/test_model2_foundation.py \
  tests/contracts
```

Result: **310 passed, 15 skipped, 1 warning in 2.27 seconds**.

The 15 skipped cases require `STOCKBOT_TEST_DATABASE_URL` and cover PostgreSQL-backed Model 2 API, migration and persistence behavior. They are not passes. The warning is the existing Starlette TestClient/httpx deprecation.

Passing coverage includes Model 2 strategy/risk/clock/market/calendar behavior, frozen specification/fixture compatibility, basket paper fills, runtime dispatch, immutable policy validation and published contract compatibility. This is focused baseline evidence, not a new full PostgreSQL lifecycle run or live-feed pilot.

## Full PostgreSQL/authenticated lifecycle check

Attempted:

```bash
rtk proxy bash scripts/check_model2_postgres.sh
```

Result: **blocked, exit 1 before any disposable container was started**. The script reported “Open Docker Desktop, wait for it to start, then run this command again.” A direct diagnostic identified the precise restriction:

```bash
rtk proxy docker info --format '{{.ServerVersion}}'
```

Result: `permission denied while trying to connect to the docker API at unix:///Users/deepakprakash/.docker/run/docker.sock`.

This does not establish that Docker Desktop is stopped; the observed cause is socket access. No sandbox override was attempted, no existing database was repurposed, and no saved trading state was touched. The full check remains pending access. When accessible, rerun the existing single script; it creates a disposable PostgreSQL instance, applies migrations, verifies synthetic and authenticated paper/recovery lifecycles, and runs the broader suite.

The handoff's earlier 747-test result remains historical evidence only. Phase 1 does not claim it was reproduced today. No deployment, real order, live-market session or counted-trial result was established.

## Requirements integrity verification

The Python integrity check completed before the workspace interruption and printed **PHASE1_REQUIREMENTS_INTEGRITY_PASSED**, exit 0. It recomputed the canonical requirements checksum, all nine source hashes and all 50 public baseline fingerprints; checked the five model/component records and six decision references, disabled activation flags, Models 5/6 no-loss-limit settings and documentation links. All matched. This note was saved after reconnecting.

Canonical specification SHA-256: `8a24ce295bc1bcd49589275a394b2325707e9d223ab889c2cfdd6608a147754b`.

On continuation, `docker info --format '{{.ServerVersion}}'` again failed with Docker-socket permission denied. Requirements/source freeze is delivered; the full PostgreSQL/authenticated lifecycle rerun remains pending. Decisions D01–D06 remain unanswered. Independent Phase 2 engineering may proceed without choosing defaults or claiming the blocked checks passed.
