"""Verify L7 Redis authentication loss using isolated Redis and PostgreSQL services."""

import json
import os
import signal
from decimal import Decimal
from select import select
from socket import create_connection
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Event, Thread
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app.core.config import Settings
from app.main import create_app
from scripts.verify_live_runtime import prepare_fixture_definition, run_process, wait_for


class RedisRelay(ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, upstream: tuple[str, int]) -> None:
        self.upstream = upstream
        self.outage = Event()
        super().__init__(("127.0.0.1", 0), RelayRequest)


class RelayRequest(BaseRequestHandler):
    server: RedisRelay

    def handle(self) -> None:
        if self.server.outage.is_set():
            return
        try:
            with create_connection(self.server.upstream, timeout=1) as upstream:
                peers = {self.request: upstream, upstream: self.request}
                while not self.server.outage.is_set():
                    readable, _, _ = select(list(peers), [], [], 0.05)
                    for source in readable:
                        if self.server.outage.is_set():
                            return
                        data = source.recv(64 * 1024)
                        if not data:
                            return
                        peers[source].sendall(data)
        except OSError:
            return  # Closing either side simulates a lost connection for the real client.


def verify(redis_url: str, database_url: str) -> dict[str, object]:
    address = urlsplit(redis_url)
    if address.scheme != "redis" or address.hostname != "127.0.0.1" or address.username:
        raise ValueError("Use an isolated, unauthenticated Redis service on loopback")
    definition = prepare_fixture_definition()
    with RedisRelay((address.hostname, address.port or 6379)) as relay:
        port = relay.server_address[1]
        run_key = uuid4().hex
        settings = Settings(
            environment="test",
            database_url=database_url,
            realtime_redis_url=f"redis://127.0.0.1:{port}{address.path}",
            realtime_key_prefix=f"stockbot:redis-outage:{run_key}",
            stockbot_local_access_key=f"test-fixture-{run_key}",
            authentication_required=True,
            live_data_enabled=True,
            live_trials_enabled=True,
            live_paper_enabled=True,
            dependency_timeout_seconds=0.2,
        )
        app = create_app(settings=settings)
        engine = create_engine(database_url, isolation_level="AUTOCOMMIT")
        thread = Thread(target=relay.serve_forever, daemon=True)
        thread.start()
        try:
            with TestClient(app, headers={"Origin": settings.cors_origins[0]}) as client:
                login = client.post(
                    "/api/v1/auth/session", json={"access_key": settings.stockbot_local_access_key}
                )
                assert login.status_code == 200, login.text
                base = "/api/v1/live-trials"
                created = client.post(base, json=definition, headers={"Idempotency-Key": run_key})
                assert created.status_code == 201, created.text
                trial = created.json()
                trial_id = UUID(trial["id"])
                path = f"{base}/{trial_id}"
                assert client.get(f"{path}/report").status_code == 200
                start = client.post(
                    f"{path}/commands",
                    json={"command": "START", "expected_revision": trial["revision"]},
                    headers={"Idempotency-Key": f"{run_key}-start"},
                )
                assert start.status_code == 202 and start.json()["status"] == "PENDING", start.text

                relay.outage.set()
                blocked = client.get(f"{path}/report")
                assert blocked.status_code == 503, blocked.text
                assert blocked.json()["error"]["code"] == "SECURITY_DEPENDENCY_UNAVAILABLE"

                with engine.connect() as connection:

                    def saved_evidence() -> tuple[object, ...]:
                        row = connection.execute(
                            text("""
                            SELECT a.cash, count(p.id), COALESCE(sum(p.realized_net), 0),
                              (SELECT count(*) FROM live_decisions d WHERE d.session_id=a.session_id),
                              (SELECT count(*) FROM paper_ledger_entries l
                               WHERE l.session_id=a.session_id),
                              (SELECT sum(l.amount) FROM paper_ledger_entries l
                               WHERE l.session_id=a.session_id)
                            FROM paper_accounts a LEFT JOIN paper_positions p
                              ON p.session_id=a.session_id AND p.status='CLOSED'
                            WHERE a.session_id=:trial GROUP BY a.session_id, a.cash
                            """),
                            {"trial": trial_id},
                        ).one_or_none()
                        return tuple(row) if row is not None else ()

                    expected = (Decimal("10140"), 1, Decimal("140"), 2, 6, Decimal("140"))

                    def verify_during_outage() -> None:
                        wait_for(lambda: saved_evidence() == expected)
                        pause = client.post(
                            f"{path}/commands",
                            json={"command": "PAUSE", "expected_revision": trial["revision"]},
                            headers={"Idempotency-Key": f"{run_key}-pause"},
                        )
                        assert pause.status_code == 503, pause.text
                        assert pause.json()["error"]["code"] == "SECURITY_DEPENDENCY_UNAVAILABLE"

                    stopped = run_process(connection, signal.SIGTERM, exercise=verify_during_outage)
                    assert stopped["finalized"] and stopped["status"] == "OPERATOR_SHUTDOWN"
                    assert saved_evidence() == expected
                    state = connection.execute(
                        text("SELECT state FROM live_trial_sessions WHERE id=:trial"),
                        {"trial": trial_id},
                    ).scalar_one()
                    assert state == "PAUSED"
                    return {
                        "trial_id": str(trial_id),
                        "auth_during_outage": blocked.status_code,
                        "operator_stop": stopped["status"],
                        "trial_state": state,
                        "ending_cash": str(expected[0]),
                        "saved_decisions": expected[3],
                        "ledger_entries": expected[4],
                    }
        finally:
            engine.dispose()
            app.state.session_factory.kw["bind"].dispose()
            relay.shutdown()
            thread.join(timeout=2)


if __name__ == "__main__":
    print(
        json.dumps(
            verify(os.environ["STOCKBOT_TEST_REDIS_URL"], os.environ["STOCKBOT_TEST_DATABASE_URL"])
        )
    )
