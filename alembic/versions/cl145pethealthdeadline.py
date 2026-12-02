"""Mandatory pet health documentation deadline."""

from alembic import op
import sqlalchemy as sa

revision = "cl145pethealthdeadline"
down_revision = "cl145walkreviewhistory"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "pets",
        sa.Column(
            "health_documents_due_at",
            sa.DateTime(timezone=True),
            server_default=sa.text(
                "statement_timestamp() + interval '240 hours'"
            ),
            nullable=False,
        ),
    )


def downgrade():
    op.drop_column("pets", "health_documents_due_at")
