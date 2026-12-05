"""Owner-scoped exact versions and approved-policy drafts. Creation never starts capture."""

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.application.live.snapshots import validate_policy_snapshot
from app.db.models.algorithms import Algorithm, AlgorithmVersion
from app.db.models.live import LivePolicy, LivePolicyInstrument
from app.db.models.option_market import OptionMarketPreparation
from app.db.repositories.live import create_trial
from app.db.repositories.option_strategy import bind_option_strategy
from app.domain.live.errors import LiveDomainError
from app.domain.live.model6 import Model6Adapter
from app.domain.live.option_parameters import ExpandedParameters
from app.domain.live.option_strategy import StrategyBinding, StrategyScope
from app.domain.live.policies import PolicyKind
from app.domain.live.trial import TrialMode
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.option_execution_store import OptionPaperPolicy
from app.infrastructure.live.option_preparation import OptionMarketProfile, restore_calendar
from app.infrastructure.live.option_preparation_store import preparation_summary

PARAMETER_SCHEMA = "stockbot.expanded-parameters.v1"


def selected_adapter(parameters: ExpandedParameters) -> Model6Adapter:
    # Local import leaves the runtime independent of resource creation.
    from app.infrastructure.live.option_runtime import EXPANDED_ADAPTERS

    candidates = [
        adapter
        for identity, adapter in EXPANDED_ADAPTERS.items()
        if identity[0] == parameters.model
        and isinstance(adapter, Model6Adapter)
        and parameters.index in adapter.indices
    ]
    # Older versions stay registered for replay; new sessions use the current policy.
    candidates = [a for a in candidates if getattr(a, "current_policy", False)] or candidates
    if len(candidates) != 1:
        raise ValueError("Exact expanded adapter is unavailable or ambiguous")
    adapter = candidates[0]
    if parameters.configuration not in adapter.configurations or (
        parameters.configuration in adapter.shadow_configurations and not parameters.shadow
    ):
        raise ValueError("Configuration is unavailable for this primary/shadow scope")
    return adapter


def version_context(
    owner: str, parameters: ExpandedParameters, adapter: Model6Adapter
) -> dict[str, str]:
    return {
        "owner": owner,
        "schema": PARAMETER_SCHEMA,
        "fixture_only": "false",
        "parameters_hash": canonical_hash(parameters.model_dump(mode="json")),
        "adapter_version": adapter.adapter_identity[2],
        "policy_version": adapter.policy_version,
        "policy_hash": adapter.policy_hash,
        "artifact_hash": adapter.artifact_hash,
    }


def exact_version(
    version: AlgorithmVersion, owner: str
) -> tuple[ExpandedParameters, Model6Adapter]:
    parameters = ExpandedParameters.model_validate(version.parameters)
    adapter = selected_adapter(parameters)
    if (
        version.archived
        or version.schema_version != 1
        or version.algorithm_key != f"option_paper_{parameters.model.value.lower()}"
        or version.code_version != adapter.adapter_identity[1]
        or version.creator_context != version_context(owner, parameters, adapter)
    ):
        raise ValueError("Saved expanded parameter identity no longer matches its owner/code")
    return parameters, adapter


