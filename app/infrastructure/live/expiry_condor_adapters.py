"""Versioned expiry-day reducers; Model 4 variants are explicitly hypothetical."""

from decimal import Decimal
from pathlib import Path
from typing import Literal

from app.domain.live.expiry_condors import (
    Model4Adapter,
    Model4PartnerAdapter,
    Model5Adapter,
    Model5PartnerAdapter,
)
from app.domain.live.values import canonical_hash
from app.infrastructure.live.model6_adapter import model6_artifact_hash


def condor_artifact_hash() -> str:
    root = Path(__file__).resolve().parents[2]
    return canonical_hash(
        {
            "shared_lifecycle": model6_artifact_hash(),
            "condor": (root / "domain/live/expiry_condors.py").read_bytes().hex(),
            "marks": (root / "domain/live/option_marks.py").read_bytes().hex(),
            "opening_source": (root / "domain/live/option_reference_import.py").read_bytes().hex(),
        }
    )


def model5_adapter() -> Model5Adapter:
    return Model5Adapter(condor_artifact_hash())


def model5_partner_adapter() -> Model5PartnerAdapter:
    """NIFTY Model 5 with the D03 strike rules; the current Model 5 policy."""
    return Model5PartnerAdapter(condor_artifact_hash())


def model4_fixture_adapter(
    *, stop_basis: Literal["MID", "EXECUTABLE"], maximum_loss: Decimal
) -> Model4Adapter:
    return Model4Adapter(
        condor_artifact_hash(), stop_basis=stop_basis, fixture_maximum_loss=maximum_loss
    )


def model4_partner_artifact_hash() -> str:
    root = Path(__file__).resolve().parents[2]
    return canonical_hash(
        {
            "condor_lifecycle": condor_artifact_hash(),
            "partner_risk": (root / "domain/live/partner_risk.py").read_bytes().hex(),
            "model2_risk": (root / "domain/model2/risk.py").read_bytes().hex(),
        }
    )


def model4_partner_adapter() -> Model4PartnerAdapter:
    """Partner-approved NIFTY Model 4 (D01/D04); the only Model 4 policy for real feeds."""
    return Model4PartnerAdapter(model4_partner_artifact_hash())
