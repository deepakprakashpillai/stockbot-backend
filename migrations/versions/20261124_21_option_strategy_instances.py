"""Add independent expanded paper identities without changing legacy evidence."""

from alembic import op

revision = "20261124_21"
down_revision = "20261121_20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
      CREATE TABLE option_strategy_instances (
        session_id uuid PRIMARY KEY REFERENCES live_trial_sessions(id) ON DELETE RESTRICT,
        owner varchar(250) NOT NULL,
        model varchar(30) NOT NULL,
        index_name varchar(30) NOT NULL,
        configuration varchar(100) NOT NULL,
        expiry date NOT NULL,
        shadow boolean NOT NULL,
        identity jsonb NOT NULL,
        identity_hash varchar(64) NOT NULL,
        CONSTRAINT ck_option_instance_model CHECK (model IN ('MODEL2','MODEL4','MODEL5','MODEL6','MONTHLY_HEDGE')),
        CONSTRAINT ck_option_instance_index CHECK (index_name IN ('NIFTY','SENSEX','BANKNIFTY')),
        CONSTRAINT ck_option_instance_scope CHECK (length(owner)>0 AND length(configuration)>0),
        CONSTRAINT ck_option_instance_hash CHECK (identity_hash ~ '^[0-9a-f]{64}$')
      )
    """)
    op.execute("""
      CREATE UNIQUE INDEX uq_option_primary_cycle ON option_strategy_instances
      (owner,model,index_name,expiry) WHERE NOT shadow
    """)
    op.execute("""
      CREATE UNIQUE INDEX uq_option_shadow_cycle ON option_strategy_instances
      (owner,model,index_name,configuration,expiry) WHERE shadow
    """)
    op.execute("""
      CREATE FUNCTION live_validate_option_instance() RETURNS trigger LANGUAGE plpgsql AS $$
      DECLARE saved live_trial_sessions%ROWTYPE;
      BEGIN
        SELECT * INTO STRICT saved FROM live_trial_sessions WHERE id=NEW.session_id FOR UPDATE;
        IF saved.state <> 'CREATED' OR saved.cursor <> 0
          OR saved.algorithm_version_id::text IS DISTINCT FROM NEW.identity->>'parameter_version_id'
          OR saved.definition->'algorithm'->>'owner' IS DISTINCT FROM NEW.owner
          OR saved.definition->'algorithm'->'expanded_strategy' IS DISTINCT FROM NEW.identity
          OR NEW.identity->'scope'->>'owner' IS DISTINCT FROM NEW.owner
          OR NEW.identity->'scope'->>'model' IS DISTINCT FROM NEW.model
          OR NEW.identity->'scope'->>'index' IS DISTINCT FROM NEW.index_name
          OR NEW.identity->'scope'->>'configuration' IS DISTINCT FROM NEW.configuration
          OR NEW.identity->'scope'->>'expiry' IS DISTINCT FROM NEW.expiry::text
          OR (NEW.identity->'scope'->>'shadow')::boolean IS DISTINCT FROM NEW.shadow
          OR saved.mode IS DISTINCT FROM (CASE WHEN NEW.shadow THEN 'SHADOW' ELSE 'PAPER' END)
        THEN
          RAISE EXCEPTION 'Expanded identity must match a new immutable session' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
      END $$
    """)
    op.execute("""
      CREATE TRIGGER guard_option_instance BEFORE INSERT ON option_strategy_instances
      FOR EACH ROW EXECUTE FUNCTION live_validate_option_instance()
    """)
    op.execute("""
      CREATE TRIGGER protect_option_instance BEFORE UPDATE OR DELETE ON option_strategy_instances
      FOR EACH ROW EXECUTE FUNCTION live_reject_evidence_change()
    """)


def downgrade() -> None:
    op.execute("""
      DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM option_strategy_instances) THEN
          RAISE EXCEPTION 'Expanded paper identities present. Downgrade would discard evidence.';
        END IF;
      END $$
    """)
    op.drop_table("option_strategy_instances")
    op.execute("DROP FUNCTION live_validate_option_instance()")
