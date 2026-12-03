"""Version de seguridad y revocacion de sesiones.

Revision ID: cl145authsession
Revises: cl145pethealthgrace
"""

from alembic import op
import sqlalchemy as sa

revision = "cl145authsession"
down_revision = "cl145pethealthgrace"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "users",
        sa.Column(
            "auth_session_version",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )

    op.create_check_constraint(
        "ck_users_auth_session_version_nonnegative",
        "users",
        "auth_session_version >= 0",
    )

    op.execute("""
        CREATE FUNCTION woffy_bump_auth_session_version()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            NEW.auth_session_version :=
                OLD.auth_session_version + 1;
            RETURN NEW;
        END;
        $$;
    """)

    op.execute("""
        CREATE TRIGGER trg_woffy_auth_session_version
        BEFORE UPDATE OF password_hash ON users
        FOR EACH ROW
        WHEN (
            OLD.password_hash IS DISTINCT FROM NEW.password_hash
        )
        EXECUTE FUNCTION woffy_bump_auth_session_version();
    """)


def downgrade():
    op.execute("""
        DROP TRIGGER trg_woffy_auth_session_version ON users;
    """)
    op.execute("""
        DROP FUNCTION woffy_bump_auth_session_version();
    """)

    op.drop_constraint(
        "ck_users_auth_session_version_nonnegative",
        "users",
        type_="check",
    )

    op.drop_column("users", "auth_session_version")
