"""Validate stored policy identity before it can be used by a trial."""

from app.db.models.live import LivePolicy
from app.domain.live.errors import LiveDomainError
from app.domain.live.policies import PolicyKind, PolicySnapshot


def validate_policy_snapshot(
    policy: LivePolicy,
    *,
    expected_kind: PolicyKind,
    fixture_algorithm: bool,
    provisional_model2: bool = False,
) -> PolicySnapshot:
    """Reject wrong kinds, mutated data and unapproved real-trial policy."""
    try:
        kind = PolicyKind(policy.kind)
    except ValueError as exc:
        raise LiveDomainError("Unknown policy kind") from exc
    snapshot = PolicySnapshot.create(
        kind=kind, version=policy.version, body=policy.body, fixture_only=policy.fixture_only
    )
    snapshot.require_kind(expected_kind)
    if snapshot.body_hash != policy.body_hash:
        raise LiveDomainError("Stored policy hash does not match its body")
    if not fixture_algorithm:
        if policy.fixture_only:
            raise LiveDomainError("Fixture policy cannot be used by a real algorithm")
        if provisional_model2 and policy.body.get("model2_provisional") is True:
            return snapshot
        if not policy.approval_identity or not policy.approval_source or policy.approval_at is None:
            raise LiveDomainError("Real trial policy is missing approval evidence")
        if policy.approval_at.tzinfo is None or policy.approval_at.utcoffset() is None:
            raise LiveDomainError("Policy approval timestamp must be timezone-aware")
    return snapshot
