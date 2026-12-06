"""Daily Upstox sign-in: turn the code from Upstox's login page into the private token file.

Upstox tokens expire every day (around 3:30 am IST), so run this each trading morning.
You sign in on Upstox's own page; this command never sees your password. It reads the
API key/secret and redirect URI from the private .env and never prints the token.
"""

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from app.core.config import get_settings

DIALOG = "https://api.upstox.com/v2/login/authorization/dialog"
TOKEN = "https://api.upstox.com/v2/login/authorization/token"


def env_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def extract_code(text: str) -> str:
    text = text.strip()
    if "code=" in text:
        codes = parse_qs(urlparse(text).query).get("code") or parse_qs(text).get("code")
        if codes:
            return codes[0]
    if not text or any(c.isspace() for c in text):
        raise ValueError("Paste the full address Upstox sent you to, or just the code")
    return text


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--code", help="Code or full redirect address (otherwise prompted)")
    args = parser.parse_args()
    env = env_values(args.env_file)
    try:
        client_id = env["UPSTOX_API_KEY"]
        secret = env["UPSTOX_API_SECRET"]
        redirect = env["UPSTOX_REDIRECT_URI"]
    except KeyError as exc:
        print(json.dumps({"status": "MISSING_SETTING", "setting": exc.args[0]}))
        return 1
    target = get_settings().upstox_token_file
    if target is None:
        print(json.dumps({"status": "MISSING_SETTING", "setting": "UPSTOX_TOKEN_FILE"}))
        return 1
    url = f"{DIALOG}?{urlencode({'response_type': 'code', 'client_id': client_id, 'redirect_uri': redirect})}"
    if args.code is None:
        print("1. Open this link and sign in to Upstox:\n")
        print(f"   {url}\n")
        print("2. After signing in, copy the full address from the browser bar and paste it here.")
        pasted = input("Address or code: ")
    else:
        pasted = args.code
    try:
        code = extract_code(pasted)
    except ValueError as exc:
        print(json.dumps({"status": "BAD_INPUT", "reason": str(exc)}))
        return 1
    try:
        response = httpx.post(
            TOKEN,
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": secret,
                "redirect_uri": redirect,
                "grant_type": "authorization_code",
            },
            headers={"Accept": "application/json"},
            timeout=15,
            trust_env=False,
        )
    except httpx.HTTPError:
        print(json.dumps({"status": "UPSTOX_UNREACHABLE"}))
        return 1
    body = (
        response.json()
        if response.headers.get("content-type", "").startswith("application/json")
        else {}
    )
    token = body.get("access_token") if isinstance(body, dict) else None
    if response.status_code != 200 or not isinstance(token, str) or not token:
        # Upstox error codes only; never echo request values.
        errors = body.get("errors") if isinstance(body, dict) else None
        codes = [e.get("errorCode") for e in errors or [] if isinstance(e, dict)]
        print(
            json.dumps({"status": "LOGIN_REJECTED", "http": response.status_code, "codes": codes})
        )
        return 1
    target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({"access_token": token, "issued_at": datetime.now(UTC).isoformat()}, handle)
    os.replace(temporary, target)
    print(json.dumps({"status": "TOKEN_SAVED", "file": str(target)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
