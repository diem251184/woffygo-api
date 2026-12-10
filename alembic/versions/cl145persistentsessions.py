"""CL145 persistent auth sessions.

Revision ID: cl145persistentsessions
Revises: cl145structuredaddress
"""

from alembic import op
import sqlalchemy as sa

revision = "cl145persistentsessions"
down_revision = "cl145structuredaddress"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "persistent_auth_sessions",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("session_version", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("current_digest", sa.String(64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False
        ),
        sa.Column(
            "idle_expires_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.Column(
            "absolute_expires_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.Column(
            "revoked_at", sa.DateTime(timezone=True), nullable=True
        ),
    )

    op.create_index(
        "ix_persistent_auth_sessions_user_id",
        "persistent_auth_sessions",
        ["user_id"],
    )

    op.create_index(
        "ix_persistent_auth_sessions_absolute_expires_at",
        "persistent_auth_sessions",
        ["absolute_expires_at"],
    )

    op.create_table(
        "persistent_auth_refresh_tokens",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column(
            "session_id",
            sa.String(32),
            sa.ForeignKey(
                "persistent_auth_sessions.id",
                ondelete="CASCADE",
            ),
            nullable=False,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False
        ),
        sa.Column(
            "rotated_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column("request_digest", sa.String(64), nullable=True),
        sa.Column("replacement_digest", sa.String(64), nullable=True),
    )

    op.create_index(
        "ix_persistent_auth_refresh_tokens_session_id",
        "persistent_auth_refresh_tokens",
        ["session_id"],
    )


def downgrade():
    op.drop_table("persistent_auth_refresh_tokens")
    op.drop_table("persistent_auth_sessions")
