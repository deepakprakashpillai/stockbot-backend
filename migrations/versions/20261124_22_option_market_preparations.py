"""Persist full daily option preparation without rewriting historical manifests."""

from alembic import op

revision = "20261124_22"
down_revision = "20261124_21"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
      CREATE TABLE option_market_preparations (
        id uuid PRIMARY KEY,
        owner varchar(250) NOT NULL,
        index_name varchar(30) NOT NULL,
        session_date date NOT NULL,
        prepared_at timestamptz NOT NULL,
        body jsonb NOT NULL,
        body_hash varchar(64) NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT ck_option_preparation_index CHECK (index_name IN ('NIFTY','SENSEX','BANKNIFTY')),
        CONSTRAINT ck_option_preparation_identity CHECK (length(owner)>0 AND length(body_hash)=64),
        CONSTRAINT uq_option_preparation_body UNIQUE (owner,index_name,session_date,body_hash)
      )
    """)
    op.execute(
        "CREATE INDEX ix_option_preparation_day ON option_market_preparations (owner,index_name,session_date,prepared_at)"
    )
    op.execute("""
      CREATE TRIGGER protect_option_preparation BEFORE UPDATE OR DELETE ON option_market_preparations
      FOR EACH ROW EXECUTE FUNCTION live_reject_evidence_change()
    """)


def downgrade() -> None:
    op.execute("""
      DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM option_market_preparations) THEN
          RAISE EXCEPTION 'Option preparation evidence present. Downgrade would discard it.';
        END IF;
      END $$
    """)
    op.drop_table("option_market_preparations")
