
"""Add reciprocal veterinary-independent booking reputation."""

from alembic import op
import sqlalchemy as sa

revision = "r22bilateral01"
down_revision = "r21vetportal01"
branch_labels = None
depends_on = None


def upgrade():
    # Existing review records remain intact and immediately visible.
    op.add_column(
        "reviews",
        sa.Column(
            "publish_after",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )

    op.create_table(
        "owner_reviews",
        sa.Column(
            "id",
            sa.Integer(),
            primary_key=True,
            autoincrement=True,
        ),
        sa.Column(
            "walk_id",
            sa.Integer(),
            sa.ForeignKey("bookings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "owner_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "walker_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("rating", sa.Integer(), nullable=False),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "publish_after",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "walk_id",
            name="uq_owner_reviews_walk_id",
        ),
        sa.CheckConstraint(
            "rating BETWEEN 1 AND 5",
            name="ck_owner_reviews_rating",
        ),
        sa.CheckConstraint(
            "owner_id <> walker_id",
            name="ck_owner_reviews_participants",
        ),
    )

    op.create_index(
        "ix_owner_reviews_owner_id",
        "owner_reviews",
        ["owner_id"],
    )

    op.create_index(
        "ix_owner_reviews_walker_id",
        "owner_reviews",
        ["walker_id"],
    )


def downgrade():
    raise RuntimeError(
        "Forward-only migration: preserve reciprocal reviews."
    )
