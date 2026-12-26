"""Private WALK photographs."""

from alembic import op
import sqlalchemy as sa

revision = "r22walkphotos01"
down_revision = "r22walkcare01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "walk_private_photos",
        sa.Column(
            "booking_id",
            sa.Integer(),
            sa.ForeignKey("bookings.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("photo_id", sa.String(36), primary_key=True),
        sa.Column(
            "provider_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("source_mime", sa.String(32), nullable=False),
        sa.Column("prepared_sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("public_id", sa.String(255), nullable=False),
        sa.CheckConstraint(
            "captured_at <= received_at",
            name="ck_walk_private_photo_chronology",
        ),
        sa.CheckConstraint(
            "size_bytes > 0 AND size_bytes <= 5242880",
            name="ck_walk_private_photo_size",
        ),
        sa.CheckConstraint(
            "source_mime IN ('image/jpeg','image/png','image/webp')",
            name="ck_walk_private_photo_mime",
        ),
        sa.UniqueConstraint(
            "public_id", name="uq_walk_private_photo_storage"
        ),
    )

    op.create_index(
        "ix_walk_private_photos_booking_time",
        "walk_private_photos",
        ["booking_id", "captured_at"],
    )


def downgrade():
    raise RuntimeError(
        "Forward-only migration: private photographic records must be preserved."
    )