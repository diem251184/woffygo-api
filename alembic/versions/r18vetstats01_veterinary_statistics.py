"""Daily unique veterinary advertising interactions."""

from alembic import op
import sqlalchemy as sa

revision = "r18vetstats01"
down_revision = "r18vetpartners01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "veterinary_ad_events",
        sa.Column(
            "campaign_id",
            sa.Integer(),
            sa.ForeignKey("veterinary_campaigns.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("event_day", sa.Date(), primary_key=True),
        sa.Column("event_type", sa.String(30), primary_key=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "event_type IN ('delivery', 'whatsapp_click', 'transport_click')",
            name="ck_veterinary_ad_event_type",
        ),
    )

    op.create_index(
        "ix_veterinary_ad_events_day",
        "veterinary_ad_events",
        ["event_day", "campaign_id"],
    )


def downgrade():
    op.drop_index(
        "ix_veterinary_ad_events_day",
        table_name="veterinary_ad_events",
    )
    op.drop_table("veterinary_ad_events")
