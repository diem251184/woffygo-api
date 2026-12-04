"""Authenticated owner email verification challenge."""
import sqlalchemy as sa
from app.core.database import Base


class OwnerEmailChallenge(Base):
    __table__ = sa.Table(
        "owner_email_challenges", Base.metadata,
        sa.Column(
            "user_id", sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("session_version", sa.Integer(), nullable=False),
        sa.Column("code_hash", sa.String(64), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("last_sent_at", sa.DateTime(timezone=True)),
        sa.Column(
            "window_started_at",
            sa.DateTime(timezone=True), nullable=False,
        ),
        sa.Column("sent_count", sa.Integer(), nullable=False),
        sa.Column("failed_attempts", sa.Integer(), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "sent_count BETWEEN 0 AND 5",
            name="ck_owner_email_sent_count",
        ),
        sa.CheckConstraint(
            "failed_attempts BETWEEN 0 AND 5",
            name="ck_owner_email_failed_attempts",
        ),
        sa.CheckConstraint(
            "session_version >= 0",
            name="ck_owner_email_session_version",
        ),
        sa.CheckConstraint(
            "code_hash IS NULL OR code_hash ~ '^[0-9a-f]{64}$'",
            name="ck_owner_email_hash",
        ),
        sa.CheckConstraint(
            "code_hash IS NULL OR "
            "(expires_at IS NOT NULL AND used_at IS NULL)",
            name="ck_owner_email_lifecycle",
        ),
    )
