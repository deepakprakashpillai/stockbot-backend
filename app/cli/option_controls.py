"""Local owner-scoped paper controls. Database access is the operator boundary."""

import argparse
import json
from uuid import UUID, uuid4

from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models.live import LiveTrialEvent, LiveTrialSession
from app.db.models.option_strategy import OptionStrategyInstance
from app.db.repositories.live import accept_command
from app.db.repositories.option_strategy import restore_option_strategy
from app.domain.live.option_operator import FlattenCommand
from app.infrastructure.live.option_operator_store import (
    RESULT,
    pending_flatten,
    queue_paper_flatten,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trial-id", type=UUID, required=True)
    parser.add_argument("--owner", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("flatten", "pause", "resume", "stop"):
        child = sub.add_parser(name)
        child.add_argument("--revision", type=int)
        child.add_argument("--idempotency-key", default=None)
        child.add_argument("--reason", required=True)
    sub.add_parser("status")
    sub.add_parser("alerts")
    args = parser.parse_args()
    if hasattr(args, "reason") and not args.reason.strip():
        parser.error("An operator reason is required")
    engine = create_engine(get_settings().database_url)
    try:
        with Session(engine) as session, session.begin():
            trial = session.get_one(
                LiveTrialSession,
                args.trial_id,
                with_for_update=args.command not in {"status", "alerts"},
            )
            instance = session.get(OptionStrategyInstance, trial.id)
            if instance is None or instance.owner != args.owner:
                raise ValueError("Operator does not own an expanded strategy")
            _, checkpoint = restore_option_strategy(trial, instance)
            if args.command == "flatten":
                body = FlattenCommand(
                    principal=args.owner,
                    expected_revision=args.revision
                    if args.revision is not None
                    else trial.revision,
                    idempotency_key=args.idempotency_key or str(uuid4()),
                    reason=args.reason,
                )
                row = queue_paper_flatten(session, trial.id, body)
                result = {
                    "status": "ACCEPTED",
                    "command_id": row.payload["command_id"],
                    "request_sequence": row.sequence,
                    "idempotency_key": body.idempotency_key,
                    "filled": False,
                }
            elif args.command in {"pause", "resume", "stop"}:
                command = accept_command(
                    session,
                    session_id=trial.id,
                    principal=args.owner,
                    idempotency_key=args.idempotency_key or str(uuid4()),
                    command=args.command.upper(),
                    expected_revision=args.revision
                    if args.revision is not None
                    else trial.revision,
                    request_body={"reason": args.reason},
                )
                result = {"status": command.status, "command_id": str(command.id), "filled": False}
            elif args.command == "alerts":
                rows = session.scalars(
                    select(LiveTrialEvent)
                    .where(
                        LiveTrialEvent.session_id == trial.id,
                        LiveTrialEvent.event_type == "OPTION_ALERT",
                    )
                    .order_by(LiveTrialEvent.sequence.desc())
                    .limit(100)
                ).all()
                result = {
                    "items": [{"sequence": row.sequence, **row.payload} for row in reversed(rows)],
                    "external_delivery": False,
                }
            else:
                queued = pending_flatten(session, trial.id)
                latest = session.scalar(
                    select(LiveTrialEvent)
                    .where(
                        LiveTrialEvent.session_id == trial.id, LiveTrialEvent.event_type == RESULT
                    )
                    .order_by(LiveTrialEvent.sequence.desc())
                    .limit(1)
                )
                result = {
                    "fixture_only": instance.identity["fixture_only"],
                    "pending_operator_command_id": queued.payload["command_id"] if queued else None,
                    "latest_operator_result": latest.payload if latest else None,
                    "trial_id": str(trial.id),
                    "strategy_state": trial.state,
                    "reason": trial.reason,
                    "revision": trial.revision,
                    "cursor": trial.cursor,
                    "position": checkpoint.position.model_dump(mode="json")
                    if checkpoint.position
                    else None,
                    "operator_flatten": checkpoint.execution.get("state", {}).get(
                        "operator_flatten"
                    )
                    if checkpoint.execution
                    else None,
                }
        print(json.dumps(result, sort_keys=True))
        return 0
    except (ValueError, SQLAlchemyError):
        print(json.dumps({"status": "BLOCKED", "reason": "PAPER_OPERATOR_CONTROL_FAILED"}))
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
