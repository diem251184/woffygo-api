from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from html import escape

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, EmailStr, Field, SecretStr
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.auth_rate_limit import auth_rate_limit
from app.core.database import get_db
from app.core.deps import require_role
from app.core.security import hash_password
from app.models.user import User, UserRole
from app.routers.veterinary_portal import transaction
from app.services.email import send_email


router = APIRouter(
    prefix="/veterinary-accounts",
    tags=["veterinary-accounts"],
)

admin_required = require_role(UserRole.ADMIN)


class InviteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr


class ActivationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    activation_code: SecretStr
    password: SecretStr
    full_name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=6, max_length=30)


def normalized_email(value):
    return str(value).strip().lower()


def invitation_digest(raw):
    return hashlib.sha256(
        ("woffy-veterinary-invite-v1:" + raw).encode("utf-8")
    ).hexdigest()


def require_admin(user):
    if user.role != UserRole.ADMIN:
        raise HTTPException(403, "Acceso no autorizado")


def existing_user(db, email):
    return db.execute(
        text("""
            SELECT id FROM users
            WHERE lower(email) = :email
            LIMIT 1
        """),
        {"email": email},
    ).mappings().one_or_none()


def activation_values(payload):
    code = payload.activation_code.get_secret_value()
    password = payload.password.get_secret_value()

    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", code):
        raise HTTPException(400, "Invitacion no valida")

    if (
        len(password) < 12
        or len(password.encode("utf-8")) > 72
        or not password.strip()
    ):
        raise HTTPException(
            422,
            "Usa una contrasena de al menos 12 caracteres y hasta 72 bytes",
        )

    name = payload.full_name.strip()
    phone = payload.phone.strip()

    if len(name) < 2 or len(phone) < 6:
        raise HTTPException(422, "Completa tus datos de contacto")

    return {
        "email": normalized_email(payload.email),
        "digest": invitation_digest(code),
        "password": password,
        "full_name": name,
        "phone": phone,
    }


def send_invitation(email, raw):
    subject = "Woofy Go - Activa tu cuenta veterinaria"
    code = escape(raw)

    html = (
        "<h2>Bienvenida a Woofy Go</h2>"
        "<p>Has recibido una invitacion para administrar "
        "tu veterinaria.</p>"
        "<p>Abre Woofy Go y selecciona Activar cuenta veterinaria.</p>"
        "<p>Ingresa tu correo y este codigo privado:</p>"
        "<p><strong>" + code + "</strong></p>"
        "<p>El codigo vence en 24 horas y se utiliza una sola vez. "
        "No lo compartas con terceros.</p>"
        "<p>Si no esperabas esta invitacion, puedes ignorarla.</p>"
    )

    plain = (
        "Woofy Go - Activacion veterinaria\n\n"
        "Abre Woofy Go y selecciona Activar cuenta veterinaria.\n"
        "Codigo privado: " + raw + "\n\n"
        "Valido por 24 horas, un solo uso. No lo compartas."
    )

    try:
        return send_email(
            to=email,
            subject=subject,
            html=html,
            text=plain,
        ) is True
    except Exception:
        return False


@router.post(
    "/admin/invites",
    dependencies=[Depends(auth_rate_limit("registration_code"))],
)
def create_invite(
    payload: InviteRequest,
    user: User = Depends(admin_required),
    db: Session = Depends(get_db),
):
    require_admin(user)

    email = normalized_email(payload.email)

    with transaction(db, write=True):
        # Serializa las altas y el presupuesto de correo del portal.
        db.execute(
            text("SELECT pg_advisory_xact_lock(21014501)"),
            {},
        )

        if existing_user(db, email) is not None:
            raise HTTPException(
                409,
                "Ya existe una cuenta con ese correo",
            )

        limits = db.execute(
            text("""
                SELECT
                    COUNT(*) AS daily_count,
                    COUNT(*) FILTER (
                        WHERE email = :email
                        AND created_at >= CURRENT_TIMESTAMP
                            - INTERVAL '1 hour'
                    ) AS recent_count,
                    COUNT(*) FILTER (
                        WHERE email = :email
                        AND created_at >= CURRENT_TIMESTAMP
                            - INTERVAL '60 seconds'
                    ) AS too_recent
                FROM veterinary_account_invites
                WHERE created_at >= CURRENT_TIMESTAMP
                    - INTERVAL '24 hours'
            """),
            {"email": email},
        ).mappings().one_or_none()

        if limits is None:
            raise HTTPException(503, "Operacion no disponible")

        if (
            limits["daily_count"] >= 20
            or limits["recent_count"] >= 3
            or limits["too_recent"] > 0
        ):
            raise HTTPException(
                429,
                "Limite temporal de invitaciones alcanzado",
            )

        db.execute(
            text("""
                UPDATE veterinary_account_invites
                SET revoked_at = CURRENT_TIMESTAMP
                WHERE email = :email
                  AND accepted_at IS NULL
                  AND revoked_at IS NULL
            """),
            {"email": email},
        )

        raw = secrets.token_urlsafe(32)
        expires = datetime.now(timezone.utc) + timedelta(hours=24)

        row = db.execute(
            text("""
                INSERT INTO veterinary_account_invites
                (
                    email, token_digest, created_by_user_id, expires_at
                )
                VALUES
                (
                    :email, :digest, :actor, :expires_at
                )
                RETURNING id, email, created_at, expires_at
            """),
            {
                "email": email,
                "digest": invitation_digest(raw),
                "actor": user.id,
                "expires_at": expires,
            },
        ).mappings().one_or_none()

        if row is None:
            raise HTTPException(503, "No se pudo crear la invitacion")

        result = dict(row)

    # Se envia solo despues de persistir la invitacion.
    # El codigo no se devuelve al administrador.
    if not send_invitation(email, raw):
        with transaction(db, write=True):
            db.execute(
                text("""
                    UPDATE veterinary_account_invites
                    SET revoked_at = CURRENT_TIMESTAMP
                    WHERE id = :invite_id
                      AND accepted_at IS NULL
                      AND revoked_at IS NULL
                """),
                {"invite_id": result["id"]},
            )

        raise HTTPException(
            503,
            "No se pudo confirmar el envio de la invitacion",
        )

    return {
        **result,
        "status": "PENDING",
        "delivery_accepted": True,
    }


