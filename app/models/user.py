from datetime import datetime, date
from sqlalchemy import String, Boolean, DateTime, Date, Enum as SAEnum, func
from sqlalchemy.orm import Mapped, mapped_column, relationship
import enum

from app.core.database import Base


class UserRole(str, enum.Enum):
    OWNER = "owner"
    WALKER = "walker"
    ADMIN = "admin"
    VETERINARY = "veterinary"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    auth_session_version: Mapped[int] = mapped_column(default=0, server_default="0", nullable=False)
    email_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    phone: Mapped[str] = mapped_column(String(30), nullable=False)
    role: Mapped[UserRole] = mapped_column(
        SAEnum(UserRole, name="user_role", values_callable=lambda x: [e.value for e in x]),
        nullable=False,
    )
    service_type: Mapped[str] = mapped_column(String(50), nullable=False, server_default="walk")

    # Foto de perfil del usuario (Dueño / Paseador)
    profile_photo_url: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # Campos de perfil extendido (Seguridad/KYC estilo Uber)
    dni_number: Mapped[str | None] = mapped_column(String(30), nullable=True)
    address: Mapped[str | None] = mapped_column(String(255), nullable=True)
    address_street: Mapped[str | None] = mapped_column(String(80), nullable=True)
    address_number: Mapped[str | None] = mapped_column(String(20), nullable=True)
    address_floor: Mapped[str | None] = mapped_column(String(12), nullable=True)
    address_unit: Mapped[str | None] = mapped_column(String(12), nullable=True)
    address_neighborhood: Mapped[str | None] = mapped_column(String(40), nullable=True)
    address_locality: Mapped[str | None] = mapped_column(String(60), nullable=True)
    address_province: Mapped[str | None] = mapped_column(String(40), nullable=True)
    address_postal_code: Mapped[str | None] = mapped_column(String(8), nullable=True)
    address_country: Mapped[str | None] = mapped_column(String(2), nullable=True)
    birth_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    emergency_contact: Mapped[str | None] = mapped_column(String(150), nullable=True)

    profile_review_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="clear", server_default="clear"
    )

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    walker_profile = relationship(
        "WalkerProfile",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )
    pets = relationship("Pet", back_populates="owner", cascade="all, delete-orphan")
    password_reset_tokens = relationship(
        "PasswordResetToken",
        back_populates="user",
        cascade="all, delete-orphan",
    )



class RegistrationEmailChallenge(Base):
    __tablename__ = "registration_email_challenges"

    email: Mapped[str] = mapped_column(
        String(255), primary_key=True
    )
    code_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    window_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    sent_count: Mapped[int] = mapped_column(
        default=0, nullable=False
    )
    failed_attempts: Mapped[int] = mapped_column(
        default=0, nullable=False
    )
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
