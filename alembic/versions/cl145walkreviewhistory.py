"""Preserve early walk administrative decision history."""

from alembic import op
import sqlalchemy as sa

revision = "cl145walkreviewhistory"
down_revision = "cl145walkearlyfinish"
branch_labels = None
depends_on = None


def upgrade():

    op.drop_constraint(
        "ck_bookings_walk_early_review",
        "bookings",
        type_="check",
    )

    op.create_check_constraint(
        "ck_bookings_walk_early_review",
        "bookings",
        "\n        (\n            walk_early_review_resolved_at IS NULL\n            AND walk_early_review_resolved_by_id IS NULL\n            AND walk_early_review_resolution IS NULL\n            AND walk_early_review_resolution_note IS NULL\n        )\n        OR\n        (\n            walk_early_finish_reason IS NOT NULL\n            AND walk_early_review_resolved_at IS NOT NULL\n            AND walk_early_review_resolved_at >= finished_at\n            AND walk_early_review_resolved_by_id IS NOT NULL\n            AND walk_early_review_resolved_by_id > 0\n            AND walk_early_review_resolution IS NOT NULL\n            AND walk_early_review_resolution IN (\n                'RELEASE_AUTHORIZED',\n                'RELEASE_DENIED',\n                'REFUND_CONFIRMED'\n            )\n            AND walk_early_review_resolution_note IS NOT NULL\n            AND length(\n                btrim(walk_early_review_resolution_note)\n            ) > 0\n        )\n        ",
    )

    op.create_table(
        "walk_early_review_events",
        sa.Column(
            "id",
            sa.Integer(),
            primary_key=True,
            autoincrement=True,
        ),
        sa.Column(
            "booking_id",
            sa.Integer(),
            sa.ForeignKey(
                "bookings.id",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column(
            "previous_resolution",
            sa.String(32),
            nullable=True,
        ),
        sa.Column(
            "resolution",
            sa.String(32),
            nullable=False,
        ),
        sa.Column(
            "note",
            sa.String(500),
            nullable=False,
        ),
        sa.Column(
            "admin_id",
            sa.Integer(),
            nullable=False,
        ),
        sa.Column(
            "decided_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.Column(
            "historical_import",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.UniqueConstraint(
            "booking_id",
            "resolution",
            name="uq_walk_early_review_event_resolution",
        ),
        sa.CheckConstraint(
            "admin_id > 0",
            name="ck_walk_review_event_admin",
        ),
        sa.CheckConstraint(
            "length(btrim(note)) BETWEEN 1 AND 500",
            name="ck_walk_review_event_note",
        ),
        sa.CheckConstraint(
            """
            (
                previous_resolution IS NULL
                AND resolution IN (
                    'RELEASE_AUTHORIZED',
                    'RELEASE_DENIED',
                    'REFUND_CONFIRMED'
                )
            )
            OR
            (
                previous_resolution IS NOT NULL
                AND previous_resolution = 'RELEASE_DENIED'
                AND resolution = 'REFUND_CONFIRMED'
            )
            """,
            name="ck_walk_review_event_transition",
        ),
    )

    op.create_index(
        "ix_walk_early_review_events_booking",
        "walk_early_review_events",
        ["booking_id", "id"],
    )

    # Import actual historical decisions.
    # Preserve the original administrator, timestamp
    # and exact note without reconstructing evidence.

    op.execute(
        """
        INSERT INTO walk_early_review_events (
            booking_id,
            previous_resolution,
            resolution,
            note,
            admin_id,
            decided_at,
            historical_import
        )
        SELECT
            id,
            NULL,
            walk_early_review_resolution,
            walk_early_review_resolution_note,
            walk_early_review_resolved_by_id,
            walk_early_review_resolved_at,
            TRUE
        FROM bookings
        WHERE walk_early_review_resolved_at IS NOT NULL
        """
    )

    # Application-level decisions are append-only.
    # Also reject ordinary UPDATE and DELETE statements
    # against this evidence table.

    op.execute(
        """
        CREATE FUNCTION reject_walk_review_event_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $function$
        BEGIN
            RAISE EXCEPTION
                'Administrative review history is append-only';
            RETURN NULL;
        END;
        $function$
        """
    )

    op.execute(
        """
        CREATE TRIGGER trg_walk_review_events_immutable
        BEFORE UPDATE OR DELETE
        ON walk_early_review_events
        FOR EACH ROW
        EXECUTE FUNCTION
            reject_walk_review_event_mutation()
        """
    )

    # Preserve imported evidence exactly. New administrative
    # decisions must satisfy the minimum justification length.
    op.create_check_constraint(
        "ck_walk_review_event_new_note_length",
        "walk_early_review_events",
        """
        historical_import
        OR (
            char_length(
                regexp_replace(
                    note,
                    '^[[:space:]]+|[[:space:]]+$',
                    '',
                    'g'
                )
            ) BETWEEN 10 AND 500
        )
        """,
    )


def downgrade():
    raise RuntimeError(
        "Downgrade blocked to preserve administrative evidence."
    )
