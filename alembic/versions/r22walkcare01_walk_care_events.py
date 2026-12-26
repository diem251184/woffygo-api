"""Add independent WALK care events.

Revision ID: r22walkcare01
Revises: r22bilateral01
"""

from alembic import op
import sqlalchemy as sa

revision = "r22walkcare01"
down_revision = "r22bilateral01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "walk_care_events",
        sa.Column(
            "booking_id",
            sa.Integer(),
            sa.ForeignKey("bookings.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "event_id",
            sa.String(36),
            primary_key=True,
        ),
        sa.Column(
            "provider_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('WATER','PEE','POOP','REST')",
            name="ck_walk_care_kind",
        ),
        sa.CheckConstraint(
            "received_at >= occurred_at",
            name="ck_walk_care_chronology",
        ),
    )

    op.create_index(
        "ix_walk_care_booking_occurred",
        "walk_care_events",
        ["booking_id", "occurred_at"],
    )


def downgrade():
    raise RuntimeError(
        "Forward-only migration: preserve WALK care history."
    )