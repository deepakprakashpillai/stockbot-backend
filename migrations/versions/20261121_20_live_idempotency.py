"""Remember immutable live API creation outcomes."""

from alembic import op

revision = "20261121_20"
down_revision = "20261121_19"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE live_creation_receipts (
            principal text NOT NULL, scope text NOT NULL, idempotency_key text NOT NULL,
            request_hash text NOT NULL CHECK (length(request_hash) = 64),
            response jsonb NOT NULL,
            PRIMARY KEY (principal, scope, idempotency_key)
        )
    """)
    op.execute("""
        CREATE TRIGGER protect_live_creation_receipts BEFORE UPDATE OR DELETE
        ON live_creation_receipts FOR EACH ROW EXECUTE FUNCTION live_reject_evidence_change()
    """)


def downgrade() -> None:
    op.execute("""
      DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM live_creation_receipts) THEN
          RAISE EXCEPTION 'Live creation evidence present. Downgrade would discard it.';
        END IF;
      END $$;
    """)
    op.drop_table("live_creation_receipts")
