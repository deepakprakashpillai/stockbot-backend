"""Explicit controlled Model 2 factory; never replaces the legacy live adapter."""

from pathlib import Path
from typing import Literal

from app.domain.live.model2_expanded import ExpandedModel2Adapter, ExpandedModel2PartnerAdapter
from app.domain.live.values import canonical_hash
from app.domain.model2.risk import RiskState
from app.infrastructure.live.expiry_condor_adapters import condor_artifact_hash


def expanded_model2_artifact_hash() -> str:
    root = Path(__file__).resolve().parents[2]
    return canonical_hash(
        {
            "expanded_shared_lifecycle": condor_artifact_hash(),
            **{
                str(path.relative_to(root)): path.read_bytes().hex()
                for path in (
                    root / "domain/live/model2_expanded.py",
                    root / "domain/model2/selection.py",
                    root / "domain/model2/risk.py",
                    root / "domain/model2/clock.py",
                    root / "domain/model2/approved_specification.py",
                    root / "domain/model2/specification.py",
                )
            },
        }
    )


def expanded_model2_fixture_adapter(
    *, inheritance_hypothesis: Literal["LEGACY_NIFTY_CONTROLS"], risk_state: RiskState
) -> ExpandedModel2Adapter:
    return ExpandedModel2Adapter(
        expanded_model2_artifact_hash(),
        inheritance_hypothesis=inheritance_hypothesis,
        fixture_risk=risk_state,
    )


def expanded_model2_partner_artifact_hash() -> str:
    root = Path(__file__).resolve().parents[2]
    return canonical_hash(
        {
            "expanded": expanded_model2_artifact_hash(),
            "partner_risk": (root / "domain/live/partner_risk.py").read_bytes().hex(),
        }
    )


def expanded_model2_partner_adapter() -> ExpandedModel2PartnerAdapter:
    """Partner-approved NIFTY expanded Model 2 (D01/D05); real-feed capable."""
    return ExpandedModel2PartnerAdapter(expanded_model2_partner_artifact_hash())
