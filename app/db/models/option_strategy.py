"""Immutable expanded-strategy identities attached to existing live sessions."""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import Boolean, CheckConstraint, Date, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class OptionStrategyInstance(Base):
    __tablename__ = "option_strategy_instances"
    __table_args__ = (
        CheckConstraint(
            "model IN ('MODEL2','MODEL4','MODEL5','MODEL6','MONTHLY_HEDGE')",
            name="ck_option_instance_model",
        ),
        CheckConstraint(
            "index_name IN ('NIFTY','SENSEX','BANKNIFTY')", name="ck_option_instance_index"
        ),
        CheckConstraint(
            "length(owner) > 0 AND length(configuration) > 0", name="ck_option_instance_scope"
        ),
        CheckConstraint("identity_hash ~ '^[0-9a-f]{64}$'", name="ck_option_instance_hash").ddl_if(
            dialect="postgresql"
        ),
        Index(
            "uq_option_primary_cycle",
            "owner",
            "model",
            "index_name",
            "expiry",
            unique=True,
            postgresql_where=text("NOT shadow"),
            sqlite_where=text("NOT shadow"),
        ),
        Index(
            "uq_option_shadow_cycle",
            "owner",
            "model",
            "index_name",
            "configuration",
            "expiry",
            unique=True,
            postgresql_where=text("shadow"),
            sqlite_where=text("shadow"),
        ),
    )

    session_id: Mapped[UUID] = mapped_column(
        ForeignKey("live_trial_sessions.id", ondelete="RESTRICT"), primary_key=True
    )
    owner: Mapped[str] = mapped_column(String(250), nullable=False)
    model: Mapped[str] = mapped_column(String(30), nullable=False)
    index_name: Mapped[str] = mapped_column(String(30), nullable=False)
    configuration: Mapped[str] = mapped_column(String(100), nullable=False)
    expiry: Mapped[date] = mapped_column(Date, nullable=False)
    shadow: Mapped[bool] = mapped_column(Boolean, nullable=False)
    identity: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    identity_hash: Mapped[str] = mapped_column(String(64), nullable=False)