def create_parameter_version(
    session: Session,
    *,
    owner: str,
    name: str,
    parameters: ExpandedParameters,
) -> dict[str, Any]:
    if not 1 <= len(name.strip()) <= 200:
        raise ValueError("Expanded version requires a name")
    adapter = selected_adapter(parameters)
    key = f"option_paper_{parameters.model.value.lower()}"
    schema_hash = canonical_hash(ExpandedParameters.model_json_schema())
    session.execute(
        insert(Algorithm)
        .values(
            key=key,
            display_name=f"Expanded paper {parameters.model.value}",
            description="Versioned expanded paper strategy; catalog registration is not activation",
            code_version=adapter.adapter_identity[1],
            schema_version=1,
            schema_hash=schema_hash,
            active=False,
            supported_modes=["PAPER", "SHADOW"],
            required_capabilities=["EXPANDED_PAPER_ONLY"],
        )
        .on_conflict_do_nothing(index_elements=[Algorithm.key])
    )
    catalog = session.scalar(select(Algorithm).where(Algorithm.key == key).with_for_update())
    if (
        catalog is None
        or catalog.active
        or catalog.code_version != adapter.adapter_identity[1]
        or catalog.schema_hash != schema_hash
    ):
        raise ValueError("Expanded catalog identity is conflicting")
    number = (
        session.scalar(
            select(func.max(AlgorithmVersion.version_number)).where(
                AlgorithmVersion.algorithm_key == key
            )
        )
        or 0
    )
    version = AlgorithmVersion(
        id=uuid4(),
        algorithm_key=key,
        version_number=number + 1,
        name=name,
        code_version=adapter.adapter_identity[1],
        schema_version=1,
        parameters=parameters.model_dump(mode="json"),
        creator_context=version_context(owner, parameters, adapter),
        archived=False,
    )
    session.add(version)
    session.flush()
    exact_version(version, owner)
    return {
        "id": str(version.id),
        "version_number": version.version_number,
        "name": version.name,
        "parameters": version.parameters,
        "code_version": version.code_version,
        "identity": version.creator_context,
        "fixture_only": False,
    }


MAX_POLICY_CANDIDATES = 200


def policy_rejection(
    session: Session,
    kind: PolicyKind,
    policy: LivePolicy,
    *,
    strategy_policy_hash: str | None,
    preparation: OptionMarketPreparation,
    now: datetime,
) -> str | None:
    """Return why an already snapshot-validated policy cannot define this draft, or None."""
    if policy.approval_at is None or policy.approval_at > now:
        return "Policy approval is not yet available"
    if kind == PolicyKind.FEATURE:
        if (
            strategy_policy_hash is None
            or policy.body.get("strategy_policy_hash") != strategy_policy_hash
        ):
            return "Feature policy does not pin the selected strategy rules"
    elif kind == PolicyKind.CALENDAR:
        if policy.body != preparation.body["calendar"]:
            return "Calendar policy differs from the sourced preparation"
    elif kind == PolicyKind.PAPER:
        if OptionPaperPolicy.model_validate(policy.body).max_quote_age_ms != 30000:
            return "Expanded provisional quote-age policy differs from the frozen rules"
    elif kind == PolicyKind.INSTRUMENT_MANIFEST:
        identifiers = sorted(
            str(value)
            for value in session.scalars(
                select(LivePolicyInstrument.instrument_snapshot_id).where(
                    LivePolicyInstrument.policy_id == policy.id
                )
            ).all()
        )
        if (
            identifiers != sorted(preparation.body["instrument_snapshot_ids"])
            or policy.body.get("instrument_snapshot_ids") != identifiers
        ):
            return "Manifest differs from the preparation contracts"
    return None


def approved_policy_candidates(
    session: Session,
    *,
    strategy_policy_hash: str | None,
    preparation: OptionMarketPreparation,
    now: datetime,
) -> dict[PolicyKind, list[LivePolicy]]:
    """Approved real-trial policies that would pass draft validation, newest approval first.

    Read-only discovery; draft creation still revalidates every selected identity.
    """
    result: dict[PolicyKind, list[LivePolicy]] = {}
    for kind in PolicyKind:
        rows = session.scalars(
            select(LivePolicy)
            .where(
                LivePolicy.kind == kind.value,
                LivePolicy.fixture_only.is_(False),
                LivePolicy.approval_at.is_not(None),
                LivePolicy.approval_at <= now,
            )
            .order_by(LivePolicy.approval_at.desc(), LivePolicy.id)
            .limit(MAX_POLICY_CANDIDATES)
        ).all()
        matches = []
        for policy in rows:
            try:
                validate_policy_snapshot(policy, expected_kind=kind, fixture_algorithm=False)
                rejection = policy_rejection(
                    session,
                    kind,
                    policy,
                    strategy_policy_hash=strategy_policy_hash,
                    preparation=preparation,
                    now=now,
                )
            except (LiveDomainError, ValueError, KeyError, TypeError):
                continue
            if rejection is None:
                matches.append(policy)
        result[kind] = matches
    return result


