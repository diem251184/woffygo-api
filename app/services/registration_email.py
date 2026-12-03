"""Verificacion de correo previa al registro."""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets

from fastapi import HTTPException
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.user import User, RegistrationEmailChallenge
from app.services import email as email_service


CODE_MINUTES = 30
RESEND_SECONDS = 60
MAX_SENDS = 5
MAX_ATTEMPTS = 5


def canonical_email(email: str) -> str:
    return str(email).strip().lower()


def code_digest(secret: str, email: str, code: str) -> str:
    message = (
        "woffy-registration-email-v1|" + email + "|" + code
    ).encode("utf-8")
    return hmac.new(
        secret.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()


def lock_email(db: Session, email: str) -> None:
    db.execute(
        text(
            "SELECT pg_advisory_xact_lock("
            "hashtextextended(:email_key, 145606))"
        ),
        {"email_key": "woffy:registration:" + email},
    )


def find_existing_user(db: Session, email: str):
    return db.query(User).filter(
        func.lower(User.email) == email
    ).first()


def request_code(db: Session, email: str) -> None:
    email = canonical_email(email)
    lock_email(db, email)

    if find_existing_user(db, email) is not None:
        db.rollback()
        return

    now = datetime.now(timezone.utc)

    row = db.get(
        RegistrationEmailChallenge,
        email,
        populate_existing=True,
    )

    if row is None:
        row = RegistrationEmailChallenge(
            email=email,
            window_started_at=now,
            sent_count=0,
            failed_attempts=0,
        )
        db.add(row)

    if (
        row.last_sent_at is not None
        and now < row.last_sent_at + timedelta(
            seconds=RESEND_SECONDS
        )
    ):
        db.rollback()
        return

    if now >= row.window_started_at + timedelta(hours=1):
        row.window_started_at = now
        row.sent_count = 0

    if row.sent_count >= MAX_SENDS:
        db.rollback()
        return

    from app.core.auth_rate_limit import reserve_auth_email
    if not reserve_auth_email(db, "registration_code"):
        db.rollback()
        return


    code = f"{secrets.randbelow(100_000_000):08d}"

    row.code_hash = code_digest(
        settings.SECRET_KEY, email, code
    )
    row.expires_at = now + timedelta(minutes=CODE_MINUTES)
    row.last_sent_at = now
    row.sent_count += 1
    row.failed_attempts = 0
    row.used_at = None

    db.commit()

    subject = "Woofy Go - Verificacion de correo"

    html = (
        "<div style='font-family:Arial,sans-serif;"
        "max-width:500px;margin:auto;padding:24px'>"
        "<h1 style='color:#1B4332'>Woofy Go</h1>"
        "<p>Tu codigo de verificacion es:</p>"
        f"<h2 style='letter-spacing:5px'>{code}</h2>"
        "<p>Ingresalo en la aplicacion para completar "
        "tu registro. Caduca en 30 minutos.</p>"
        "<p>No compartas este codigo. Si no solicitaste "
        "el registro, ignora este mensaje.</p></div>"
    )

    plain = (
        f"Woofy Go - Codigo de verificacion: {code}. "
        "Caduca en 30 minutos. No lo compartas."
    )

    email_service.send_email(
        email, subject, html, plain
    )


def consume_code(
    db: Session, email: str, code: str
) -> datetime:
    email = canonical_email(email)
    lock_email(db, email)

    if find_existing_user(db, email) is not None:
        raise HTTPException(
            status_code=409,
            detail="Ya existe un usuario con ese email",
        )

    row = db.get(
        RegistrationEmailChallenge,
        email,
        populate_existing=True,
    )

    now = datetime.now(timezone.utc)

    invalid = (
        row is None
        or row.code_hash is None
        or row.used_at is not None
        or row.expires_at is None
        or row.expires_at <= now
        or row.failed_attempts >= MAX_ATTEMPTS
    )

    if invalid:
        raise HTTPException(
            status_code=400,
            detail="Codigo invalido o vencido. Solicita uno nuevo.",
        )

    actual = code_digest(
        settings.SECRET_KEY, email, code
    )

    if not hmac.compare_digest(row.code_hash, actual):
        row.failed_attempts += 1

        if row.failed_attempts >= MAX_ATTEMPTS:
            row.code_hash = None

        db.commit()

        raise HTTPException(
            status_code=400,
            detail="Codigo invalido o vencido. Solicita uno nuevo.",
        )

    row.used_at = now
    row.code_hash = None

    # El registro confirma esta transaccion.
    # No hacer commit antes de crear el usuario.
    return now
