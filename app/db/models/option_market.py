"""Immutable daily market preparations, separate from strategy admission."""

from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, Date, DateTime, Index, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PostgreSQLUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class OptionMarketPreparation(Base):
    __tablename__ = "option_market_preparations"
    __table_args__ = (
        CheckConstraint(
            "index_name IN ('NIFTY','SENSEX','BANKNIFTY')", name="ck_option_preparation_index"
        ),
        CheckConstraint(
            "length(owner)>0 AND length(body_hash)=64", name="ck_option_preparation_identity"
        ),
        UniqueConstraint(
            "owner", "index_name", "session_date", "body_hash", name="uq_option_preparation_body"
        ),
        Index("ix_option_preparation_day", "owner", "index_name", "session_date", "prepared_at"),
    )

    id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True, default=uuid4)
    owner: Mapped[str] = mapped_column(String(250), nullable=False)
    index_name: Mapped[str] = mapped_column(String(30), nullable=False)
    session_date: Mapped[date] = mapped_column(Date, nullable=False)
    prepared_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    body: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    body_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
