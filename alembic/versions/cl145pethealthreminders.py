"""Persistent mandatory health-document reminders."""

from alembic import op
import sqlalchemy as sa

revision = "cl145pethealthreminders"
down_revision = "cl145pethealthdeadline"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "pet_health_reminders",
        sa.Column(
            "pet_id", sa.Integer(),
            sa.ForeignKey("pets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "milestone", sa.String(12), nullable=False
        ),
        sa.Column(
            "owner_id", sa.Integer(), nullable=False
        ),
        sa.Column(
            "status", sa.String(16), nullable=False
        ),
        sa.Column(
            "claimed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column(
            "finished_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        *[
            sa.Column(
                name, sa.Integer(),
                server_default=sa.text("0"),
                nullable=False,
            )
            for name in (
                "attempted", "accepted",
                "rejected", "uncertain"
            )
        ],
        sa.PrimaryKeyConstraint("pet_id", "milestone"),
        sa.CheckConstraint(
            "milestone IN ('D5','D8','D9','EXPIRED')",
            name="ck_pet_health_reminder_milestone",
        ),
        sa.CheckConstraint(
            "status IN ('CLAIMED','SKIPPED','ATTEMPTED')",
            name="ck_pet_health_reminder_status",
        ),
        sa.CheckConstraint(
            "attempted >= 0 AND accepted >= 0 "
            "AND rejected >= 0 AND uncertain >= 0 "
            "AND attempted = accepted + rejected + uncertain",
            name="ck_pet_health_reminder_counts",
        ),
        sa.CheckConstraint(
            "(status = 'CLAIMED' AND finished_at IS NULL "
            "AND attempted = 0) OR "
            "(status = 'SKIPPED' AND finished_at IS NOT NULL "
            "AND attempted = 0) OR "
            "(status = 'ATTEMPTED' AND finished_at IS NOT NULL "
            "AND attempted > 0)",
            name="ck_pet_health_reminder_completion",
        ),
    )


def downgrade():
    op.drop_table("pet_health_reminders")
