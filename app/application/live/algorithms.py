"""Persist version identities for the synthetic live adapter."""

from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db.models.algorithms import Algorithm, AlgorithmVersion
from app.domain.live.algorithm import State, TrialContext
from app.domain.live.errors import LiveDomainError
from app.domain.live.fixture_algorithm import FixtureAlgorithm
from app.domain.live.registry import resolve_algorithm
from app.domain.live.values import canonical_hash

_DESCRIPTOR = FixtureAlgorithm.descriptor
_SCHEMA_VERSION = 1


def context_for_fixture_version(version: AlgorithmVersion, *, mode: str) -> TrialContext:
    details = version.creator_context
    if (
        version.archived
        or version.algorithm_key != _DESCRIPTOR.key
        or version.code_version != _DESCRIPTOR.code_version
        or version.schema_version != _SCHEMA_VERSION
        or details.get("adapter_version") != _DESCRIPTOR.adapter_version
        or details.get("artifact_digest") != _DESCRIPTOR.artifact_digest
        or details.get("fixture_only") != "true"
    ):
        raise LiveDomainError("Saved parameter version does not match the exact fixture adapter")
    context = TrialContext(
        version.id,
        State.freeze(_DESCRIPTOR.parameter_schema, version.parameters),
        True,
        mode,
    )
    resolve_algorithm(_DESCRIPTOR.identity, context).initialize(context)
    return context


def sync_fixture_metadata(session: Session) -> Algorithm:
    schema_hash = canonical_hash(
        {
            "schema": _DESCRIPTOR.parameter_schema,
            "parameters": {},
        }
    )
    session.execute(
        insert(Algorithm)
        .values(
            key=_DESCRIPTOR.key,
            display_name="Live synthetic fixture",
            description="Synthetic live strategy interface fixture",
            code_version=_DESCRIPTOR.code_version,
            schema_version=_SCHEMA_VERSION,
            schema_hash=schema_hash,
            active=False,
            supported_modes=sorted(_DESCRIPTOR.supported_modes),
            required_capabilities=["SYNTHETIC_JOURNAL"],
        )
        .on_conflict_do_nothing(index_elements=[Algorithm.key])
    )
    row = session.execute(
        select(Algorithm).where(Algorithm.key == _DESCRIPTOR.key).with_for_update()
    ).scalar_one()
    if row.active or row.code_version != _DESCRIPTOR.code_version or row.schema_hash != schema_hash:
        raise LiveDomainError("Saved fixture catalog metadata has a conflicting identity")
    return row


def create_fixture_version(
    session: Session,
    *,
    name: str,
    parameters: dict[str, Any],
    parent_id: UUID | None = None,
    notes: str | None = None,
) -> AlgorithmVersion:
    """Validate and allocate a new immutable version under the catalog row lock."""
    if not 1 <= len(name.strip()) <= 200:
        raise LiveDomainError("Fixture parameter version requires a name")
    catalog = sync_fixture_metadata(session)
    if parent_id is not None:
        parent = session.get(AlgorithmVersion, parent_id)
        if parent is None:
            raise LiveDomainError("Fixture parameter parent is missing")
        context_for_fixture_version(parent, mode="SHADOW")
    number = session.scalar(
        select(func.max(AlgorithmVersion.version_number)).where(
            AlgorithmVersion.algorithm_key == catalog.key
        )
    )
    version = AlgorithmVersion(
        id=uuid4(),
        algorithm_key=catalog.key,
        version_number=(number or 0) + 1,
        name=name.strip(),
        notes=notes,
        code_version=catalog.code_version,
        schema_version=_SCHEMA_VERSION,
        parameters=parameters,
        parent_version_id=parent_id,
        archived=False,
        creator_context={
            "fixture_only": "true",
            "adapter_version": _DESCRIPTOR.adapter_version,
            "artifact_digest": _DESCRIPTOR.artifact_digest,
        },
    )
    context_for_fixture_version(version, mode="SHADOW")
    session.add(version)
    session.flush()
    return version
