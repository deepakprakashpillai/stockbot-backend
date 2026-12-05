"""Separate official settlement evidence from executable paper fills."""

from alembic import op

revision = "20261124_23"
down_revision = "20261124_22"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
      CREATE TABLE option_settlement_publications (
        id uuid PRIMARY KEY, index_name varchar(30) NOT NULL,
        expiry date NOT NULL, fixture_only boolean NOT NULL,
        available_at timestamptz NOT NULL, body jsonb NOT NULL,
        body_hash varchar(64) NOT NULL UNIQUE CHECK(body_hash ~ '^[0-9a-f]{64}$')
      );
      CREATE TABLE option_paper_settlements (
        session_id uuid NOT NULL, id uuid NOT NULL,
        position_id uuid NOT NULL, publication_id uuid NOT NULL REFERENCES option_settlement_publications(id),
        stream_id uuid NOT NULL, input_sequence bigint NOT NULL,
        applied_at timestamptz NOT NULL, result jsonb NOT NULL,
        PRIMARY KEY(session_id,id), UNIQUE(session_id,position_id),
        FOREIGN KEY(session_id,position_id) REFERENCES paper_positions(session_id,id),
        FOREIGN KEY(session_id,stream_id) REFERENCES live_session_streams(session_id,stream_id),
        FOREIGN KEY(stream_id,input_sequence) REFERENCES live_input_events(stream_id,sequence)
      );
      ALTER TABLE paper_positions ADD COLUMN settlement_id uuid;
      ALTER TABLE paper_positions ADD FOREIGN KEY(session_id,settlement_id)
        REFERENCES option_paper_settlements(session_id,id);
    """)
    # Discover the old unnamed check by its expression, not a server-generated name.
    op.execute("""
      DO $$ DECLARE item record; BEGIN
        FOR item IN SELECT conname FROM pg_constraint
          WHERE conrelid='paper_positions'::regclass AND contype='c'
            AND pg_get_constraintdef(oid) LIKE '%exit_intent_id IS NOT NULL%'
        LOOP EXECUTE format('ALTER TABLE paper_positions DROP CONSTRAINT %I',item.conname); END LOOP;
      END $$;
      ALTER TABLE paper_positions ADD CONSTRAINT paper_position_resolution CHECK (
        (status='CLOSED') = ((exit_intent_id IS NOT NULL OR settlement_id IS NOT NULL)
          AND realized_gross IS NOT NULL AND realized_net IS NOT NULL)
        AND NOT(exit_intent_id IS NOT NULL AND settlement_id IS NOT NULL));
      ALTER TABLE paper_ledger_entries ALTER COLUMN intent_id DROP NOT NULL;
      ALTER TABLE paper_ledger_entries ADD COLUMN settlement_id uuid;
      ALTER TABLE paper_ledger_entries ADD FOREIGN KEY(session_id,settlement_id)
        REFERENCES option_paper_settlements(session_id,id);
      ALTER TABLE paper_ledger_entries ADD CONSTRAINT paper_ledger_resolution
        CHECK ((intent_id IS NOT NULL) <> (settlement_id IS NOT NULL));
      CREATE UNIQUE INDEX paper_settlement_ledger_once
        ON paper_ledger_entries(session_id,settlement_id,ordinal) WHERE settlement_id IS NOT NULL;
    """)
    for table in ("option_settlement_publications", "option_paper_settlements"):
        op.execute(f"""CREATE TRIGGER protect_{table} BEFORE UPDATE OR DELETE ON {table}
          FOR EACH ROW EXECUTE FUNCTION live_reject_evidence_change()""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT 1 FROM option_settlement_publications)
        OR EXISTS(SELECT 1 FROM option_paper_settlements) THEN
        RAISE EXCEPTION 'Official settlement evidence present; downgrade would discard it.';
      END IF; END $$;
      DROP INDEX paper_settlement_ledger_once;
      ALTER TABLE paper_ledger_entries DROP CONSTRAINT paper_ledger_resolution;
      ALTER TABLE paper_ledger_entries DROP COLUMN settlement_id;
      ALTER TABLE paper_ledger_entries ALTER COLUMN intent_id SET NOT NULL;
      ALTER TABLE paper_positions DROP CONSTRAINT paper_position_resolution;
      ALTER TABLE paper_positions DROP COLUMN settlement_id;
      ALTER TABLE paper_positions ADD CHECK ((status = 'CLOSED') = (exit_intent_id IS NOT NULL
        AND realized_gross IS NOT NULL AND realized_net IS NOT NULL));
      DROP TABLE option_paper_settlements;
      DROP TABLE option_settlement_publications;
    """)
