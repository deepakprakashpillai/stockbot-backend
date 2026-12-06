"""Record the owner's approval of today's expanded paper setup (paper only, never real orders).

Creates, or reuses when identical, the four approved policies a partner-rules draft needs
for one saved market preparation: one FEATURE policy per current adapter on that index
(pinning its exact rules hash), plus CALENDAR, INSTRUMENT_MANIFEST and PAPER. The person
running it is the approver; approval evidence is never fabricated by the system.
"""

import argparse
import json
import sys
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models.live import LivePolicy, LivePolicyInstrument
from app.db.models.option_market import OptionMarketPreparation
from app.domain.live.option_strategy import OptionIndex
from app.domain.live.policies import PolicyKind
from app.domain.live.values import canonical_hash
from app.domain.model2.market import EXCHANGE_ZONE
from app.infrastructure.live.option_execution_store import OptionPaperPolicy
from app.infrastructure.live.option_preparation_store import preparation_summary

POLICY_VERSION = "partner-2026-12-05-paper"
DEFAULT_SOURCE = (
    "Paper trial only. Rules: docs/partner-review/2026-12-05-expanded-paper-decisions-D01-D06.md"
)
PAPER_BODY = {"version": "stockbot.option-paper.v1", "max_quote_age_ms": 30000}


def current_adapters(index: OptionIndex) -> list[Any]:
    from app.infrastructure.live.option_runtime import EXPANDED_ADAPTERS

    return [
        (identity[0], adapter)
        for identity, adapter in EXPANDED_ADAPTERS.items()
        if index in getattr(adapter, "indices", ()) and getattr(adapter, "current_policy", False)
    ]


def latest_preparation(
    session: Session, *, owner: str, index: OptionIndex, now: datetime
) -> OptionMarketPreparation:
    row = session.scalar(
        select(OptionMarketPreparation)
        .where(
            OptionMarketPreparation.owner == owner,
            OptionMarketPreparation.index_name == index.value,
            OptionMarketPreparation.session_date == now.astimezone(EXCHANGE_ZONE).date(),
            OptionMarketPreparation.prepared_at <= now,
        )
        .order_by(OptionMarketPreparation.prepared_at.desc(), OptionMarketPreparation.id)
        .limit(1)
    )
    if row is None:
        raise ValueError("No market preparation saved today for this owner and index")
    return row


def approved_policy(
    session: Session,
    kind: PolicyKind,
    body: dict[str, Any],
    *,
    identity: str,
    source: str,
    now: datetime,
) -> tuple[LivePolicy, bool]:
    """Reuse an identical approved policy, or record a new approval. Returns (row, created)."""
    digest = canonical_hash(body)
    existing = session.scalar(select(LivePolicy).where(LivePolicy.body_hash == digest))
    if existing is not None:
        if (
            existing.kind != kind.value
            or existing.fixture_only
            or existing.approval_at is None
            or not existing.approval_identity
            or not existing.approval_source
        ):
            raise ValueError(f"An identical {kind.value} policy exists without real approval")
        return existing, False
    row = LivePolicy(
        kind=kind.value,
        version=POLICY_VERSION,
        body=body,
        body_hash=digest,
        fixture_only=False,
        approval_identity=identity,
        approval_source=source,
        approval_at=now,
    )
    session.add(row)
    session.flush()
    return row, True


def approve(
    session: Session,
    *,
    preparation: OptionMarketPreparation,
    identity: str,
    source: str,
    now: datetime,
) -> dict[str, Any]:
    summary = preparation_summary(preparation)
    if summary["blockers"]:
        raise ValueError(f"Preparation has blockers: {summary['blockers']}")
    index = OptionIndex(preparation.index_name)
    adapters = current_adapters(index)
    if not adapters:
        raise ValueError("No partner-rules adapter is registered for this index")
    OptionPaperPolicy.model_validate(PAPER_BODY)
    ids = sorted(str(value) for value in preparation.body["instrument_snapshot_ids"])
    result: dict[str, Any] = {"preparation_id": str(preparation.id), "index": index.value}
    features = []
    for model, adapter in adapters:
        row, created = approved_policy(
            session,
            PolicyKind.FEATURE,
            {"strategy_policy_hash": adapter.policy_hash},
            identity=identity,
            source=source,
            now=now,
        )
        features.append(
            {
                "model": getattr(model, "value", str(model)),
                "policy_version": adapter.policy_version,
                "id": str(row.id),
                "created": created,
            }
        )
    result["feature"] = features
    for kind, body in (
        (PolicyKind.CALENDAR, preparation.body["calendar"]),
        (PolicyKind.PAPER, PAPER_BODY),
    ):
        row, created = approved_policy(
            session, kind, body, identity=identity, source=source, now=now
        )
        result[kind.value.lower()] = {"id": str(row.id), "created": created}
    manifest, created = approved_policy(
        session,
        PolicyKind.INSTRUMENT_MANIFEST,
        {"instrument_snapshot_ids": ids},
        identity=identity,
        source=source,
        now=now,
    )
    if created:
        for identifier in ids:
            session.add(
                LivePolicyInstrument(policy_id=manifest.id, instrument_snapshot_id=UUID(identifier))
            )
    result["instrument_manifest"] = {"id": str(manifest.id), "created": created}
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", default="local-mvp-user")
    parser.add_argument("--index", choices=[item.value for item in OptionIndex], default="NIFTY")
    parser.add_argument("--preparation", type=UUID, help="Defaults to today's latest")
    parser.add_argument(
        "--approved-by", required=True, help="Name of the person approving this paper setup"
    )
    parser.add_argument("--source", default=DEFAULT_SOURCE)
    args = parser.parse_args()
    identity = args.approved_by.strip()
    if not 2 <= len(identity) <= 200:
        parser.error("--approved-by needs a real name")
    engine = create_engine(get_settings().database_url)
    try:
        with Session(engine) as session, session.begin():
            now = session.scalar(select(func.clock_timestamp()))
            assert now is not None
            if args.preparation is not None:
                preparation = session.get(OptionMarketPreparation, args.preparation)
                if preparation is None or preparation.owner != args.owner:
                    raise ValueError("Preparation not found for this owner")
            else:
                preparation = latest_preparation(
                    session, owner=args.owner, index=OptionIndex(args.index), now=now
                )
            result = approve(
                session,
                preparation=preparation,
                identity=f"{identity} (owner approval, paper only)",
                source=args.source,
                now=now,
            )
    except ValueError as exc:
        print(json.dumps({"status": "NOT_APPROVED", "reason": str(exc)}))
        return 1
    finally:
        engine.dispose()
    print(json.dumps({"status": "APPROVED", **result}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
