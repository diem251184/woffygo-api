"""CL145 owner identity verification."""
from alembic import op
import sqlalchemy as sa

revision = "cl145ownerkyc"
down_revision = "cl145authrate"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "owner_verifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "user_id", sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.String(16), nullable=False,
                  server_default="pending"),
        sa.Column("version", sa.Integer(), nullable=False,
                  server_default="1"),
        sa.Column("dni_front_url", sa.String(500), nullable=False),
        sa.Column("dni_back_url", sa.String(500), nullable=False),
        sa.Column("selfie_url", sa.String(500), nullable=False),
        sa.Column("identity_fingerprint", sa.String(64), nullable=False),
        sa.Column("rejection_reason", sa.String(500), nullable=True),
        sa.Column(
            "reviewed_by_admin_id", sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "submitted_at", sa.DateTime(timezone=True),
            nullable=False, server_default=sa.func.now(),
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True),
            nullable=False, server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True),
            nullable=False, server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("user_id", name="uq_owner_kyc_user"),
        sa.CheckConstraint(
            "status IN ('missing', 'pending', 'approved', 'rejected')",
            name="ck_owner_kyc_status",
        ),
        sa.CheckConstraint("version >= 1", name="ck_owner_kyc_version"),
        sa.CheckConstraint(
            "identity_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_owner_kyc_fingerprint",
        ),
        sa.CheckConstraint(
            "length(trim(dni_front_url)) > 0 AND "
            "length(trim(dni_back_url)) > 0 AND "
            "length(trim(selfie_url)) > 0",
            name="ck_owner_kyc_documents",
        ),
        sa.CheckConstraint(
            "(status IN ('approved', 'rejected') "
            "AND reviewed_at IS NOT NULL) OR "
            "(status IN ('missing', 'pending') "
            "AND reviewed_at IS NULL AND reviewed_by_admin_id IS NULL)",
            name="ck_owner_kyc_review",
        ),
        sa.CheckConstraint(
            "(status = 'rejected' AND rejection_reason IS NOT NULL "
            "AND length(trim(rejection_reason)) > 0) OR "
            "(status <> 'rejected' AND rejection_reason IS NULL)",
            name="ck_owner_kyc_rejection",
        ),
    )
    op.create_table(
        "owner_verification_history",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "verification_id", sa.Integer(),
            sa.ForeignKey("owner_verifications.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column(
            "actor_user_id", sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True),
            nullable=False, server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "action IN ('submitted', 'approved', 'rejected', 'invalidated')",
            name="ck_owner_kyc_history_action",
        ),
        sa.CheckConstraint(
            "version >= 1",
            name="ck_owner_kyc_history_version",
        ),
        sa.CheckConstraint(
            "action <> 'rejected' OR "
            "(note IS NOT NULL AND length(trim(note)) > 0)",
            name="ck_owner_kyc_history_reason",
        ),
        sa.UniqueConstraint(
            "verification_id", "version", "action",
            name="uq_owner_kyc_history_event",
        ),
    )
    op.create_index("ix_owner_kyc_status", "owner_verifications", ["status"])
    op.create_index("ix_owner_kyc_history_verification", "owner_verification_history", ["verification_id"])


def downgrade():
    bind = op.get_bind()
    populated = bind.execute(sa.text(
        "SELECT EXISTS (SELECT 1 FROM owner_verifications) "
        "OR EXISTS (SELECT 1 FROM owner_verification_history)"
    )).scalar_one()
    if populated:
        raise RuntimeError("Downgrade blocked: owner KYC records exist")
    op.drop_index("ix_owner_kyc_history_verification", table_name="owner_verification_history")
    op.drop_index("ix_owner_kyc_status", table_name="owner_verifications")
    op.drop_table("owner_verification_history")
    op.drop_table("owner_verifications")
