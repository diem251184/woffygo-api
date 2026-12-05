"""Authenticated regularization of previously unverified email accounts."""

import hashlib
import hmac
import json
import re
import secrets

from datetime import datetime, timedelta, timezone
from email_validator import validate_email, EmailNotValidError
from fastapi import HTTPException
from sqlalchemy import text

from app.core.config import settings
from app.core.security import verify_password
from app.core.auth_rate_limit import reserve_auth_email
from app.models.user import User, UserRole
from app.models.device_token import DeviceToken
from app.models.password_reset_token import PasswordResetToken
from app.models.owner_email_challenge import OwnerEmailChallenge
from app.models.walker_profile import WalkerProfile
from app.models.walker_verification import (
    WalkerVerification,
    WalkerVerificationStatus,
    DocumentStatus,
)
from app.services import email as email_service
from app.services import registration_email

INVALID = "Codigo invalido o vencido. Solicita uno nuevo."
MAX_ATTEMPTS = 5
MAX_REQUESTS = 5
RESEND_SECONDS = 60
CODE_MINUTES = 30


def parse_payload(payload, confirmation=False):
    fields = {"new_email", "password"}

    if confirmation:
        fields.add("code")

    if not isinstance(payload, dict) or set(payload) != fields:
        raise HTTPException(422, "Solicitud invalida.")

    email = payload["new_email"]
    password = payload["password"]

    if (
        not isinstance(email, str)
        or not 1 <= len(email) <= 255
        or not isinstance(password, str)
        or not 1 <= len(password) <= 128
    ):
        raise HTTPException(422, "Solicitud invalida.")

    try:
        destination = validate_email(
            email.strip(),
            check_deliverability=False,
        ).normalized.lower()
    except EmailNotValidError:
        raise HTTPException(422, "Ingresa un correo valido.") from None

    from app.routers.auth import _registration_email_domain_allowed

    if not _registration_email_domain_allowed(destination):
        raise HTTPException(422, "El dominio del correo no esta autorizado.")

    code = payload.get("code")

    if confirmation and (
        not isinstance(code, str)
        or re.fullmatch(r"[0-9]{8}", code) is None
    ):
        raise HTTPException(400, INVALID)

    return destination, password, code


def require_eligible(user):
    if (
        user is None
        or not user.is_active
        or user.role not in (UserRole.OWNER, UserRole.WALKER)
    ):
        raise HTTPException(403, "Cuenta no autorizada.")

    if user.email_verified_at is not None:
        raise HTTPException(
            409, "Este procedimiento solo admite correos no verificados."
        )


