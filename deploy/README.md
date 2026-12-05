# Private research VPS preparation

This Compose file runs the private research installation. It
keeps the API, worker, frontend, PostgreSQL, Redis, and market data separate
from other applications. Only the API and frontend bind to loopback; an HTTPS
proxy must route `/api/` (including WebSockets) to port 18080 and the website
to port 18081 on a dedicated domain. Do not expose database or Redis ports.

Before use, provide a private environment file outside Git with
`BACKEND_IMAGE`, `FRONTEND_IMAGE`, `STOCKBOT_DOMAIN`, `POSTGRES_PASSWORD`, and
`STOCKBOT_LOCAL_ACCESS_KEY`. Use verified compatible image digests, a unique
random hexadecimal database password (so it is safe in the URL), and a unique
random access key of at least 32 characters. Protect the file with mode 600.
Configure TLS and registry access.
Apply migrations and sync the algorithm registry before starting traffic; keep
workers stopped during migration. Verify readiness, authenticated browser and
WebSocket access, queue recovery, dataset availability and limitations, and
record release digests. Do not overwrite another application's proxy or ports.

A push to `main` starts deployment in the affected repository. GitHub runs
its CI checks, publishes the checked image, and invokes the VPS release handler
over restricted SSH. The Actions page also supports manual runs. If the other
StockBOT deployment is holding the VPS lock, GitHub retries for up to 15 minutes.
Keep frontend and backend versions compatible. The backend
deployment stops the profiled live runtime first and checks it is down. It
then stops new API requests, waits up to 600 seconds for its worker, applies
migrations, synchronizes the registry and verifies readiness. A failed
migration can leave the API and worker stopped and requires operator attention;
the release does not automatically downgrade the database. CI success is not evidence that research results are
correct: the identified look-ahead issue remains unresolved pending partner
clarification and implementation. Live trading is outside scope.

## Live runtime preparation

The `live-trials` profile uses the same backend image reference with no
published port. Its three live feature flags are explicitly false. Releases
leave it stopped. Before a separately authorized live release, verify the VPS
uses the matching Compose file and release handler. Once real sessions can be
started, pause active sessions and confirm PAUSE has applied before release.
An interrupted runtime must recover its evidence and leave trials paused.

The runtime-only bind mount uses `STOCKBOT_UPSTOX_TOKEN_PATH` or
`/opt/stockbot/secrets/upstox-token.json`. Select an owner-readable-only file
outside the market-data volume and mount it read-only at
`/run/secrets/upstox-token.json`. Ordinary API and worker containers have no
corresponding mount. Do not render full interpolated Compose configuration
into evidence or copy a local environment file to the VPS.

The disabled profile can be checked during the isolated end-to-end pass. A
real feed and paper pilot require a separate authorization, an approved
strategy and policy, and the measured capacity and provider-use gates.
