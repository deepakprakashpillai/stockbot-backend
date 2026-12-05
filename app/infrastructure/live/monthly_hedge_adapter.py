"""Exact local monthly-hedge identity; registration does not start a trial."""

from pathlib import Path

from app.domain.live.monthly_hedge import MonthlyHedgeAdapter, MonthlyHedgePartnerAdapter
from app.domain.live.values import canonical_hash
from app.infrastructure.live.model6_adapter import model6_artifact_hash


def monthly_hedge_artifact_hash() -> str:
    path = Path(__file__).resolve().parents[2] / "domain/live/monthly_hedge.py"
    return canonical_hash(
        {
            "shared_put_lifecycle": model6_artifact_hash(),
            "monthly_hedge_source": path.read_bytes().hex(),
        }
    )


def monthly_hedge_adapter() -> MonthlyHedgeAdapter:
    return MonthlyHedgeAdapter(monthly_hedge_artifact_hash())


def monthly_hedge_partner_adapter() -> MonthlyHedgePartnerAdapter:
    """NIFTY monthly hedge with partner D03 strike rules."""
    return MonthlyHedgePartnerAdapter(monthly_hedge_artifact_hash())
