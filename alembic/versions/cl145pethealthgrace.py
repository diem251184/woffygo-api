"""Prevent health-document grace period resets."""

from alembic import op
import sqlalchemy as sa

revision = "cl145pethealthgrace"
down_revision = "cl145pethealthreminders"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "pet_health_grace_history",
        sa.Column(
            "owner_id", sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column(
            "first_deleted_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
    )

    op.create_table(
        "pet_health_grace_exceptions",
        sa.Column(
            "pet_id", sa.Integer(),
            primary_key=True,
            autoincrement=False,
        ),
        sa.Column(
            "owner_id", sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "restricted_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.Column(
            "original_due_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.Column(
            "granted_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "granted_by", sa.Integer(), nullable=True
        ),
        sa.Column(
            "reason", sa.String(500), nullable=True
        ),
        sa.CheckConstraint(
            "original_due_at = restricted_at + "
            "interval '240 hours'",
            name="ck_pet_grace_original_limit",
        ),
        sa.CheckConstraint(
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


def downgrade():
    op.drop_table("pet_health_grace_exceptions")
    op.drop_table("pet_health_grace_history")
