"""Admission for the fixed, provisional Model 2 paper setup."""

from datetime import date, time
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.application.live.snapshots import validate_policy_snapshot
from app.db.models.algorithms import AlgorithmVersion
from app.db.models.live import LiveInstrumentSnapshot, LivePolicy
from app.db.repositories.live import create_trial
from app.domain.live.errors import LiveDomainError
from app.domain.live.policies import PolicyKind
from app.domain.live.trial import TrialMode
from app.domain.live.values import canonical_hash
from app.domain.model2.calendar import Model2Calendar, Model2Session
from app.domain.model2.execution import ALGORITHM_CODE_VERSION, ALGORITHM_KEY
from app.domain.model2.market import Model2Contract, OptionType, Provenance
from app.domain.model2.parameters import Model2Parameters

ADAPTER = "model2-paper-v1"
CAPITAL = Decimal("500000")
SPOT = "NSE_INDEX|Nifty 50"
VIX = "NSE_INDEX|India VIX"
PAPER = {"model2_provisional": True, "max_quote_age_ms": 30_000, "counted_trial": False}
FEATURE = {"model2_provisional": True, "bar_interval_minutes": 5}
POLICIES = {
    "instrument_manifest_id": PolicyKind.INSTRUMENT_MANIFEST,
    "calendar_snapshot_id": PolicyKind.CALENDAR,
    "feature_policy_id": PolicyKind.FEATURE,
    "paper_policy_id": PolicyKind.PAPER,
}


def supported_version(version: AlgorithmVersion | None) -> bool:
    if (
        version is None
        or version.algorithm_key != ALGORITHM_KEY
        or version.code_version != ALGORITHM_CODE_VERSION
        or version.archived
    ):
        return False
    try:
        return Model2Parameters.model_validate(version.parameters) == Model2Parameters()
    except ValueError:
        return False


def calendar_for(body: dict[str, Any]) -> Model2Calendar:
    entry = date.fromisoformat(body["entry_session"])
    expiry = date.fromisoformat(body["expiry"])
    if not entry < expiry or not body["schedule_reference"].strip():
        raise ValueError("A sourced entry session and expiry are required")
    return Model2Calendar(
        ADAPTER,
        entry,
        expiry,
        tuple(Model2Session(day, "NORMAL", time(9, 15), time(15, 30)) for day in (entry, expiry)),
        (expiry,),
        Provenance(body["schedule_reference"], canonical_hash(body)),
        "Upstox NIFTY option contracts and operator-verified weekly NSE expiry",
    )


class PinnedContracts:
    def __init__(self, rows: list[LiveInstrumentSnapshot], calendar: Model2Calendar) -> None:
        self.contracts: dict[tuple[date, int, OptionType], Model2Contract] = {}
        self.keys = tuple(sorted(row.provider_key for row in rows))
        if len(set(self.keys)) != len(rows) or not 6 <= len(rows) <= 32:
            raise ValueError("Invalid subscription size or duplicate instrument key")
        for row in rows:
            if row.snapshot_date != calendar.coverage_start:
                raise ValueError("Instrument metadata must be dated on entry day")
            if row.provider_key in {SPOT, VIX}:
                if row.segment != "NSE_INDEX" or row.expiry is not None:
                    raise ValueError("Invalid index metadata")
                continue
            data = row.raw_metadata["record"]
            strike = Decimal(str(data["strike_price"]))
            if (
                row.expiry != calendar.coverage_end
                or row.segment != "NSE_FO"
                or data["underlying_key"] != SPOT
                or row.instrument_type not in {"CE", "PE"}
                or row.lot_size is None
                or row.tick_size is None
                or not strike.is_finite()
                or strike != strike.to_integral_value()
            ):
                raise ValueError("Invalid pinned NIFTY option")
            contract = Model2Contract(
                row.provider_key,
                data.get("trading_symbol") or row.provider_key,
                row.expiry,
                int(strike),
                cast(OptionType, row.instrument_type),
                row.lot_size,
                row.tick_size,
                Provenance("Upstox pinned instrument metadata", row.content_hash),
            )
            identity = (contract.expiry, contract.strike, contract.option_type)
            if identity in self.contracts:
                raise ValueError("Ambiguous contract in manifest")
            self.contracts[identity] = contract
        if len({contract.lot_size for contract in self.contracts.values()}) != 1:
            raise ValueError("Pinned options must share one verified contract lot size")
        if not {SPOT, VIX} <= set(self.keys) or any(
            sum(contract.option_type == kind for contract in self.contracts.values()) < 2
            for kind in ("CE", "PE")
        ):
            raise ValueError("Manifest requires both indices and at least two options per side")

    def contract(self, expiry: date, strike: int, option_type: OptionType) -> Model2Contract | None:
        return self.contracts.get((expiry, strike, option_type))


