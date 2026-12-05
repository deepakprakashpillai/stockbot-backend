"""Separate synthetic accounts, intents and ledger evidence."""

from alembic import op

revision = "20261121_19"
down_revision = "20261121_18"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
      CREATE TABLE paper_accounts (
        session_id uuid PRIMARY KEY REFERENCES live_trial_sessions(id),
        currency text NOT NULL DEFAULT 'INR' CHECK (currency = 'INR'),
        starting_capital numeric(28,10) NOT NULL CHECK
            (starting_capital > 0 AND starting_capital <> 'NaN'::numeric),
        cash numeric(28,10) NOT NULL CHECK (cash <> 'NaN'::numeric),
        revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0)
      )
    """)
    op.execute("""
      CREATE TABLE paper_intents (
        session_id uuid NOT NULL REFERENCES paper_accounts(session_id),
        id uuid NOT NULL,
        decision_id uuid NOT NULL,
        policy_id uuid NOT NULL REFERENCES live_policies(id),
        position_id uuid NOT NULL,
        action text NOT NULL CHECK (action IN ('ENTRY','EXIT')),
        state text NOT NULL CHECK (state IN
            ('PENDING_ACTIVATION','ACTIVE','FILLED','CANCELLED','EXPIRED','REJECTED')),
        stream_id uuid NOT NULL,
        activation_sequence bigint,
        expires_at timestamptz NOT NULL,
        legs jsonb NOT NULL CHECK (jsonb_array_length(legs) BETWEEN 2 AND 4),
        legs_hash text NOT NULL CHECK (length(legs_hash) = 64),
        reason text,
        PRIMARY KEY (session_id, id),
        UNIQUE (session_id, decision_id, position_id, action),
        FOREIGN KEY (session_id, decision_id) REFERENCES live_decisions(session_id,id),
        FOREIGN KEY (session_id, stream_id) REFERENCES live_session_streams(session_id,stream_id),
        FOREIGN KEY (stream_id, activation_sequence)
            REFERENCES live_input_events(stream_id,sequence),
        CHECK (state NOT IN ('ACTIVE','FILLED') OR activation_sequence IS NOT NULL)
      )
    """)
    op.execute("""
      CREATE UNIQUE INDEX paper_one_pending_intent ON paper_intents(session_id,position_id,action)
      WHERE state IN ('PENDING_ACTIVATION','ACTIVE')
    """)
    op.execute("""
      CREATE TABLE paper_fills (
        session_id uuid NOT NULL,
        intent_id uuid NOT NULL,
        leg_ordinal integer NOT NULL CHECK (leg_ordinal BETWEEN 0 AND 3),
        stream_id uuid NOT NULL,
        book_sequence bigint NOT NULL,
        instrument_key text NOT NULL,
        side text NOT NULL CHECK (side IN ('BUY','SELL')),
        units integer NOT NULL CHECK (units > 0),
        price numeric(28,10) NOT NULL CHECK (price > 0 AND price <> 'NaN'::numeric),
        observed_at timestamptz NOT NULL,
        filled_at timestamptz NOT NULL CHECK (filled_at >= observed_at),
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        simulator_version text NOT NULL,
        PRIMARY KEY (session_id,intent_id,leg_ordinal),
        FOREIGN KEY (session_id,intent_id) REFERENCES paper_intents(session_id,id),
        FOREIGN KEY (session_id,stream_id) REFERENCES live_session_streams(session_id,stream_id),
        FOREIGN KEY (stream_id,book_sequence) REFERENCES live_input_events(stream_id,sequence)
      )
    """)
    op.execute("""
      CREATE TABLE paper_positions (
        session_id uuid NOT NULL,
        id uuid NOT NULL,
        entry_intent_id uuid NOT NULL,
        exit_intent_id uuid,
        status text NOT NULL CHECK (status IN ('OPEN','CLOSED','UNRESOLVED')),
        realized_gross numeric(28,10),
        realized_net numeric(28,10),
        PRIMARY KEY (session_id,id),
        UNIQUE (session_id,entry_intent_id),
        UNIQUE (session_id,exit_intent_id),
        FOREIGN KEY (session_id,entry_intent_id) REFERENCES paper_intents(session_id,id),
        FOREIGN KEY (session_id,exit_intent_id) REFERENCES paper_intents(session_id,id),
        CHECK ((status = 'CLOSED') = (exit_intent_id IS NOT NULL
            AND realized_gross IS NOT NULL AND realized_net IS NOT NULL))
      )
    """)
    op.execute("""
      CREATE TABLE paper_ledger_entries (
        session_id uuid NOT NULL,
        sequence bigint GENERATED ALWAYS AS IDENTITY,
        intent_id uuid NOT NULL,
        ordinal integer NOT NULL CHECK (ordinal BETWEEN 0 AND 4),
        kind text NOT NULL CHECK (kind IN ('CASH_FLOW','FEE')),
        amount numeric(28,10) NOT NULL CHECK (amount <> 'NaN'::numeric),
        PRIMARY KEY (session_id,sequence),
        UNIQUE (session_id,intent_id,ordinal),
        FOREIGN KEY (session_id,intent_id) REFERENCES paper_intents(session_id,id),
        CHECK (kind <> 'FEE' OR amount <= 0)
      )
    """)
    op.execute("""
      CREATE TABLE paper_marks (
        session_id uuid NOT NULL,
        position_id uuid NOT NULL,
        stream_id uuid NOT NULL,
        input_sequence bigint NOT NULL,
        gross numeric(28,10),
        net_estimate numeric(28,10),
        reason text,
        evidence jsonb NOT NULL,
        PRIMARY KEY (session_id,position_id,input_sequence),
        FOREIGN KEY (session_id,position_id) REFERENCES paper_positions(session_id,id),
        FOREIGN KEY (stream_id,input_sequence) REFERENCES live_input_events(stream_id,sequence),
        FOREIGN KEY (session_id,stream_id) REFERENCES live_session_streams(session_id,stream_id),
        CHECK ((gross IS NULL) = (reason IS NOT NULL))
      )
    """)
    for table in ("paper_fills", "paper_ledger_entries", "paper_marks"):
        op.execute(f"""
          CREATE TRIGGER protect_{table} BEFORE UPDATE OR DELETE ON {table}
          FOR EACH ROW EXECUTE FUNCTION live_reject_evidence_change()
        """)


def downgrade() -> None:
    op.execute("""
      DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM paper_accounts) THEN
          RAISE EXCEPTION 'Paper evidence present. Downgrade would discard it.';
        END IF;
      END $$;
    """)
    for table in (
        "paper_marks",
        "paper_ledger_entries",
        "paper_positions",
        "paper_fills",
        "paper_intents",
        "paper_accounts",
    ):
        op.drop_table(table)
