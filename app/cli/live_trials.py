"""Drive fixture trials through the existing authenticated HTTP API."""

import argparse
import json
import os
import time
from getpass import getpass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx


def _base_url(value: str) -> str:
    parsed = urlsplit(value)
    local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or not (parsed.scheme == "https" or (parsed.scheme == "http" and local))
    ):
        raise ValueError("Use an HTTPS origin or localhost HTTP origin")
    return value.rstrip("/") + "/api/v1"


def _call(client: httpx.Client, method: str, path: str, **kwargs: Any) -> Any:
    response = client.request(method, path, **kwargs)
    if not response.is_success:
        raise RuntimeError(f"Request failed with HTTP {response.status_code}")
    return response.json()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--origin", default="http://localhost:5173")
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("algorithms")
    for name in ("preflight", "create"):
        child = subs.add_parser(name)
        child.add_argument("--definition", type=Path, required=True)
        if name == "create":
            child.add_argument("--idempotency-key")
    for name in ("start", "pause", "resume", "stop", "status", "decisions", "positions", "report"):
        child = subs.add_parser(name)
        child.add_argument("trial", type=UUID)
        if name in {"start", "pause", "resume", "stop"}:
            child.add_argument("--revision", type=int)
            child.add_argument("--idempotency-key")
            child.add_argument("--wait", type=int, choices=range(0, 16), default=0)
        if name == "resume":
            child.add_argument("--ack-gap", type=UUID, action="append", default=[])
        if name == "report":
            child.add_argument("--output", type=Path)
    check = subs.add_parser("command-status")
    check.add_argument("command_id", type=UUID)
    args = parser.parse_args()
    try:
        base = _base_url(args.url)
        with httpx.Client(
            base_url=base,
            headers={"Origin": args.origin},
            timeout=8,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            access_key = os.environ.get("STOCKBOT_LOCAL_ACCESS_KEY") or getpass(
                "StockBOT access key: "
            )
            _call(client, "POST", "/auth/session", json={"access_key": access_key})
            if args.command == "algorithms":
                result = _call(client, "GET", "/live-algorithms")
            elif args.command == "command-status":
                result = _call(client, "GET", f"/live-trial-commands/{args.command_id}")
            elif args.command in {"preflight", "create"}:
                with args.definition.open("rb") as source:
                    content = source.read(65_537)
                if len(content) > 65_536:
                    raise ValueError("Trial definition exceeds 64 KiB")
                path = "/live-trials" + ("/preflight" if args.command == "preflight" else "")
                headers = (
                    {"Idempotency-Key": args.idempotency_key or str(uuid4())}
                    if args.command == "create"
                    else {}
                )
                result = _call(client, "POST", path, json=json.loads(content), headers=headers)
            else:
                path = f"/live-trials/{args.trial}"
                if args.command in {"start", "pause", "resume", "stop"}:
                    revision = args.revision
                    if revision is None:
                        revision = _call(client, "GET", path)["revision"]
                    result = _call(
                        client,
                        "POST",
                        path + "/commands",
                        json={
                            "command": args.command.upper(),
                            "expected_revision": revision,
                            "acknowledged_gap_ids": [
                                str(gap) for gap in getattr(args, "ack_gap", [])
                            ],
                        },
                        headers={"Idempotency-Key": args.idempotency_key or str(uuid4())},
                    )
                    deadline = time.monotonic() + args.wait
                    while result["status"] == "PENDING" and time.monotonic() < deadline:
                        time.sleep(0.25)
                        try:
                            result = _call(client, "GET", f"/live-trial-commands/{result['id']}")
                        except (RuntimeError, httpx.HTTPError):
                            break  # Preserve the accepted command ID if status becomes unavailable.
                else:
                    result = _call(
                        client,
                        "GET",
                        path if args.command == "status" else path + "/" + args.command,
                    )
        payload = json.dumps(result, sort_keys=True, indent=2) + "\n"
        if getattr(args, "output", None):
            args.output.write_text(payload, encoding="utf-8")
        else:
            print(payload, end="")
        return 1 if isinstance(result, dict) and result.get("status") == "REJECTED" else 0
    except (OSError, ValueError, RuntimeError, httpx.HTTPError) as exc:
        parser.exit(1, f"Live-trial command failed ({type(exc).__name__}).\n")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
