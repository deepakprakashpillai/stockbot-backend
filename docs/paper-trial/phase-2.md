# Phase 2 — Shared strategy state and dispatch

24 November 2026. Implementation and available local verification are complete in the existing backend working tree. PostgreSQL verification remains pending Docker access; this is not a completed live-feed trial or activation of Models 4–6.

## Implemented

- `app/domain/live/option_strategy.py`: immutable model/index/configuration/owner/expiry identities; exact adapter and policy hashes; protected two- and four-leg baskets; current position projections, basket requests and causal versioned checkpoints. An entry request does not create a simulated fill or change cash.
- `app/db/models/option_strategy.py` and migration `20261124_21`: additive bindings to existing `live_trial_sessions`; primary-cycle and shadow-configuration duplicate guards; immutable identity records and a downgrade guard that refuses to discard saved bindings. Existing sessions are not rewritten.
- `app/db/repositories/option_strategy.py`: explicit binding to a new session, verified readback and owner/model/index-scoped unresolved blocking. Shadow configurations remain independent of primary positions.
- `app/infrastructure/live/option_runtime.py`: reads committed inputs from the existing PostgreSQL journal, evaluates each strategy in its own transaction, and commits through the existing fenced checkpoint/decision repository. Reducer/validation failures pause the affected instance with an audit event; database/lease failures still reach the capture supervisor.
- `app/live_runtime.py`: expanded dispatch is called on the normal non-fixture runtime path. Expanded command barriers are handled before legacy Model 2 command routing. Market inputs can be seen by all bound strategies.
- Existing command capacity checks now use owner/model/index scope for expanded sessions, adding configuration for shadows. Legacy sessions retain their existing capacity policy.
- Exact, explicitly supplied controlled adapters can start through persisted command barriers for verification. Unknown adapters and non-fixture expanded starts are rejected. Pause/stop keep checkpoint and trial cursors synchronized; a held position cannot be silently discarded on stop.

No production adapter is registered in `EXPANDED_ADAPTERS`. Expanded real-feed preflight and recovery deliberately remain unavailable until their later phases implement the required market qualification and recovery rules. Existing Model 2 historical identities, adapter, source contracts and saved results remain unchanged.

## Verification

The complete suite was rerun after the final two changes (invalid-checkpoint command rejection and suppression of empty decision rows): **760 passed, 33 PostgreSQL-dependent skips, 1 existing Starlette/httpx warning in 10.96 seconds**, exit 0. Changed-file Ruff checks passed; mypy passed on all seven changed application modules. Skips are not passes.

New tests:

- `tests/live/test_option_strategy.py`: 28 deterministic reducer/basket/checkpoint checks.
- `tests/live/test_option_strategy_restore.py`: 11 saved-identity/projection readback and tamper checks.
- `tests/live/test_option_strategy_postgres.py`: shared-stream independent sessions, redelivery/readback, sibling failure containment and refusal to start an unregistered adapter. These require PostgreSQL and are not counted as passes when skipped.

Commands from the backend directory:

```bash
rtk proxy .venv/bin/python -m pytest -ra --tb=short
```

Changed Python files are checked with Ruff and mypy. Static SQL generation for the new migration was also run successfully:

```bash
rtk proxy .venv/bin/alembic upgrade 20261121_20:20261124_21 --sql
```

SQL generation does not prove PostgreSQL execution, trigger behavior or rollback safety. No migration was applied to an existing database. The existing single verification entry point applies migrations to disposable PostgreSQL and includes the new tests in the full suite:

```bash
rtk proxy bash scripts/check_model2_postgres.sh
```

The observed Docker blocker was socket permission denied, not proof that Docker Desktop was stopped. No existing database or saved trading data was used as a substitute.

Final recheck status: available local checks passed and saved after reconnection. PostgreSQL-specific execution and migration guards remain unverified in this environment.

## Remaining scope

Phase 2's structural foundation is implemented, but its PostgreSQL evidence is pending. This is not yet a usable multi-model paper trading product. Candidate contract preparation, multi-index subscriptions and schedule timers belong to Phase 3; generalized simulated fills/accounting to Phase 4; actual strategy adapters to Phase 5; official settlement and automatic recovery to Phase 6. Public setup/preflight/API selection and frontend handoff are completed in Phase 9.

The six Phase 1 trading decisions remain open. Their defaults were not invented. Independent [Phase 3 groundwork](phase-3.md) has now started while those decisions and PostgreSQL access remain pending.
