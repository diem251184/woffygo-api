"""Limites persistentes de autenticacion."""

from alembic import op
import sqlalchemy as sa


revision = "cl145authrate"
down_revision = "cl145regemail"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "auth_rate_limits",
        sa.Column(
            "scope",
            sa.String(length=32),
            nullable=False,
        ),
        sa.Column(
            "client_key",
            sa.String(length=64),
            nullable=False,
        ),
        sa.Column(
            "attempts",
            sa.Integer(),
            nullable=False,
        ),
        sa.Column(
            "expires_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "scope",
            "client_key",
            name="pk_auth_rate_limits",
        ),
        sa.CheckConstraint(
            "attempts >= 1",
            name="ck_auth_rate_attempts_positive",
        ),
        sa.CheckConstraint(
            "char_length(client_key) = 64",
            name="ck_auth_rate_client_key_length",
        ),
        sa.CheckConstraint(
            "scope IN ("
            "'login',"
            "'registration_code',"
            "'registration',"
            "'forgot_password',"
            "'reset_password'"
            ")",
            name="ck_auth_rate_scope",
        ),
    )

    op.create_index(
        "ix_auth_rate_limits_expires_at",
        "auth_rate_limits",
        ["expires_at"],
    )


def downgrade():
    op.drop_index(
        "ix_auth_rate_limits_expires_at",
        table_name="auth_rate_limits",
    )

    op.drop_table("auth_rate_limits")
