"""Exact local Model 6 code identity; registration does not activate a trial."""

from pathlib import Path

from app.domain.live import model6
from app.domain.live.model6 import Model6Adapter, Model6PartnerAdapter
from app.domain.live.values import canonical_hash


def model6_artifact_hash() -> str:
    root = Path(__file__).resolve().parents[2]
    return canonical_hash(
        {
            str(path.relative_to(root)): path.read_bytes().hex()
            for path in (
                root / "domain/live/model6.py",
                root / "domain/live/option_inputs.py",
                root / "domain/live/option_contracts.py",
                root / "domain/live/option_calendar.py",
                root / "domain/live/option_strategy.py",
                root / "domain/live/option_execution.py",
                root / "domain/live/option_settlement.py",
                root / "domain/live/option_recovery.py",
                root / "application/live/option_execution_checkpoint.py",
            )
        }
    )


def model6_adapter() -> Model6Adapter:
    return model6.Model6Adapter(model6_artifact_hash())


def model6_partner_adapter() -> Model6PartnerAdapter:
    """NIFTY Model 6 with partner D03 strike rules; same lifecycle artifact as the earlier one."""
    return Model6PartnerAdapter(model6_artifact_hash())
