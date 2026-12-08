"""Structured residential addresses; preserve historical data."""
from alembic import op
import sqlalchemy as sa

revision = "cl145structuredaddress"
down_revision = "cl145ownerkycrate"
branch_labels = None
depends_on = None

ADDRESS_COLUMNS = {'address_street': 80, 'address_number': 20, 'address_floor': 12, 'address_unit': 12, 'address_neighborhood': 40, 'address_locality': 60, 'address_province': 40, 'address_postal_code': 8, 'address_country': 2}
FUNCTION_SQL = "\nCREATE OR REPLACE FUNCTION public.woffy_owner_kyc_invalidate()\nRETURNS trigger\nLANGUAGE plpgsql\nSET search_path = pg_catalog, public\nAS $$\nBEGIN\n    IF OLD.role::text <> 'owner' THEN\n        RETURN NEW;\n    END IF;\n\n    IF (\n        OLD.full_name IS DISTINCT FROM NEW.full_name\n        OR OLD.email IS DISTINCT FROM NEW.email\n        OR OLD.phone IS DISTINCT FROM NEW.phone\n        OR OLD.dni_number IS DISTINCT FROM NEW.dni_number\n        OR OLD.address IS DISTINCT FROM NEW.address\n        OR OLD.address_street IS DISTINCT FROM NEW.address_street\n        OR OLD.address_number IS DISTINCT FROM NEW.address_number\n        OR OLD.address_floor IS DISTINCT FROM NEW.address_floor\n        OR OLD.address_unit IS DISTINCT FROM NEW.address_unit\n        OR OLD.address_neighborhood IS DISTINCT FROM NEW.address_neighborhood\n        OR OLD.address_locality IS DISTINCT FROM NEW.address_locality\n        OR OLD.address_province IS DISTINCT FROM NEW.address_province\n        OR OLD.address_postal_code IS DISTINCT FROM NEW.address_postal_code\n        OR OLD.address_country IS DISTINCT FROM NEW.address_country\n        OR OLD.birth_date IS DISTINCT FROM NEW.birth_date\n        OR OLD.role IS DISTINCT FROM NEW.role\n        OR (\n            OLD.email_verified_at IS NOT NULL\n            AND NEW.email_verified_at IS NULL\n        )\n    ) THEN\n\n        WITH invalidated AS (\n            UPDATE public.owner_verifications\n            SET status = 'missing',\n                rejection_reason = NULL,\n                reviewed_by_admin_id = NULL,\n                reviewed_at = NULL,\n                updated_at = statement_timestamp()\n            WHERE user_id = NEW.id\n              AND status IN ('pending', 'approved')\n            RETURNING id, version\n        )\n        INSERT INTO public.owner_verification_history (\n            verification_id,\n            version,\n            action,\n            actor_user_id,\n            note\n        )\n        SELECT\n            id,\n            version,\n            'invalidated',\n            NULL,\n            'Invalidacion automatica por cambio de identidad.'\n        FROM invalidated;\n\n    END IF;\n\n    RETURN NEW;\nEND;\n$$;\n"
TRIGGER_SQL = '\nCREATE TRIGGER trg_owner_kyc_invalidate\nAFTER UPDATE OF\n    full_name,\n    email,\n    phone,\n    dni_number,\n    address,\n    address_street,\n    address_number,\n    address_floor,\n    address_unit,\n    address_neighborhood,\n    address_locality,\n    address_province,\n    address_postal_code,\n    address_country,\n    birth_date,\n    role,\n    email_verified_at\nON public.users\nFOR EACH ROW\nEXECUTE FUNCTION public.woffy_owner_kyc_invalidate();\n'
CLEANUP_SQL = '\nCREATE FUNCTION public.woffy_clear_legacy_address_parts()\nRETURNS trigger\nLANGUAGE plpgsql\nSET search_path = pg_catalog, public\nAS $$\nBEGIN\n    IF NEW.address IS DISTINCT FROM OLD.address\n       AND ROW(NEW.address_street, NEW.address_number, NEW.address_floor, NEW.address_unit, NEW.address_neighborhood, NEW.address_locality, NEW.address_province, NEW.address_postal_code, NEW.address_country)\n           IS NOT DISTINCT FROM ROW(OLD.address_street, OLD.address_number, OLD.address_floor, OLD.address_unit, OLD.address_neighborhood, OLD.address_locality, OLD.address_province, OLD.address_postal_code, OLD.address_country)\n    THEN\n        NEW.address_street := NULL;\n        NEW.address_number := NULL;\n        NEW.address_floor := NULL;\n        NEW.address_unit := NULL;\n        NEW.address_neighborhood := NULL;\n        NEW.address_locality := NULL;\n        NEW.address_province := NULL;\n        NEW.address_postal_code := NULL;\n        NEW.address_country := NULL;\n    END IF;\n\n    RETURN NEW;\nEND;\n$$;\n'
CLEANUP_TRIGGER = '\nCREATE TRIGGER trg_woffy_clear_legacy_address_parts\nBEFORE UPDATE OF address ON public.users\nFOR EACH ROW\nEXECUTE FUNCTION public.woffy_clear_legacy_address_parts();\n'
ADDRESS_CHECK = "(address_street IS NULL AND address_number IS NULL AND address_floor IS NULL AND address_unit IS NULL AND address_neighborhood IS NULL AND address_locality IS NULL AND address_province IS NULL AND address_postal_code IS NULL AND address_country IS NULL) OR COALESCE(((address_country IS NOT NULL AND btrim(address_country) <> '') AND (address_locality IS NOT NULL AND btrim(address_locality) <> '') AND (address_number IS NOT NULL AND btrim(address_number) <> '') AND (address_postal_code IS NOT NULL AND btrim(address_postal_code) <> '') AND (address_province IS NOT NULL AND btrim(address_province) <> '') AND (address_street IS NOT NULL AND btrim(address_street) <> '') AND (address_neighborhood IS NOT NULL AND btrim(address_neighborhood) <> '') AND address_country = 'AR' AND address_number ~ '^(S/N|[0-9][0-9A-Za-z /-]{0,19})$' AND address_postal_code ~ '^([0-9]{4}|[A-Z][0-9]{4}[A-Z]{3})$' AND address IS NOT NULL AND address = concat_ws(', ', 'Calle: ' || address_street, 'Numero: ' || address_number, 'Piso: ' || address_floor, 'Departamento: ' || address_unit, 'Barrio: ' || address_neighborhood, 'Localidad: ' || address_locality, 'Provincia: ' || address_province, 'CP: ' || address_postal_code, 'Pais: Argentina')), false)"

def upgrade():
    for name, size in ADDRESS_COLUMNS.items():
        op.add_column(
            "users", sa.Column(name, sa.String(size), nullable=True),
            schema="public",
        )

    op.create_check_constraint(
        "ck_users_structured_address", "users", ADDRESS_CHECK,
        schema="public",
    )
    op.execute(CLEANUP_SQL)
    op.execute(CLEANUP_TRIGGER)
    op.execute(FUNCTION_SQL)
    op.execute("DROP TRIGGER trg_owner_kyc_invalidate ON public.users")
    op.execute(TRIGGER_SQL)

def downgrade():
    raise RuntimeError("Downgrade bloqueado: protege domicilios estructurados.")
