"""Independent owner receipt for completed walks."""

from alembic import op
import sqlalchemy as sa

revision = "cl145walkreceipt"
down_revision = "cl145deliveryreceipt"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "bookings",
        sa.Column(
            "walk_owner_received_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )

    op.create_check_constraint(
        "ck_bookings_walk_owner_receipt",
        "bookings",
        (
            "walk_owner_received_at IS NULL OR ("
            "service_type = 'WALK' AND "
            "status = 'COMPLETED' AND "
            "provider_id IS NOT NULL AND "
            "started_at IS NOT NULL AND "
            "finished_at IS NOT NULL AND "
            "finished_at >= started_at AND "
            "walk_owner_received_at >= finished_at)"
        ),
    )


def downgrade():
    raise RuntimeError(
        "Downgrade blocked to preserve owner receipt evidence."
    )
