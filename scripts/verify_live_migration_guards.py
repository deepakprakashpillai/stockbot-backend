"""Check installed L1 migration guards inside a rolled-back test transaction."""

from os import environ
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.live.test_postgres_lifecycle import exercise_command_barriers
from tests.live.test_upstox_instrument_master import exercise_manifest_storage


def expect_rejection(connection, statement, params, expected):
    try:
        with connection.begin_nested():
            connection.execute(text(statement), params)
    except IntegrityError as exc:
        assert expected in str(exc.orig), str(exc.orig)
    else:
        raise AssertionError(f"The database did not enforce {expected}")


engine = create_engine(environ["DATABASE_URL"])
try:
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            policy_id = uuid4()
            connection.execute(
                text("""INSERT INTO live_policies
                    (id, kind, version, body, body_hash, fixture_only)
                    VALUES (:id, 'PAPER', 'fixture-guard', CAST('{}' AS JSONB), :hash, true)"""),
                {"id": policy_id, "hash": "a" * 64},
            )
            for statement in (
                "UPDATE live_policies SET version = 'changed' WHERE id = :id",
                "DELETE FROM live_policies WHERE id = :id",
            ):
                expect_rejection(connection, statement, {"id": policy_id}, "evidence is immutable")

            with Session(bind=connection, autoflush=False) as session:
                exercise_manifest_storage(session)
                trial = exercise_command_barriers(session)
                params = {"id": trial.id, "stream": trial.current_stream_id, "cursor": trial.cursor}
            expect_rejection(
                connection,
                "UPDATE live_trial_sessions SET definition = '{}' WHERE id = :id",
                params,
                "definition is immutable",
            )
            expect_rejection(
                connection,
                "UPDATE live_trial_sessions SET state = 'RUNNING' WHERE id = :id",
                params,
                "Invalid live session transition",
            )
            expect_rejection(
                connection,
                """INSERT INTO live_decisions
                    (id, session_id, stream_id, source_sequence, ordinal, decision_type,
                     reason_codes, input_references, feature_references, outputs, code_digest, origin)
                    VALUES (:decision, :other_trial, :stream, :cursor, 0, 'FIXTURE',
                            '[]', '{}', '{}', '{}', :hash, 'FORWARD')""",
                params | {"decision": uuid4(), "other_trial": uuid4(), "hash": "b" * 64},
                "fk_live_decision_session_stream",
            )
            changed = connection.execute(
                text("""UPDATE live_trial_sessions SET state = 'STOPPED', revision = revision + 1
                    WHERE id = :id RETURNING state"""),
                params,
            ).scalar_one()
            assert changed == "STOPPED"
            print("Migrated schema passed command lifecycle, immutability and evidence checks.")
        finally:
            transaction.rollback()
finally:
    engine.dispose()