def lock_account(db, current_user):
    user_id = current_user.id
    version = current_user.auth_session_version
    previous_email = current_user.email
    role = current_user.role

    user = (
        db.query(User)
        .filter(User.id == user_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )

    require_eligible(user)

    if (
        user.auth_session_version != version
        or user.email != previous_email
        or user.role != role
    ):
        raise HTTPException(401, "Sesion no vigente.")

    return user


def challenge_digest(user, destination, code):
    secret = settings.SECRET_KEY

    if hasattr(secret, "get_secret_value"):
        secret = secret.get_secret_value()

    if not isinstance(secret, str) or not secret:
        raise HTTPException(503, "Servicio temporalmente no disponible.")

    message = json.dumps(
        [
            "woffy-email-regularization-v1",
            user.id,
            user.email,
            user.auth_session_version,
            user.role.value,
            destination,
            code,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    return hmac.new(
        secret.encode("utf-8"), message, hashlib.sha256
    ).hexdigest()


def challenge_valid(row, user, destination, now):
    return bool(
        row is not None
        and row.user_id == user.id
        and row.email == destination
        and row.session_version == user.auth_session_version
        and row.code_hash is not None
        and row.used_at is None
        and row.expires_at is not None
        and row.expires_at > now
        and row.failed_attempts < MAX_ATTEMPTS
    )


def require_available_email(db, user, destination):
    existing = registration_email.find_existing_user(db, destination)

    if existing is not None and existing.id != user.id:
        raise HTTPException(409, "No se puede utilizar ese correo.")


def password_matches(user, password):
    try:
        return bool(verify_password(password, user.password_hash))
    except (ValueError, TypeError):
        return False


def request_code(db, current_user, payload):
    destination, password, _ = parse_payload(payload)

    registration_email.lock_email(db, destination)

    user = lock_account(db, current_user)
    now = datetime.now(timezone.utc)

    row = db.get(
        OwnerEmailChallenge, user.id, populate_existing=True
    )

    if row is None:
        row = OwnerEmailChallenge(
            user_id=user.id,
            email=user.email,
            session_version=user.auth_session_version,
            window_started_at=now,
            sent_count=0,
            failed_attempts=0,
        )
        db.add(row)

    if (
        row.last_sent_at is not None
        and now < row.last_sent_at + timedelta(seconds=RESEND_SECONDS)
    ):
        raise HTTPException(
            429,
            "Espera antes de solicitar otro codigo.",
            headers={"Retry-After": str(RESEND_SECONDS)},
        )

    if now >= row.window_started_at + timedelta(hours=1):
        row.window_started_at = now
        row.sent_count = 0

    if row.sent_count >= MAX_REQUESTS:
        raise HTTPException(429, "Limite de solicitudes alcanzado.")

    # Contar tambien intentos de reautenticacion incorrectos.
    row.last_sent_at = now
    row.sent_count += 1

    if not password_matches(user, password):
        db.commit()
        raise HTTPException(400, "No se pudo confirmar la contrasena.")

    require_available_email(db, user, destination)

    if not reserve_auth_email(db, "registration_code"):
        raise HTTPException(429, "Limite de envios alcanzado.")

    code = f"{secrets.randbelow(100_000_000):08d}"

    row.email = destination
    row.session_version = user.auth_session_version
    row.code_hash = challenge_digest(user, destination, code)
    row.expires_at = now + timedelta(minutes=CODE_MINUTES)
    row.failed_attempts = 0
    row.used_at = None

    db.commit()

    subject = "Woofy Go - Confirma tu nuevo correo"
    plain = (
        f"Tu codigo de regularizacion es {code}. "
        "Caduca en 30 minutos. No lo compartas con nadie."
    )

    html = (
        "<h1>Woofy Go</h1>"
        "<p>Confirma tu nuevo correo electronico.</p>"
        f"<h2>{code}</h2>"
        "<p>Caduca en 30 minutos. No compartas este codigo.</p>"
    )

    if not email_service.send_email(destination, subject, html, plain):
        raise HTTPException(
            503,
            "No se pudo confirmar el envio. Espera antes de reintentar."
        )

    return {"accepted": True}


def invalidate_provider_identity(db, user, now):
    if user.role != UserRole.WALKER:
        return

    verification = (
        db.query(WalkerVerification)
        .filter(WalkerVerification.user_id == user.id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )

    if verification is not None:
        if verification.identity_status in (
            DocumentStatus.PENDING,
            DocumentStatus.APPROVED,
        ):
            verification.identity_status = DocumentStatus.REJECTED
            verification.status = WalkerVerificationStatus.REJECTED
            verification.identity_rejection_reason = (
                "Actualiza tu identidad tras verificar el correo."
            )
            verification.rejection_reason = (
                "Nueva revision de identidad requerida."
            )
            verification.updated_at = now

    db.query(WalkerProfile).filter(
        WalkerProfile.user_id == user.id
    ).update(
        {WalkerProfile.is_online: False},
        synchronize_session=False,
    )


def require_no_active_service(db, user):
    from sqlalchemy import or_
    from app.models.booking import Booking, BookingStatus

    existing = (
        db.query(Booking.id)
        .filter(
            or_(
                Booking.owner_id == user.id,
                Booking.provider_id == user.id,
            ),
            Booking.status.in_(
                (BookingStatus.ACCEPTED, BookingStatus.IN_PROGRESS)
            ),
        )
        .first()
    )

    if existing is not None:
        raise HTTPException(
            409,
            "Finaliza tus servicios aceptados o en curso antes de cambiar el correo.",
        )


def confirm_code(db, current_user, payload):
    destination, password, code = parse_payload(
        payload, confirmation=True
    )

    registration_email.lock_email(db, destination)

    user = lock_account(db, current_user)

    # Mismo orden que el registro de dispositivos:
    # primero usuario, despues bloqueo global push.
    db.execute(text("SELECT pg_advisory_xact_lock(145, 5201)"))
    now = datetime.now(timezone.utc)

    row = db.get(
        OwnerEmailChallenge, user.id, populate_existing=True
    )

    if not challenge_valid(row, user, destination, now):
        raise HTTPException(400, INVALID)

    valid = hmac.compare_digest(
        row.code_hash,
        challenge_digest(user, destination, code),
    )

    if not valid or not password_matches(user, password):
        row.failed_attempts += 1

        if row.failed_attempts >= MAX_ATTEMPTS:
            row.code_hash = None

        db.commit()
        raise HTTPException(400, INVALID)

    require_available_email(db, user, destination)

    require_no_active_service(db, user)

    new_version = user.auth_session_version + 1

    invalidate_provider_identity(db, user, now)

    row.used_at = now
    row.code_hash = None
    row.expires_at = None

    # El trigger OWNER invalida la verificacion anterior.
    # Separar el cambio de email de la confirmacion real.
    user.email = destination
    user.auth_session_version = new_version

    db.flush()
    db.refresh(user)

    if user.email != destination:
        raise HTTPException(409, "No se pudo regularizar el correo.")

    user.email_verified_at = now

    db.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.used_at.is_(None),
    ).update(
        {PasswordResetToken.used_at: now},
        synchronize_session=False,
    )

    db.query(DeviceToken).filter(
        DeviceToken.user_id == user.id,
        DeviceToken.is_active.is_(True),
    ).update(
        {DeviceToken.is_active: False},
        synchronize_session=False,
    )

    db.flush()
    db.refresh(user)

    if (
        user.email != destination
        or user.email_verified_at is None
        or user.auth_session_version != new_version
    ):
        raise HTTPException(409, "No se pudo confirmar la regularizacion.")

    db.commit()

    return {
        "email_verified": True,
        "reauthentication_required": True,
    }
