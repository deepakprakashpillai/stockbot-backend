"""Exact controlled index adapters; no production registry or activation change."""

from pathlib import Path
from typing import Literal

from app.domain.live.model6 import Model6Adapter
from app.domain.live.option_strategy import OptionIndex, OptionModel
from app.domain.live.scaled_strategy import (
    ScaledModel2PartnerAdapter,
    ScaledModel4PartnerAdapter,
    ScaledPartnerAdapter,
    ScaledStrategyAdapter,
)
from app.domain.live.values import canonical_hash
from app.infrastructure.live.expiry_condor_adapters import (
    condor_artifact_hash,
    model4_partner_artifact_hash,
)
from app.infrastructure.live.model2_expanded_adapter import expanded_model2_partner_artifact_hash


def scaled_fixture_adapter(
    *, model: OptionModel, index: OptionIndex, return_count: Literal[19, 20] | None = None
) -> ScaledStrategyAdapter:
    root = Path(__file__).resolve().parents[2]
    digest = canonical_hash(
        {
            "shared": condor_artifact_hash(),
            "scaled": {
                name: (root / "domain/live" / name).read_bytes().hex()
                for name in (
                    "scaled_strategy.py",
                    "scaled_options.py",
                    "option_daily_history.py",
                    "option_volatility.py",
                )
            },
        }
    )
    return ScaledStrategyAdapter(digest, model=model, index=index, return_count=return_count)


def scaled_partner_artifact_hash() -> str:
    """Code identity of the partner (2026-12-05) scaled adapters; real-feed use stays blocked."""
    root = Path(__file__).resolve().parents[2]
    return canonical_hash(
        {
            "scaled": scaled_fixture_adapter(
                model=OptionModel.MODEL6, index=OptionIndex.SENSEX
            ).artifact_hash,
            "model4_partner": model4_partner_artifact_hash(),
            "model2_partner": expanded_model2_partner_artifact_hash(),
            "strike_rules": (root / "domain/live/strike_rules.py").read_bytes().hex(),
        }
    )


def scaled_partner_adapter(*, model: OptionModel, index: OptionIndex) -> Model6Adapter:
    """Partner scaled adapter for Sensex/Bank Nifty. Not registered for real feeds."""
    digest = scaled_partner_artifact_hash()
    if model == OptionModel.MODEL2:
        return ScaledModel2PartnerAdapter(digest, index=index)
    if model == OptionModel.MODEL4:
        return ScaledModel4PartnerAdapter(digest, index=index)
    return ScaledPartnerAdapter(digest, model=model, index=index)
