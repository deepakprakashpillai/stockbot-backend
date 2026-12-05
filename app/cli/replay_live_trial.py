"""Replay a fixture journal file or compare saved fixture decisions read-only."""

import argparse
import json
from pathlib import Path
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.application.live.evaluation import FixtureEvaluation, replay
from app.core.config import get_settings
from app.db.session import create_session_factory
from app.domain.live.algorithm import State, TrialContext
from app.domain.live.errors import LiveDomainError
from app.domain.live.fixture_algorithm import FixtureAlgorithm
from app.infrastructure.live.evaluation_store import verify_saved_replay
from app.infrastructure.live.history import fixture_journal


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path, nargs="?")
    parser.add_argument("--trial", type=UUID)
    parser.add_argument("--parameter-version", type=UUID)
    parser.add_argument("--activation-sequence", type=int)
    args = parser.parse_args()
    descriptor = FixtureAlgorithm.descriptor
    if (args.journal is None) == (args.trial is None):
        parser.error("Select a fixture journal file or --trial")
    try:
        if args.trial is not None:
            if args.parameter_version is not None or args.activation_sequence is not None:
                parser.error("Saved trial replay takes its identity from the committed checkpoint")
            factory = create_session_factory(get_settings())
            with factory.begin() as session:
                session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                verified = verify_saved_replay(session, args.trial)
            print(json.dumps(verified, sort_keys=True))
            return 0
        if args.parameter_version is None or args.activation_sequence is None:
            parser.error("File replay requires --parameter-version and --activation-sequence")
        fixture = FixtureEvaluation(
            descriptor.identity,
            TrialContext(
                args.parameter_version, State.freeze(descriptor.parameter_schema, {}), True
            ),
            activation_sequence=args.activation_sequence,
        )
        with args.journal.open("rb") as source:
            for result in replay(fixture, fixture_journal(source)):
                print(
                    json.dumps(
                        {
                            "source": "REPLAY_DIAGNOSTIC",
                            "fixture_only": True,
                            "sequence": result.checkpoint.sequence,
                            "evidence_hash": result.evidence_hash,
                            "reasons": result.transition.reasons,
                        },
                        sort_keys=True,
                    )
                )
    except (OSError, LiveDomainError, SQLAlchemyError):
        parser.exit(1, "Unable to replay the fixture journal\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