def validate_draft_definition(
    session: Session,
    *,
    owner: str,
    version: AlgorithmVersion,
    preparation: OptionMarketPreparation,
    expiry: date,
    policies: dict[PolicyKind, LivePolicy],
    capital: Decimal,
    now: datetime,
    allow_expired: bool = False,
) -> tuple[StrategyBinding, Model6Adapter]:
    if (
        not capital.is_finite()
        or capital <= 0
        or capital.adjusted() >= 18
        or capital != capital.quantize(Decimal("0.0000000001"))
    ):
        raise ValueError("Expanded draft requires exact positive paper capital")
    parameters, adapter = exact_version(version, owner)
    summary = preparation_summary(preparation)
    profile = OptionMarketProfile.model_validate(preparation.body["profile"])
    calendar = restore_calendar(preparation.body["calendar"])
    if (
        preparation.owner != owner
        or preparation.index_name != parameters.index.value
        or profile.index != parameters.index
        or calendar.index != parameters.index
        or preparation.prepared_at > now
        or summary["blockers"]
        or expiry not in calendar.calendar.weekly_expiries
        or (not allow_expired and expiry < now.astimezone(EXCHANGE_ZONE).date())
        or (parameters.model.value == "MONTHLY_HEDGE" and expiry not in calendar.monthly_expiries)
    ):
        raise ValueError("Preparation/expiry cannot define this expanded draft")
    for kind in PolicyKind:
        policy = policies[kind]
        validate_policy_snapshot(policy, expected_kind=kind, fixture_algorithm=False)
        rejection = policy_rejection(
            session,
            kind,
            policy,
            strategy_policy_hash=adapter.policy_hash,
            preparation=preparation,
            now=now,
        )
        if rejection is not None:
            raise ValueError(rejection)
    binding = StrategyBinding(
        scope=StrategyScope(
            owner=owner,
            model=parameters.model,
            index=parameters.index,
            configuration=parameters.configuration,
            expiry=expiry,
            shadow=parameters.shadow,
        ),
        parameter_version_id=version.id,
        code_version=version.code_version,
        adapter_version=adapter.adapter_identity[2],
        state_schema=adapter.state_schema,
        policy_version=adapter.policy_version,
        policy_hash=adapter.policy_hash,
        artifact_hash=adapter.artifact_hash,
        fixture_only=False,
    )
    return binding, adapter


def create_expanded_draft(
    session: Session,
    *,
    owner: str,
    version: AlgorithmVersion,
    preparation: OptionMarketPreparation,
    expiry: date,
    policies: dict[PolicyKind, LivePolicy],
    capital: Decimal,
    now: datetime,
) -> dict[str, Any]:
    binding, adapter = validate_draft_definition(
        session,
        owner=owner,
        version=version,
        preparation=preparation,
        expiry=expiry,
        policies=policies,
        capital=capital,
        now=now,
    )
    parameters, paper = (
        ExpandedParameters.model_validate(version.parameters),
        policies[PolicyKind.PAPER],
    )
    manifest = policies[PolicyKind.INSTRUMENT_MANIFEST]
    trial = create_trial(
        session,
        mode=TrialMode.SHADOW if parameters.shadow else TrialMode.PAPER,
        algorithm_version_id=version.id,
        feature_policy_id=policies[PolicyKind.FEATURE].id,
        calendar_policy_id=policies[PolicyKind.CALENDAR].id,
        instrument_manifest_id=manifest.id,
        paper_policy_id=None if parameters.shadow else paper.id,
        starting_capital=None if parameters.shadow else capital,
        algorithm_snapshot={
            "owner": owner,
            "fixture_only": False,
            "counted_trial": False,
            "expanded_strategy": binding.model_dump(mode="json"),
            "market_preparation_id": str(preparation.id),
            "option_execution": {
                "policy_id": str(paper.id),
                "policy_hash": paper.body_hash,
                "capital": str(capital),
            },
        },
    )
    bind_option_strategy(session, trial, binding, adapter)
    return {
        "trial_id": str(trial.id),
        "state": trial.state,
        "revision": trial.revision,
        "definition_hash": trial.definition_hash,
        "identity_hash": binding.digest,
        "fixture_only": False,
        "shadow": parameters.shadow,
        "started": False,
    }