@router.get("/admin/invites")
def list_invites(
    after_id: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    user: User = Depends(admin_required),
    db: Session = Depends(get_db),
):
    require_admin(user)

    with transaction(db):
        rows = db.execute(
            text("""
                SELECT
                    id, email, created_at, expires_at,
                    accepted_at, accepted_user_id, revoked_at,
                    CASE
                        WHEN accepted_at IS NOT NULL THEN 'ACCEPTED'
                        WHEN revoked_at IS NOT NULL THEN 'REVOKED'
                        WHEN expires_at <= CURRENT_TIMESTAMP THEN 'EXPIRED'
                        ELSE 'PENDING'
                    END AS status
                FROM veterinary_account_invites
                WHERE id > :after_id
                ORDER BY id
                LIMIT :limit
            """),
            {"after_id": after_id, "limit": limit},
        ).mappings().all()

        return [dict(row) for row in rows]


@router.post("/admin/invites/{invite_id}/revoke")
def revoke_invite(
    invite_id: int,
    user: User = Depends(admin_required),
    db: Session = Depends(get_db),
):
    require_admin(user)

    with transaction(db, write=True):
        row = db.execute(
            text("""
                UPDATE veterinary_account_invites
                SET revoked_at = CURRENT_TIMESTAMP
                WHERE id = :invite_id
                  AND accepted_at IS NULL
                  AND revoked_at IS NULL
                RETURNING id, revoked_at
            """),
            {"invite_id": invite_id},
        ).mappings().one_or_none()

        if row is None:
            raise HTTPException(
                404,
                "Invitacion pendiente no encontrada",
            )

        return {**dict(row), "status": "REVOKED"}


@router.post(
    "/activate",
    dependencies=[Depends(auth_rate_limit("registration"))],
)
def activate_account(
    payload: ActivationRequest,
    db: Session = Depends(get_db),
):
    values = activation_values(payload)

    with transaction(db, write=True):
        invite = db.execute(
            text("""
                SELECT id
                FROM veterinary_account_invites
                WHERE email = :email
                  AND token_digest = :digest
                  AND accepted_at IS NULL
                  AND revoked_at IS NULL
                  AND expires_at > CURRENT_TIMESTAMP
                FOR UPDATE
            """),
            {
                "email": values["email"],
                "digest": values["digest"],
            },
        ).mappings().one_or_none()

        if invite is None:
            raise HTTPException(400, "Invitacion no valida o vencida")

        if existing_user(db, values["email"]) is not None:
            raise HTTPException(400, "Invitacion no valida o vencida")

        user = User(
            email=values["email"],
            full_name=values["full_name"],
            phone=values["phone"],
            password_hash=hash_password(values["password"]),
            email_verified_at=datetime.now(timezone.utc),
            role=UserRole.VETERINARY,
            is_active=True,
            service_type="walk",
        )

        db.add(user)
        db.flush()

        account = db.execute(
            text("""
                INSERT INTO veterinary_portal_accounts (user_id)
                VALUES (:user_id)
                RETURNING user_id
            """),
            {"user_id": user.id},
        ).mappings().one_or_none()

        if account is None:
            raise HTTPException(503, "No se pudo activar la cuenta")

        used = db.execute(
            text("""
                UPDATE veterinary_account_invites
                SET accepted_at = CURRENT_TIMESTAMP,
                    accepted_user_id = :user_id
                WHERE id = :invite_id
                  AND accepted_at IS NULL
                  AND revoked_at IS NULL
                  AND expires_at > CURRENT_TIMESTAMP
                RETURNING id
            """),
            {
                "invite_id": invite["id"],
                "user_id": user.id,
            },
        ).mappings().one_or_none()

        if used is None:
            raise HTTPException(409, "Invitacion ya no disponible")

    return {
        "activated": True,
        "message": "Cuenta activada. Ya puedes iniciar sesion.",
    }