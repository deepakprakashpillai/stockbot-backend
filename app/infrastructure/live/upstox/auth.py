"""Load an explicitly configured market-data bearer without exposing it."""

import json
from pathlib import Path

from pydantic import SecretStr


class UpstoxAuthenticationError(RuntimeError):
    """Credentials are missing, unusable or rejected."""


def read_bearer(path: Path | None) -> SecretStr:
    """Read the staged JSON format only when the live process asks for it."""
    if path is None:
        raise UpstoxAuthenticationError("An Upstox token file is required")
    try:
        with path.resolve(strict=True).open("rb") as token_file:
            raw = token_file.read(16_385)
        record = json.loads(raw) if len(raw) <= 16_384 else None
    except (OSError, ValueError, RuntimeError):
        raise UpstoxAuthenticationError("The Upstox token file cannot be read") from None
    token = record.get("access_token") if isinstance(record, dict) else None
    if not isinstance(token, str) or not token or any(not 33 <= ord(c) <= 126 for c in token):
        raise UpstoxAuthenticationError("The Upstox token file contains no usable bearer")
    return SecretStr(token)
