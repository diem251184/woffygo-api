
"""Independent veterinary portal accounts and invitations."""

from alembic import op
import sqlalchemy as sa

revision = "r21vetportal01"
down_revision = "r18vetstats01"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "ALTER TYPE user_role ADD VALUE IF NOT EXISTS 'veterinary'"
    )

    op.create_table(
        "veterinary_portal_accounts",

        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            primary_key=True,
        ),

        sa.Column(
            "partner_id",
            sa.Integer(),
            sa.ForeignKey(
                "veterinary_partners.id",
                ondelete="RESTRICT",
            ),
            nullable=True,
        ),

        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),

        sa.UniqueConstraint(
            "partner_id",
            name="uq_vet_portal_partner",
        ),
    )

    op.create_table(
        "veterinary_account_invites",

        sa.Column(
            "id",
            sa.Integer(),
            primary_key=True,
            autoincrement=True,
        ),

        sa.Column(
            "email",
            sa.String(255),
            nullable=False,
        ),

        sa.Column(
            "token_digest",
            sa.String(64),
            nullable=False,
        ),

        sa.Column(
            "created_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),

        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),

        sa.Column(
            "expires_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),

        sa.Column(
            "accepted_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),

        sa.Column(
            "accepted_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),

        sa.Column(
            "revoked_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),

        sa.UniqueConstraint(
            "token_digest",
            name="uq_vet_invite_digest",
        ),

        sa.UniqueConstraint(
            "accepted_user_id",
            name="uq_vet_invite_accepted_user",
        ),

        sa.CheckConstraint(
            "expires_at > created_at",
            name="ck_vet_invite_expiration",
        ),

        sa.CheckConstraint(
            "(accepted_at IS NULL) = (accepted_user_id IS NULL)",
            name="ck_vet_invite_acceptance",
        ),

        sa.CheckConstraint(
            "accepted_at IS NULL OR revoked_at IS NULL",
            name="ck_vet_invite_not_revoked",
        ),
    )

    op.create_index(
        "uq_vet_pending_invite_email",
        "veterinary_account_invites",
        ["email"],
        unique=True,
        postgresql_where=sa.text(
            "accepted_at IS NULL AND revoked_at IS NULL"
        ),
    )


def downgrade():
    raise RuntimeError(
        "Forward-only migration: veterinary accounts must be preserved."
    )
