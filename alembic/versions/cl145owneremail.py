"""Independent email verification for existing owners."""
import sqlalchemy as sa
from alembic import op

revision = "cl145owneremail"
down_revision = "cl145ownerinvalidate"
branch_labels = None
depends_on = None

FUNCTION_SQL = "\nCREATE FUNCTION public.woffy_owner_email_invalidate()\nRETURNS trigger\nLANGUAGE plpgsql\nSET search_path = pg_catalog, public\nAS $$\nBEGIN\n    IF OLD.role::text = 'owner'\n       OR NEW.role::text = 'owner' THEN\n\n        IF OLD.email IS DISTINCT FROM NEW.email THEN\n            NEW.email_verified_at := NULL;\n        END IF;\n\n        IF OLD.email IS DISTINCT FROM NEW.email\n           OR OLD.role IS DISTINCT FROM NEW.role\n           OR OLD.is_active IS DISTINCT FROM NEW.is_active\n           OR (\n               OLD.email_verified_at IS NOT NULL\n               AND NEW.email_verified_at IS NULL\n           )\n        THEN\n            UPDATE public.owner_email_challenges\n            SET code_hash = NULL,\n                expires_at = NULL\n            WHERE user_id = OLD.id;\n        END IF;\n    END IF;\n\n    RETURN NEW;\nEND;\n$$;\n"
TRIGGER_SQL = '\nCREATE TRIGGER trg_owner_email_invalidate\nBEFORE UPDATE OF email, role, is_active, email_verified_at\nON public.users\nFOR EACH ROW\nEXECUTE FUNCTION public.woffy_owner_email_invalidate();\n'

def upgrade():
    op.create_table(
        "owner_email_challenges",
        sa.Column(
            "user_id", sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("session_version", sa.Integer(), nullable=False),
        sa.Column("code_hash", sa.String(64), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("last_sent_at", sa.DateTime(timezone=True)),
        sa.Column(
            "window_started_at",
            sa.DateTime(timezone=True), nullable=False,
        ),
        sa.Column("sent_count", sa.Integer(), nullable=False),
        sa.Column("failed_attempts", sa.Integer(), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "sent_count BETWEEN 0 AND 5",
            name="ck_owner_email_sent_count",
        ),
        sa.CheckConstraint(
            "failed_attempts BETWEEN 0 AND 5",
            name="ck_owner_email_failed_attempts",
        ),
        sa.CheckConstraint(
            "session_version >= 0",
            name="ck_owner_email_session_version",
        ),
        sa.CheckConstraint(
            "code_hash IS NULL OR code_hash ~ '^[0-9a-f]{64}$'",
            name="ck_owner_email_hash",
        ),
        sa.CheckConstraint(
            "code_hash IS NULL OR "
            "(expires_at IS NOT NULL AND used_at IS NULL)",
            name="ck_owner_email_lifecycle",
        ),
    )
    op.execute(FUNCTION_SQL)
    op.execute(TRIGGER_SQL)

def downgrade():
    raise RuntimeError("Downgrade blocked: owner email protection is required")
