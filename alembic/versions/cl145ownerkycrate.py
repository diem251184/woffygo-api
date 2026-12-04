# Allow authenticated owner KYC upload rate limiting.

from alembic import op
import sqlalchemy as sa

revision = "cl145ownerkycrate"
down_revision = "cl145owneremail"
branch_labels = None
depends_on = None

CONSTRAINT_NAME = 'ck_auth_rate_scope'
OLD_CHECK = "((scope)::text = ANY ((ARRAY['login'::character varying, 'registration_code'::character varying, 'registration'::character varying, 'forgot_password'::character varying, 'reset_password'::character varying])::text[]))"
NEW_CHECK = "(((scope)::text = ANY ((ARRAY['login'::character varying, 'registration_code'::character varying, 'registration'::character varying, 'forgot_password'::character varying, 'reset_password'::character varying])::text[]))) OR (scope = 'owner_kyc_upload')"


def upgrade():
    op.execute(
        "LOCK TABLE public.auth_rate_limits "
        "IN ACCESS EXCLUSIVE MODE"
    )

    actual = op.get_bind().execute(
        sa.text(
            "SELECT pg_get_expr(conbin,conrelid) "
            "FROM pg_constraint "
            "WHERE conrelid=to_regclass('public.auth_rate_limits') "
            "AND contype='c' AND conname=:name"
        ),
        {"name": CONSTRAINT_NAME},
    ).scalar_one_or_none()

    if actual != OLD_CHECK:
        raise RuntimeError("Unexpected rate-limit CHECK")

    op.drop_constraint(
        op.f(CONSTRAINT_NAME),
        "auth_rate_limits",
        type_="check",
        schema="public",
    )

    op.create_check_constraint(
        op.f(CONSTRAINT_NAME),
        "auth_rate_limits",
        NEW_CHECK,
        schema="public",
    )


def downgrade():
    op.execute(
        "LOCK TABLE public.auth_rate_limits "
        "IN ACCESS EXCLUSIVE MODE"
    )

    exists = op.get_bind().execute(
        sa.text(
            "SELECT EXISTS(SELECT 1 "
            "FROM public.auth_rate_limits "
            "WHERE scope=:scope)"
        ),
        {"scope": "owner_kyc_upload"},
    ).scalar_one()

    if exists:
        raise RuntimeError("Existing KYC counters prevent downgrade")

    op.drop_constraint(
        op.f(CONSTRAINT_NAME),
        "auth_rate_limits",
        type_="check",
        schema="public",
    )

    op.create_check_constraint(
        op.f(CONSTRAINT_NAME),
        "auth_rate_limits",
        OLD_CHECK,
        schema="public",
    )
