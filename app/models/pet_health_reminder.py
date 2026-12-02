from datetime import datetime

from sqlalchemy import (
    String, DateTime, ForeignKey, Integer,
    CheckConstraint, func, text
)
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base


class PetHealthReminder(Base):
    __tablename__ = "pet_health_reminders"

    pet_id: Mapped[int] = mapped_column(
        ForeignKey("pets.id", ondelete="CASCADE"),
        primary_key=True,
    )

    milestone: Mapped[str] = mapped_column(
        String(12), primary_key=True
    )

    owner_id: Mapped[int] = mapped_column(
        Integer, nullable=False
    )

    status: Mapped[str] = mapped_column(
        String(16), nullable=False
    )

    claimed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        nullable=False,
    )

    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    attempted: Mapped[int] = mapped_column(
        Integer, server_default=text("0"), nullable=False
    )

    accepted: Mapped[int] = mapped_column(
        Integer, server_default=text("0"), nullable=False
    )

    rejected: Mapped[int] = mapped_column(
        Integer, server_default=text("0"), nullable=False
    )

    uncertain: Mapped[int] = mapped_column(
        Integer, server_default=text("0"), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            "milestone IN ('D5','D8','D9','EXPIRED')",
            name="ck_pet_health_reminder_milestone",
        ),
        CheckConstraint(
            "status IN ('CLAIMED','SKIPPED','ATTEMPTED')",
            name="ck_pet_health_reminder_status",
        ),
        CheckConstraint(
            "attempted >= 0 AND accepted >= 0 "
            "AND rejected >= 0 AND uncertain >= 0 "
            "AND attempted = accepted + rejected + uncertain",
            name="ck_pet_health_reminder_counts",
        ),
        CheckConstraint(
            "(status = 'CLAIMED' AND finished_at IS NULL "
            "AND attempted = 0) OR "
            "(status = 'SKIPPED' AND finished_at IS NOT NULL "
            "AND attempted = 0) OR "
            "(status = 'ATTEMPTED' AND finished_at IS NOT NULL "
            "AND attempted > 0)",
            name="ck_pet_health_reminder_completion",
        ),
    )
