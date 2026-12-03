"""Verificacion de correo previa al registro.

Revision ID: cl145regemail
Revises: cl145authsession
"""

from alembic import op
import sqlalchemy as sa

revision = "cl145regemail"
down_revision = "cl145authsession"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "users",
        sa.Column(
            "email_verified_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )

    op.create_table(
        "registration_email_challenges",
        sa.Column("email", sa.String(255), primary_key=True),
        sa.Column("code_hash", sa.String(64), nullable=True),
        sa.Column(
            "expires_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "last_sent_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "window_started_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.Column("sent_count", sa.Integer(), nullable=False),
        sa.Column("failed_attempts", sa.Integer(), nullable=False),
        sa.Column(
            "used_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.CheckConstraint(
            "sent_count BETWEEN 0 AND 5",
            name="ck_registration_email_sent_count",
        ),
        sa.CheckConstraint(
            "failed_attempts BETWEEN 0 AND 5",
            name="ck_registration_email_failed_attempts",
        ),
    )


def downgrade():
    op.drop_table("registration_email_challenges")
    op.drop_column("users", "email_verified_at")
