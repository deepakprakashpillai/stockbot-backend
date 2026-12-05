"""Allow observation-only indexes without invented execution units."""

from alembic import op

revision = "20261121_18"
down_revision = "20261121_17"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("live_instrument_snapshots", "tick_size", nullable=True)
    op.alter_column("live_instrument_snapshots", "lot_size", nullable=True)
    op.create_check_constraint(
        "ck_live_instrument_execution_units",
        "live_instrument_snapshots",
        "(tick_size IS NOT NULL AND lot_size IS NOT NULL) OR "
        "(instrument_type = 'INDEX' AND tick_size IS NULL AND lot_size IS NULL AND expiry IS NULL)",
    )


def downgrade() -> None:
    # SET NOT NULL deliberately refuses a populated index snapshot. Keep its evidence.
    op.alter_column("live_instrument_snapshots", "tick_size", nullable=False)
    op.alter_column("live_instrument_snapshots", "lot_size", nullable=False)
    op.drop_constraint(
        "ck_live_instrument_execution_units", "live_instrument_snapshots", type_="check"
    )