def model2_preflight(session: Session, body: dict[str, Any]) -> list[str]:
    if not supported_version(session.get(AlgorithmVersion, body["algorithm_version_id"])):
        return ["UNSUPPORTED_ALGORITHM_VERSION"]
    if (
        body["mode"] != TrialMode.PAPER
        or body["starting_capital"] != CAPITAL
        or body["live_adapter_version"] != ADAPTER
    ):
        return ["MODEL2_REQUIRES_FIXED_PAPER_PRESET"]
    snapshots = {}
    for field, kind in POLICIES.items():
        row = session.get(LivePolicy, body[field]) if body[field] else None
        try:
            if row is None or row.body.get("model2_provisional") is not True:
                raise LiveDomainError("Missing provisional setup")
            validate_policy_snapshot(
                row, expected_kind=kind, fixture_algorithm=False, provisional_model2=True
            )
        except ValueError:
            return [f"INVALID_{kind}"]
        snapshots[kind] = row.body
    if snapshots[PolicyKind.PAPER] != PAPER or snapshots[PolicyKind.FEATURE] != FEATURE:
        return ["INVALID_MODEL2_POLICY"]
    try:
        calendar_body = snapshots[PolicyKind.CALENDAR]
        if calendar_body.get("manifest_id") != str(body["instrument_manifest_id"]):
            raise ValueError("Calendar and manifest do not belong to the same setup")
        calendar = calendar_for(calendar_body)
        ids = snapshots[PolicyKind.INSTRUMENT_MANIFEST]["instrument_snapshot_ids"]
        rows = list(
            session.scalars(
                select(LiveInstrumentSnapshot).where(
                    LiveInstrumentSnapshot.id.in_([UUID(item) for item in ids])
                )
            )
        )
        if len(rows) != len(ids):
            raise ValueError("Missing instrument metadata")
        PinnedContracts(rows, calendar)
    except (ValueError, KeyError, TypeError, ArithmeticError):
        return ["INVALID_MODEL2_MARKET_SETUP"]
    return []


def available_setups(session: Session, day: date) -> list[dict[str, Any]]:
    rows = list(
        session.scalars(
            select(LivePolicy)
            .where(
                LivePolicy.fixture_only.is_(False),
                LivePolicy.body["model2_provisional"].astext == "true",
                (LivePolicy.kind == PolicyKind.CALENDAR)
                & (LivePolicy.body["entry_session"].astext <= day.isoformat())
                & (LivePolicy.body["expiry"].astext >= day.isoformat())
                | LivePolicy.body_hash.in_((canonical_hash(PAPER), canonical_hash(FEATURE))),
            )
            .order_by(LivePolicy.created_at.desc())
            .limit(25)
        )
    )
    version = next(
        (
            row
            for row in session.scalars(
                select(AlgorithmVersion)
                .where(
                    AlgorithmVersion.algorithm_key == ALGORITHM_KEY,
                    AlgorithmVersion.code_version == ALGORITHM_CODE_VERSION,
                    AlgorithmVersion.archived.is_(False),
                )
                .order_by(AlgorithmVersion.version_number.desc())
            )
            if supported_version(row)
        ),
        None,
    )
    ids = {row.kind: row.id for row in rows if row.kind in {PolicyKind.FEATURE, PolicyKind.PAPER}}
    if version is None or len(ids) != 2:
        return []
    return [
        {
            "entry_session": row.body["entry_session"],
            "expiry": row.body["expiry"],
            "counted_trial": False,
            "trial_create": {
                "name": "Model 2 paper",
                "mode": "PAPER",
                "starting_capital": str(CAPITAL),
                "live_adapter_version": ADAPTER,
                "algorithm_version_id": str(version.id),
                "calendar_snapshot_id": str(row.id),
                "instrument_manifest_id": row.body["manifest_id"],
                "feature_policy_id": str(ids[PolicyKind.FEATURE]),
                "paper_policy_id": str(ids[PolicyKind.PAPER]),
            },
        }
        for row in rows
        if row.kind == PolicyKind.CALENDAR and "manifest_id" in row.body
    ]


def create_model2_trial(session: Session, body: dict[str, Any], principal: str) -> dict[str, Any]:
    blockers = model2_preflight(session, body)
    if blockers:
        raise LiveDomainError(blockers[0])
    session.execute(text("SELECT pg_advisory_xact_lock(8262317)"))
    held = session.execute(
        text("""
        SELECT EXISTS (SELECT 1 FROM paper_positions WHERE status IN ('OPEN','UNRESOLVED'))
    """)
    ).scalar_one()
    if held:
        raise LiveDomainError("OPEN_OR_UNRESOLVED_POSITION")
    trial = create_trial(
        session,
        mode=TrialMode.PAPER,
        algorithm_version_id=body["algorithm_version_id"],
        feature_policy_id=body["feature_policy_id"],
        instrument_manifest_id=body["instrument_manifest_id"],
        calendar_policy_id=body["calendar_snapshot_id"],
        paper_policy_id=body["paper_policy_id"],
        starting_capital=CAPITAL,
        algorithm_snapshot={
            "fixture_only": False,
            "model2_provisional": True,
            "owner": principal,
            "adapter_version": ADAPTER,
            "artifact_digest": canonical_hash([ADAPTER, ALGORITHM_CODE_VERSION]),
            "name": body["name"],
            "notes": body["notes"],
        },
    )
    return {
        "id": str(trial.id),
        "state": trial.state,
        "sequence": trial.cursor,
        "revision": trial.revision,
        "definition_hash": trial.definition_hash,
        "fixture_only": False,
        "counted_trial": False,
    }
