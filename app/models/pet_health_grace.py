from datetime import datetime

from sqlalchemy import (
    DateTime, ForeignKey, Integer,
    String, CheckConstraint, func
)
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base


class PetHealthGraceHistory(Base):
    __tablename__ = "pet_health_grace_history"

    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )

    first_deleted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        nullable=False,
    )


class PetHealthGraceException(Base):
    __tablename__ = "pet_health_grace_exceptions"

    # Internal historical identifier. The audit record
    # survives deletion of the pet itself.
    pet_id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False
    )

    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    restricted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    original_due_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    granted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    granted_by: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )

    reason: Mapped[str | None] = mapped_column(
        String(500), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "original_due_at = restricted_at + "
            "interval '240 hours'",
            name="ck_pet_grace_original_limit",
        ),
        CheckConstraint(
            "(granted_at IS NULL AND granted_by IS NULL "
            "AND reason IS NULL) OR "
            "(granted_at IS NOT NULL "
            "AND granted_by IS NOT NULL "
            "AND granted_by > 0 "
            "AND reason IS NOT NULL "
            "AND length(btrim(reason)) BETWEEN 10 AND 500 "
            "AND granted_at >= restricted_at "
            "AND granted_at < original_due_at)",
            name="ck_pet_grace_audit",
        ),
    )
