"""Exact controlled index adapters; no production registry or activation change."""

from pathlib import Path
from typing import Literal

from app.domain.live.option_strategy import OptionIndex, OptionModel
from app.domain.live.scaled_strategy import ScaledStrategyAdapter
from app.domain.live.values import canonical_hash
from app.infrastructure.live.expiry_condor_adapters import condor_artifact_hash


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
