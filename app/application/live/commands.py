"""Fixture admission and retry-safe immutable resource creation."""

from collections.abc import Callable
from typing import Any

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.application.live.algorithms import context_for_fixture_version
from app.db.models.algorithms import AlgorithmVersion
from app.db.models.live import LivePolicy
from app.db.repositories.live import CommandConflictError, create_trial
from app.domain.live.errors import LiveDomainError
from app.domain.live.fixture_algorithm import FixtureAlgorithm
from app.domain.live.paper import FixturePaperPolicy
from app.domain.live.trial import TrialMode
from app.domain.live.values import canonical_hash, canonical_json
from app.domain.model2.execution import ALGORITHM_CODE_VERSION, ALGORITHM_KEY


def fixture_preflight(session: Session, body: dict[str, Any]) -> list[str]:
    blockers = []
    version = session.get(AlgorithmVersion, body["algorithm_version_id"])
    if version is not None and version.algorithm_key == ALGORITHM_KEY:
        if version.code_version != ALGORITHM_CODE_VERSION or version.archived:
            return ["UNSUPPORTED_ALGORITHM_VERSION"]
        return [
            "MODEL2_LIVE_FEED_NOT_QUALIFIED",
            "MODEL2_LIVE_POLICY_NOT_FROZEN",
            "MODEL2_RUNTIME_START_DISABLED",
        ]
    try:
        if (
            version is None
            or body["live_adapter_version"] != FixtureAlgorithm.descriptor.adapter_version
        ):
            raise LiveDomainError("Missing exact version")
        context_for_fixture_version(version, mode=body["mode"])
    except ValueError:
        blockers.append("UNSUPPORTED_ALGORITHM_VERSION")
    expected = {
        "instrument_manifest_id": "INSTRUMENT_MANIFEST",
        "feature_policy_id": "FEATURE",
        "calendar_snapshot_id": "CALENDAR",
    }
    if body["mode"] == TrialMode.PAPER:
        expected["paper_policy_id"] = "PAPER"
        if body["starting_capital"] is None:
            blockers.append("MISSING_STARTING_CAPITAL")
    elif body["starting_capital"] is not None or body["paper_policy_id"] is not None:
        blockers.append("SHADOW_HAS_PAPER_SETTINGS")
    for field, kind in expected.items():
        policy = session.get(LivePolicy, body[field]) if body[field] else None
        if policy is None or policy.kind != kind or not policy.fixture_only:
            blockers.append(f"INVALID_{kind}")
        elif kind == "PAPER":
            try:
                FixturePaperPolicy.model_validate(policy.body)
            except ValidationError:
                blockers.append("INVALID_PAPER_POLICY_BODY")
    return blockers


def create_fixture_trial(session: Session, body: dict[str, Any]) -> dict[str, Any]:
    blockers = fixture_preflight(session, body)
    if blockers:
        raise LiveDomainError("Fixture trial definition did not pass preflight")
    descriptor = FixtureAlgorithm.descriptor
    trial = create_trial(
        session,
        mode=TrialMode(body["mode"]),
        algorithm_version_id=body["algorithm_version_id"],
        feature_policy_id=body["feature_policy_id"],
        instrument_manifest_id=body["instrument_manifest_id"],
        calendar_policy_id=body["calendar_snapshot_id"],
        paper_policy_id=body["paper_policy_id"],
        starting_capital=body["starting_capital"],
        algorithm_snapshot={
            "fixture_only": True,
            "adapter_version": descriptor.adapter_version,
            "artifact_digest": descriptor.artifact_digest,
            "name": body["name"],
            "notes": body["notes"],
            "approval_references": body["approval_references"],
        },
    )
    return {
        "id": str(trial.id),
        "state": trial.state,
        "sequence": trial.cursor,
        "revision": trial.revision,
        "definition_hash": trial.definition_hash,
        "fixture_only": True,
    }


def create_once(
    session: Session,
    *,
    principal: str,
    scope: str,
    key: str,
    request: dict[str, Any],
    create: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    identity = {"principal": principal, "scope": scope, "key": key}
    digest = canonical_hash(request)
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
        {"key": canonical_hash(identity)},
    )
    existing = (
        session.execute(
            text("""
        SELECT request_hash,response FROM live_creation_receipts
        WHERE principal=:principal AND scope=:scope AND idempotency_key=:key
    """),
            identity,
        )
        .mappings()
        .one_or_none()
    )
    if existing:
        if existing["request_hash"] != digest:
            raise CommandConflictError("Creation key was already used with different input")
        response: dict[str, Any] = existing["response"]
        return response
    response = create()
    session.execute(
        text("""
        INSERT INTO live_creation_receipts (principal,scope,idempotency_key,request_hash,response)
        VALUES (:principal,:scope,:key,:hash,CAST(:response AS jsonb))
    """),
        identity | {"hash": digest, "response": canonical_json(response).decode()},
    )
    return response
