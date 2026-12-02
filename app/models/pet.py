from datetime import datetime
from sqlalchemy import String, DateTime, ForeignKey, func, Float, Boolean, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class Pet(Base):
    __tablename__ = "pets"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    species: Mapped[str] = mapped_column(
        String(10), nullable=False, default="dog", server_default="dog"
    )
    has_special_needs: Mapped[bool] = mapped_column(nullable=False, default=False, server_default='false')
    is_ppp: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, default=None
    )

    sex: Mapped[str | None] = mapped_column(String(10), nullable=True)
    breed: Mapped[str | None] = mapped_column(String(80), nullable=True)
    age_years: Mapped[int | None] = mapped_column(nullable=True)
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # Foto real del perro
    photo_url: Mapped[str | None] = mapped_column(String(500), nullable=True)

    size: Mapped[str | None] = mapped_column(String(20), nullable=True)
    weight_kg: Mapped[float | None] = mapped_column(Float, nullable=True)
    aggressive_with_dogs: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    aggressive_with_people: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    # Fixed deadline for mandatory health documentation.
    health_documents_due_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("statement_timestamp() + interval '240 hours'"),
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    owner = relationship("User", back_populates="pets")
    booking_associations = relationship(
        "BookingPet",
        back_populates="pet",
        cascade="all, delete-orphan",
    )
