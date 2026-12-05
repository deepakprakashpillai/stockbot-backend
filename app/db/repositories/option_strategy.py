"""Expanded identities/checkpoints on the existing fenced live-session journal."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.live import LiveTrialSession
from app.db.models.option_strategy import OptionStrategyInstance
from app.domain.live.errors import LiveDomainError
from app.domain.live.option_strategy import (
    CHECKPOINT_VERSION,
    OptionCheckpoint,
    OptionStrategy,
    StrategyBinding,
    StrategyScope,
    initial_checkpoint,
)
from app.domain.live.values import canonical_hash


def bind_option_strategy(
    session: Session, trial: LiveTrialSession, binding: StrategyBinding, adapter: OptionStrategy
) -> OptionStrategyInstance:
    """Bind only a newly created, explicitly opted-in session; never relabel legacy data."""
    saved = binding.model_dump(mode="json")
    algorithm = trial.definition.get("algorithm", {})
    if (
        trial.state != "CREATED"
        or trial.cursor != 0
        or trial.checkpoint
        or trial.algorithm_version_id != binding.parameter_version_id
        or canonical_hash(trial.definition) != trial.definition_hash
        or algorithm.get("expanded_strategy") != saved
        or algorithm.get("owner") != binding.scope.owner
        or algorithm.get("fixture_only") is not binding.fixture_only
        or trial.mode != ("SHADOW" if binding.scope.shadow else "PAPER")
        or session.get(OptionStrategyInstance, trial.id) is not None
    ):
        raise LiveDomainError("Expanded binding must match a new immutable trial definition")
    checkpoint = initial_checkpoint(binding, adapter)
    instance = OptionStrategyInstance(
        session_id=trial.id,
        owner=binding.scope.owner,
        model=binding.scope.model.value,
        index_name=binding.scope.index.value,
        configuration=binding.scope.configuration,
        expiry=binding.scope.expiry,
        shadow=binding.scope.shadow,
        identity=saved,
        identity_hash=binding.digest,
    )
    session.add(instance)
    # Insert validation requires the original CREATED session. The subsequent
    # checkpoint update uses the existing monotone revision guard.
    session.flush()
    trial.checkpoint_version = CHECKPOINT_VERSION
    trial.checkpoint = checkpoint.body()
    trial.checkpoint_hash = canonical_hash(trial.checkpoint)
    trial.revision += 1
    session.flush()
    return instance


def restore_option_strategy(
    trial: LiveTrialSession, instance: OptionStrategyInstance
) -> tuple[StrategyBinding, OptionCheckpoint]:
    """Verify both immutable identity and mutable projection before resuming evaluation."""
    binding = StrategyBinding.model_validate(instance.identity)
    scope = binding.scope
    algorithm = trial.definition.get("algorithm", {})
    if (
        instance.session_id != trial.id
        or instance.identity_hash != binding.digest
        or (
            instance.owner,
            instance.model,
            instance.index_name,
            instance.configuration,
            instance.expiry,
            instance.shadow,
        )
        != (
            scope.owner,
            scope.model.value,
            scope.index.value,
            scope.configuration,
            scope.expiry,
            scope.shadow,
        )
        or trial.algorithm_version_id != binding.parameter_version_id
        or canonical_hash(trial.definition) != trial.definition_hash
        or algorithm.get("expanded_strategy") != instance.identity
        or algorithm.get("owner") != scope.owner
        or algorithm.get("fixture_only") is not binding.fixture_only
        or trial.mode != ("SHADOW" if scope.shadow else "PAPER")
        or trial.checkpoint_version != CHECKPOINT_VERSION
        or canonical_hash(trial.checkpoint) != trial.checkpoint_hash
    ):
        raise LiveDomainError("Expanded saved identity or checkpoint hash mismatch")
    checkpoint = OptionCheckpoint.model_validate(trial.checkpoint)
    if (
        checkpoint.identity_hash != binding.digest
        or checkpoint.state_schema != binding.state_schema
        or checkpoint.sequence != trial.cursor
        or (checkpoint.stream_id is not None and checkpoint.stream_id != trial.current_stream_id)
        or any(
            leg.expiry != scope.expiry
            for basket in (
                checkpoint.position.basket if checkpoint.position else None,
                checkpoint.pending_request.basket if checkpoint.pending_request else None,
            )
            if basket is not None
            for leg in basket.legs
        )
    ):
        raise LiveDomainError("Expanded checkpoint does not match its bound session")
    return binding, checkpoint


def unresolved_option_blocker(session: Session, binding: StrategyBinding) -> UUID | None:
    """Only this owner/model/index is blocked; shadow configs are independent."""
    return unresolved_option_scope_blocker(session, binding.scope)


def unresolved_option_scope_blocker(session: Session, scope: StrategyScope) -> UUID | None:
    """Apply the same unresolved boundary before a new binding exists."""
    query = (
        select(OptionStrategyInstance.session_id)
        .join(LiveTrialSession, LiveTrialSession.id == OptionStrategyInstance.session_id)
        .where(
            OptionStrategyInstance.owner == scope.owner,
            OptionStrategyInstance.model == scope.model.value,
            OptionStrategyInstance.index_name == scope.index.value,
            OptionStrategyInstance.shadow == scope.shadow,
            LiveTrialSession.checkpoint["position"]["status"].astext == "UNRESOLVED",
        )
    )
    if scope.shadow:
        query = query.where(OptionStrategyInstance.configuration == scope.configuration)
    return session.scalar(query.order_by(OptionStrategyInstance.session_id).limit(1))
