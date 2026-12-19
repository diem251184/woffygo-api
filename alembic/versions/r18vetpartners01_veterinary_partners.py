"""Verified veterinary partners and advertising campaigns."""

from alembic import op
import sqlalchemy as sa

revision = "r18vetpartners01"
down_revision = "r18vetquota01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "veterinary_partners",

        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("address", sa.String(350), nullable=False),

        sa.Column("latitude", sa.Float(), nullable=False),
        sa.Column("longitude", sa.Float(), nullable=False),

        sa.Column("whatsapp_number", sa.String(20), nullable=True),
        sa.Column("logo_url", sa.String(1000), nullable=True),
        sa.Column("image_url", sa.String(1000), nullable=True),

        sa.Column(
            "location_verified",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "whatsapp_verified",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "advertising_authorized",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),

        sa.Column(
            "created_by",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_by",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),

        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),

        sa.CheckConstraint(
            "latitude BETWEEN -90 AND 90",
            name="ck_vet_partner_latitude",
        ),
        sa.CheckConstraint(
            "longitude BETWEEN -180 AND 180",
            name="ck_vet_partner_longitude",
        ),
        sa.CheckConstraint(
            "NOT (latitude = 0 AND longitude = 0)",
            name="ck_vet_partner_location",
        ),
        sa.CheckConstraint(
            """
            NOT enabled OR (
                location_verified
                AND whatsapp_verified
                AND advertising_authorized
                AND whatsapp_number IS NOT NULL
                AND length(trim(whatsapp_number)) > 0
            )
            """,
            name="ck_vet_partner_publication",
        ),
    )

    op.create_table(
        "veterinary_campaigns",

        sa.Column("id", sa.Integer(), primary_key=True),

        sa.Column(
            "partner_id",
            sa.Integer(),
            sa.ForeignKey(
                "veterinary_partners.id",
                ondelete="RESTRICT",
            ),
            nullable=False,
        ),

        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("promotional_text", sa.String(500), nullable=True),

        sa.Column(
            "starts_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.Column(
            "ends_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),

        sa.Column(
            "radius_km",
            sa.Integer(),
            nullable=False,
            server_default="60",
        ),

        sa.Column(
            "enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),

        sa.Column(
            "created_by",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_by",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),

        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),

        sa.CheckConstraint(
            "ends_at > starts_at",
            name="ck_vet_campaign_dates",
        ),
        sa.CheckConstraint(
            "radius_km BETWEEN 1 AND 200",
            name="ck_vet_campaign_radius",
        ),
    )

    op.create_index(
        "ix_vet_campaign_partner",
        "veterinary_campaigns",
        ["partner_id"],
    )

    op.create_index(
        "ix_vet_campaign_visibility",
        "veterinary_campaigns",
        ["enabled", "starts_at", "ends_at"],
    )


def downgrade():
    op.drop_index(
        "ix_vet_campaign_visibility",
        table_name="veterinary_campaigns",
    )
    op.drop_index(
        "ix_vet_campaign_partner",
        table_name="veterinary_campaigns",
    )
    op.drop_table("veterinary_campaigns")
    op.drop_table("veterinary_partners")
