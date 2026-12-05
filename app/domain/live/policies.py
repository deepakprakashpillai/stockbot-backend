"""Immutable policy snapshots without strategy or fill defaults."""

import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from app.domain.live.errors import LiveDomainError
from app.domain.live.values import canonical_hash, canonical_json


class PolicyKind(StrEnum):
    PAPER = "PAPER"
    FEATURE = "FEATURE"
    INSTRUMENT_MANIFEST = "INSTRUMENT_MANIFEST"
    CALENDAR = "CALENDAR"


@dataclass(frozen=True, slots=True)
class PolicySnapshot:
    kind: PolicyKind
    version: str
    body_json: bytes
    body_hash: str
    fixture_only: bool

    def __post_init__(self) -> None:
        if (
            not isinstance(self.kind, PolicyKind)
            or not isinstance(self.version, str)
            or not self.version.strip()
        ):
            raise LiveDomainError("Policy kind and version are required")
        if not isinstance(self.fixture_only, bool) or not isinstance(self.body_json, bytes):
            raise LiveDomainError("Invalid immutable policy snapshot")
        try:
            body = json.loads(self.body_json)
            valid = isinstance(body, dict) and canonical_json(body) == self.body_json
        except (ValueError, TypeError, UnicodeDecodeError):
            valid = False
        if not valid or hashlib.sha256(self.body_json).hexdigest() != self.body_hash:
            raise LiveDomainError("Policy body or hash is invalid")

    @classmethod
    def create(
        cls, *, kind: PolicyKind, version: str, body: dict[str, Any], fixture_only: bool
    ) -> "PolicySnapshot":
        if not isinstance(kind, PolicyKind) or not version.strip():
            raise LiveDomainError("Policy kind and version are required")
        if not isinstance(fixture_only, bool):
            raise LiveDomainError("fixture_only must be a boolean")
        return cls(kind, version, canonical_json(body), canonical_hash(body), fixture_only)

    def require_kind(self, expected: PolicyKind) -> None:
        if self.kind != expected:
            raise LiveDomainError(f"Expected {expected} policy, got {self.kind}")
