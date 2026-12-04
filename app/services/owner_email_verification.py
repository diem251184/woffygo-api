"""Email verification for an authenticated existing owner."""

import hashlib
import hmac
import json
import re
import secrets

from datetime import datetime, timedelta, timezone
from email_validator import validate_email, EmailNotValidError
from fastapi import HTTPException
from sqlalchemy import func

from app.core.config import settings
from app.core.auth_rate_limit import reserve_auth_email
from app.models.user import User
from app.models.owner_email_challenge import OwnerEmailChallenge
from app.services import email as email_service
from app.services.owner_verification import lock_owner
from app.services.registration_email import (
    CODE_MINUTES,
    RESEND_SECONDS,
    MAX_SENDS,
    MAX_ATTEMPTS,
)

INVALID_CODE = "Codigo invalido o vencido. Solicita uno nuevo."


def lock_current_owner(db, current_user):
    user_id = current_user.id
    version = current_user.auth_session_version
    original_email = current_user.email

    owner = lock_owner(db, user_id)

    if (
        owner.auth_session_version != version
        or owner.email != original_email
    ):
        raise HTTPException(401, "Sesion no vigente.")

    return owner


def authorized_email(db, owner):
    from app.routers.auth import _registration_email_domain_allowed

    try:
        address = validate_email(
            owner.email,
            check_deliverability=False,
        ).normalized
    except EmailNotValidError:
        raise HTTPException(
            409,
            "Tu correo requiere regularizacion administrativa.",
        ) from None

    if not _registration_email_domain_allowed(address):
        raise HTTPException(
            409,
            "Tu correo requiere regularizacion administrativa.",
        )

    duplicate = (
        db.query(User.id)
        .filter(
            func.lower(User.email) == owner.email.lower(),
            User.id != owner.id,
        )
        .first()
    )

    if duplicate is not None:
        raise HTTPException(
            409,
            "Tu correo requiere regularizacion administrativa.",
        )

    return address


def code_digest(owner, code):
    secret = settings.SECRET_KEY

    if hasattr(secret, "get_secret_value"):
        secret = secret.get_secret_value()

    if not isinstance(secret, str) or not secret:
        raise HTTPException(
            503, "Servicio temporalmente no disponible."
        )

    message = json.dumps(
        [
            "woffy-owner-email-v1",
            owner.id,
            owner.email,
            owner.auth_session_version,
            code,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    return hmac.new(
        secret.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()


def challenge_valid(row, owner, now):
    return bool(
        row is not None
        and row.user_id == owner.id
        and row.email == owner.email
        and row.session_version == owner.auth_session_version
        and row.code_hash is not None
        and row.used_at is None
        and row.expires_at is not None
        and row.expires_at > now
        and row.failed_attempts < MAX_ATTEMPTS
    )


def request_code(db, current_user):
    owner = lock_current_owner(db, current_user)

    if owner.email_verified_at is not None:
        return {"email_verified": True, "accepted": False}

    destination = authorized_email(db, owner)
    now = datetime.now(timezone.utc)

    row = db.get(
        OwnerEmailChallenge,
        owner.id,
        populate_existing=True,
    )

    if row is None:
        row = OwnerEmailChallenge(
            user_id=owner.id,
            email=owner.email,
            session_version=owner.auth_session_version,
            window_started_at=now,
            sent_count=0,
            failed_attempts=0,
        )
        db.add(row)

    if (
        row.last_sent_at is not None
        and now < row.last_sent_at
                  + timedelta(seconds=RESEND_SECONDS)
    ):
        raise HTTPException(
            429,
            "Espera antes de solicitar otro codigo.",
            headers={"Retry-After": str(RESEND_SECONDS)},
        )

    if now >= row.window_started_at + timedelta(hours=1):
        row.window_started_at = now
        row.sent_count = 0

    if row.sent_count >= MAX_SENDS:
        raise HTTPException(
            429, "Limite de envios alcanzado."
        )

    # Compartir el presupuesto existente.
    # No ampliar los cupos de Resend.
    if not reserve_auth_email(db, "registration_code"):
        raise HTTPException(
            429, "Limite de envios alcanzado."
        )

    code = f"{secrets.randbelow(100_000_000):08d}"

    row.email = owner.email
    row.session_version = owner.auth_session_version
    row.code_hash = code_digest(owner, code)
    row.expires_at = now + timedelta(minutes=CODE_MINUTES)
    row.last_sent_at = now
    row.sent_count += 1
    row.failed_attempts = 0
    row.used_at = None

    # Confirmar codigo y presupuesto antes del envio.
    db.commit()

    subject = "Woofy Go - Verifica tu correo"

    html = (
        "<div style='font-family:Arial,sans-serif;"
        "max-width:500px;margin:auto;padding:24px'>"
        "<h1 style='color:#1B4332'>Woofy Go</h1>"
        "<p>Confirma el correo de tu cuenta existente.</p>"
        f"<h2 style='letter-spacing:5px'>{code}</h2>"
        "<p>Ingresa este codigo en Mi verificacion. "
        "Caduca en 30 minutos.</p>"
        "<p>No lo compartas con nadie.</p></div>"
    )

    plain = (
        f"Woofy Go - Codigo de tu cuenta: {code}. "
        "Caduca en 30 minutos. No lo compartas."
    )

    if not email_service.send_email(
        destination, subject, html, plain
    ):
        # Conservar el limite y el codigo emitido:
        # una respuesta incierta no autoriza reenvio inmediato.
        raise HTTPException(
            503,
            "No se pudo confirmar el envio. "
            "Espera antes de solicitar otro codigo.",
        )

    return {"email_verified": False, "accepted": True}


def confirm_code(db, current_user, code):
    if (
        not isinstance(code, str)
        or re.fullmatch(r"[0-9]{8}", code) is None
    ):
        raise HTTPException(400, INVALID_CODE)

    owner = lock_current_owner(db, current_user)

    if owner.email_verified_at is not None:
        raise HTTPException(409, "El correo ya esta verificado.")

    authorized_email(db, owner)

    row = db.get(
        OwnerEmailChallenge,
        owner.id,
        populate_existing=True,
    )

    now = datetime.now(timezone.utc)

    if not challenge_valid(row, owner, now):
        raise HTTPException(400, INVALID_CODE)

    if not hmac.compare_digest(
        row.code_hash,
        code_digest(owner, code),
    ):
        row.failed_attempts += 1

        if row.failed_attempts >= MAX_ATTEMPTS:
            row.code_hash = None

        db.commit()

        raise HTTPException(400, INVALID_CODE)

    row.used_at = now
    row.code_hash = None
    owner.email_verified_at = now

    # Consumo y verificacion en una sola transaccion.
    db.commit()

    return {"email_verified": True}
