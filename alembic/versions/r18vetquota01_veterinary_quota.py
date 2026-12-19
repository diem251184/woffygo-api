"""Independent veterinary search quotas."""

from alembic import op
import sqlalchemy as sa

revision = "r18vetquota01"
down_revision = "cl145persistentsessions"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "veterinary_daily_quota",
        sa.Column("quota_day", sa.Date(), primary_key=True),
        sa.Column("used", sa.Integer(), nullable=False),
        sa.CheckConstraint("used >= 0", name="ck_vet_daily_used"),
    )

    op.create_table(
        "veterinary_user_quota",
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("quota_day", sa.Date(), nullable=False),
        sa.Column("used", sa.Integer(), nullable=False),
        sa.Column(
            "next_allowed_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.CheckConstraint("used >= 0", name="ck_vet_user_used"),
    )


def downgrade():
    op.drop_table("veterinary_user_quota")
    op.drop_table("veterinary_daily_quota")
