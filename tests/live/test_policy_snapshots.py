from datetime import UTC, datetime

import pytest

from app.application.live.snapshots import validate_policy_snapshot
from app.db.models.live import LivePolicy
from app.domain.live.errors import LiveDomainError
from app.domain.live.policies import PolicyKind
from app.domain.live.values import canonical_hash


def policy():
    body = {"source": "SYNTHETIC_FIXTURE"}
    return LivePolicy(
        kind="PAPER",
        version="fixture-1",
        body=body,
        body_hash=canonical_hash(body),
        fixture_only=True,
    )


def test_policy_must_match_kind_and_hash() -> None:
    item = policy()
    validate_policy_snapshot(item, expected_kind=PolicyKind.PAPER, fixture_algorithm=True)
    with pytest.raises(LiveDomainError, match="Expected"):
        validate_policy_snapshot(item, expected_kind=PolicyKind.FEATURE, fixture_algorithm=True)
    item.body = {"changed": True}
    with pytest.raises(LiveDomainError, match="hash"):
        validate_policy_snapshot(item, expected_kind=PolicyKind.PAPER, fixture_algorithm=True)


def test_real_algorithm_needs_nonfixture_approved_policy() -> None:
    item = policy()
    with pytest.raises(LiveDomainError, match="Fixture policy"):
        validate_policy_snapshot(item, expected_kind=PolicyKind.PAPER, fixture_algorithm=False)
    item.fixture_only = False
    with pytest.raises(LiveDomainError, match="approval evidence"):
        validate_policy_snapshot(item, expected_kind=PolicyKind.PAPER, fixture_algorithm=False)
    item.approval_identity = "fixture approval identity"
    item.approval_source = "fixture approval source"
    item.approval_at = datetime(2026, 1, 1, tzinfo=UTC)
    validate_policy_snapshot(item, expected_kind=PolicyKind.PAPER, fixture_algorithm=False)
