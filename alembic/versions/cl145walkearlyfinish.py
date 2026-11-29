"""Independent early walk completion review."""

from alembic import op
import sqlalchemy as sa

revision = "cl145walkearlyfinish"
down_revision = "cl145walkreceipt"
branch_labels = None
depends_on = None


def upgrade():
    columns = (
        sa.Column(
            "walk_early_finish_reason",
            sa.String(40),
            nullable=True,
        ),
        sa.Column(
            "walk_early_finish_note",
            sa.String(500),
            nullable=True,
        ),
        sa.Column(
            "walk_early_review_resolved_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column(
            "walk_early_review_resolved_by_id",
            sa.Integer(),
            nullable=True,
        ),
        sa.Column(
            "walk_early_review_resolution",
            sa.String(32),
            nullable=True,
        ),
        sa.Column(
            "walk_early_review_resolution_note",
            sa.String(500),
            nullable=True,
        ),
    )

    for column in columns:
        op.add_column("bookings", column)

    op.create_check_constraint(
        "ck_bookings_walk_early_finish",
        "bookings",
        """
        (
            walk_early_finish_reason IS NULL
            AND walk_early_finish_note IS NULL
        )
        OR
        (
            walk_early_finish_reason IS NOT NULL
            AND walk_early_finish_reason IN (
                'VETERINARY_EMERGENCY',
                'PET_HEALTH',
                'SAFETY_RISK',
                'UNSAFE_WEATHER',
                'OWNER_REQUEST',
                'PROVIDER_EMERGENCY',
                'OTHER'
            )
            AND service_type = 'WALK'
            AND status = 'COMPLETED'
            AND provider_id IS NOT NULL
            AND started_at IS NOT NULL
            AND finished_at IS NOT NULL
            AND finished_at >= started_at
            AND duration_minutes > 0
            AND EXTRACT(
                EPOCH FROM (finished_at - started_at)
            ) < duration_minutes * 60
            AND (
                walk_early_finish_reason <> 'OTHER'
                OR (
                    walk_early_finish_note IS NOT NULL
                    AND length(
                        btrim(walk_early_finish_note)
                    ) > 0
                )
            )
        )
        """,
    )

    op.create_check_constraint(
        "ck_bookings_walk_early_review",
        "bookings",
        """
        (
            walk_early_review_resolved_at IS NULL
            AND walk_early_review_resolved_by_id IS NULL
            AND walk_early_review_resolution IS NULL
            AND walk_early_review_resolution_note IS NULL
        )
        OR
        (
            walk_early_finish_reason IS NOT NULL
            AND walk_early_review_resolved_at IS NOT NULL
            AND walk_early_review_resolved_at >= finished_at
            AND walk_early_review_resolved_by_id IS NOT NULL
            AND walk_early_review_resolved_by_id > 0
            AND walk_early_review_resolution IS NOT NULL
            AND walk_early_review_resolution IN (
                'RELEASE_AUTHORIZED',
                'REFUND_CONFIRMED'
            )
            AND walk_early_review_resolution_note IS NOT NULL
            AND length(
                btrim(walk_early_review_resolution_note)
            ) > 0
        )
        """,
    )


def downgrade():
    raise RuntimeError(
        "Downgrade blocked to preserve early completion evidence."
    )
