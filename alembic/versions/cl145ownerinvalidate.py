"""Invalidate owner KYC after identity changes."""
from alembic import op

revision = "cl145ownerinvalidate"
down_revision = "cl145ownerkyc"
branch_labels = None
depends_on = None

FUNCTION_SQL = "\nCREATE FUNCTION public.woffy_owner_kyc_invalidate()\nRETURNS trigger\nLANGUAGE plpgsql\nSET search_path = pg_catalog, public\nAS $$\nBEGIN\n    IF OLD.role::text <> 'owner' THEN\n        RETURN NEW;\n    END IF;\n\n    IF (\n        OLD.full_name IS DISTINCT FROM NEW.full_name\n        OR OLD.email IS DISTINCT FROM NEW.email\n        OR OLD.phone IS DISTINCT FROM NEW.phone\n        OR OLD.dni_number IS DISTINCT FROM NEW.dni_number\n        OR OLD.address IS DISTINCT FROM NEW.address\n        OR OLD.birth_date IS DISTINCT FROM NEW.birth_date\n        OR OLD.role IS DISTINCT FROM NEW.role\n        OR (\n            OLD.email_verified_at IS NOT NULL\n            AND NEW.email_verified_at IS NULL\n        )\n    ) THEN\n\n        WITH invalidated AS (\n            UPDATE public.owner_verifications\n            SET status = 'missing',\n                rejection_reason = NULL,\n                reviewed_by_admin_id = NULL,\n                reviewed_at = NULL,\n                updated_at = statement_timestamp()\n            WHERE user_id = NEW.id\n              AND status IN ('pending', 'approved')\n            RETURNING id, version\n        )\n        INSERT INTO public.owner_verification_history (\n            verification_id,\n            version,\n            action,\n            actor_user_id,\n            note\n        )\n        SELECT\n            id,\n            version,\n            'invalidated',\n            NULL,\n            'Invalidacion automatica por cambio de identidad.'\n        FROM invalidated;\n\n    END IF;\n\n    RETURN NEW;\nEND;\n$$;\n"
TRIGGER_SQL = '\nCREATE TRIGGER trg_owner_kyc_invalidate\nAFTER UPDATE OF\n    full_name,\n    email,\n    phone,\n    dni_number,\n    address,\n    birth_date,\n    role,\n    email_verified_at\nON public.users\nFOR EACH ROW\nEXECUTE FUNCTION public.woffy_owner_kyc_invalidate();\n'

def upgrade():
    op.execute(FUNCTION_SQL)
    op.execute(TRIGGER_SQL)

def downgrade():
    raise RuntimeError("Downgrade blocked: owner KYC protection is required")
