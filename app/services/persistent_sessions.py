from datetime import datetime, timedelta, timezone
import base64
import hashlib
import hmac
import secrets

from fastapi import HTTPException
from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    insert,
    select,
    update,
)
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import create_access_token
from app.models.user import User


metadata = MetaData()

sessions = Table(
    "persistent_auth_sessions",
    metadata,
    Column("id", String(32), primary_key=True),
    Column(
        "user_id",
        Integer,
        ForeignKey(User.__table__.c.id, ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("session_version", Integer, nullable=False),
    Column("role", String(32), nullable=False),
    Column("current_digest", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("idle_expires_at", DateTime(timezone=True), nullable=False),
    Column(
        "absolute_expires_at",
        DateTime(timezone=True),
        nullable=False,
        index=True,
    ),
    Column("revoked_at", DateTime(timezone=True), nullable=True),
)

refresh_tokens = Table(
    "persistent_auth_refresh_tokens",
    metadata,
    Column("digest", String(64), primary_key=True),
    Column(
        "session_id",
        String(32),
        ForeignKey(sessions.c.id, ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("rotated_at", DateTime(timezone=True), nullable=True),
    Column("request_digest", String(64), nullable=True),
    Column("replacement_digest", String(64), nullable=True),
)


# Politica inicial, pendiente de validacion integral.
USER_IDLE = timedelta(days=30)
USER_ABSOLUTE = timedelta(days=90)
ADMIN_IDLE = timedelta(hours=24)
ADMIN_ABSOLUTE = timedelta(days=7)

# Recuperacion acotada de una respuesta perdida.
RETRY_WINDOW = timedelta(seconds=120)


def now_utc():
    return datetime.now(timezone.utc)


def utc(value):
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def unauthorized():
    return HTTPException(
        status_code=401,
        detail="Sesion invalida o expirada",
        headers={"WWW-Authenticate": "Bearer"},
    )


def policy(role):
    if role == "admin":
        return ADMIN_IDLE, ADMIN_ABSOLUTE

    return USER_IDLE, USER_ABSOLUTE


def successor(token, request_id, session_id):
    # El mismo intento puede recuperar su respuesta perdida.
    # No se guarda el token sucesor en texto plano.
    message = (
        "woffygo-refresh-v1:" +
        session_id + ":" + token + ":" + request_id
    ).encode("ascii")

    raw = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        message,
        hashlib.sha256,
    ).digest()

    return base64.urlsafe_b64encode(raw).decode(
        "ascii"
    ).rstrip("=")


def valid_session(row, user, now):
    return (
        row is not None
        and user is not None
        and user.is_active
        and row["revoked_at"] is None
        and row["user_id"] == user.id
        and row["session_version"] == user.auth_session_version
        and row["role"] == user.role.value
        and now < utc(row["idle_expires_at"])
        and now < utc(row["absolute_expires_at"])
    )


def renewal_request_id(token, session_id):
    message = (
        "woffygo-refresh-request-v1:" +
        session_id + ":" + token
    ).encode("ascii")

    return hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()


def issue(user, session_id, token, expires_at):
    access = create_access_token(
        user.id,
        {
            "role": user.role.value,
            "session_version": user.auth_session_version,
            "sid": session_id,
        },
    )

    return {
        "access_token": access,
        "refresh_token": token,
        "session_id": session_id,
        "refresh_request_id": renewal_request_id(
            token, session_id
        ),
        "refresh_expires_at": expires_at,
        "user": user,
    }


def start_session(db: Session, user: User):
    now = now_utc()

    if not user.is_active:
        raise unauthorized()

    idle, absolute = policy(user.role.value)

    session_id = secrets.token_hex(16)
    token = secrets.token_urlsafe(32)
    fingerprint = digest(token)

    hard_expiry = now + absolute
    idle_expiry = min(now + idle, hard_expiry)

    db.execute(
        insert(sessions).values(
            id=session_id,
            user_id=user.id,
            session_version=user.auth_session_version,
            role=user.role.value,
            current_digest=fingerprint,
            created_at=now,
            idle_expires_at=idle_expiry,
            absolute_expires_at=hard_expiry,
        )
    )

    db.execute(
        insert(refresh_tokens).values(
            digest=fingerprint,
            session_id=session_id,
            created_at=now,
        )
    )

    result = issue(
        user, session_id, token, idle_expiry
    )

    db.commit()

    return result


def lookup_token(db, fingerprint):
    return db.execute(
        select(
            sessions.c.id,
            sessions.c.user_id,
        )
        .select_from(
            refresh_tokens.join(
                sessions,
                refresh_tokens.c.session_id == sessions.c.id,
            )
        )
        .where(refresh_tokens.c.digest == fingerprint)
    ).mappings().first()


def revoke_row(db, session_id, now):
    db.execute(
        update(sessions)
        .where(
            sessions.c.id == session_id,
            sessions.c.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )


def rotate_session(
    db: Session,
    token: str,
    request_id: str,
):
    fingerprint = digest(token)
    identity = lookup_token(db, fingerprint)

    if identity is None:
        raise unauthorized()

    # Orden estable de bloqueos:
    # usuario -> sesion -> token.
    user = (
        db.query(User)
        .filter(User.id == identity["user_id"])
        .populate_existing()
        .with_for_update()
        .first()
    )

    row = db.execute(
        select(sessions)
        .where(sessions.c.id == identity["id"])
        .with_for_update()
    ).mappings().first()

    now = now_utc()

    if not valid_session(row, user, now):
        raise unauthorized()

    old = db.execute(
        select(refresh_tokens)
        .where(
            refresh_tokens.c.digest == fingerprint,
            refresh_tokens.c.session_id == row["id"],
        )
        .with_for_update()
    ).mappings().first()

    if old is None:
        raise unauthorized()

    request_hash = digest(request_id)

    new_token = successor(
        token, request_id, row["id"]
    )

    new_digest = digest(new_token)

    if old["rotated_at"] is not None:
        # Reintento del mismo intento: solo se acepta
        # dentro de una ventana breve y si su sucesor
        # continua siendo el token vigente.
        age = now - utc(old["rotated_at"])

        same_attempt = (
            old["request_digest"] is not None
            and hmac.compare_digest(
                old["request_digest"], request_hash
            )
            and old["replacement_digest"] is not None
            and hmac.compare_digest(
                old["replacement_digest"], new_digest
            )
            and hmac.compare_digest(
                row["current_digest"], new_digest
            )
            and timedelta(0) <= age <= RETRY_WINDOW
        )

        if same_attempt:
            result = issue(
                user,
                row["id"],
                new_token,
                utc(row["idle_expires_at"]),
            )
            db.commit()
            return result

        # Reutilizacion no autorizada:
        # revocar toda esta sesion, no otras cuentas
        # ni otros dispositivos del mismo usuario.
        revoke_row(db, row["id"], now)
        db.commit()

        raise unauthorized()

    if not hmac.compare_digest(
        row["current_digest"], fingerprint
    ):
        revoke_row(db, row["id"], now)
        db.commit()

        raise unauthorized()

    idle, _ = policy(user.role.value)

    new_expiry = min(
        now + idle,
        utc(row["absolute_expires_at"]),
    )

    db.execute(
        update(refresh_tokens)
        .where(refresh_tokens.c.digest == fingerprint)
        .values(
            rotated_at=now,
            request_digest=request_hash,
            replacement_digest=new_digest,
        )
    )

    db.execute(
        insert(refresh_tokens).values(
            digest=new_digest,
            session_id=row["id"],
            created_at=now,
        )
    )

    db.execute(
        update(sessions)
        .where(sessions.c.id == row["id"])
        .values(
            current_digest=new_digest,
            idle_expires_at=new_expiry,
        )
    )

    result = issue(
        user, row["id"], new_token, new_expiry
    )

    db.commit()

    return result


def revoke_session(db: Session, token: str):
    identity = lookup_token(db, digest(token))

    if identity is not None:
        revoke_row(db, identity["id"], now_utc())
        db.commit()

    # Respuesta uniforme: no revelar si el token existia.
    return {"revoked": True}


def validate_access_session(db, payload, user):
    # Solo las credenciales nuevas poseen sid.
    # Mantener el contrato de las sesiones R8.
    if "sid" not in payload:
        return

    session_id = payload["sid"]

    if (
        not isinstance(session_id, str)
        or len(session_id) != 32
        or any(c not in "0123456789abcdef" for c in session_id)
    ):
        raise unauthorized()

    row = db.execute(
        select(sessions)
        .where(sessions.c.id == session_id)
    ).mappings().first()

    if not valid_session(row, user, now_utc()):
        raise unauthorized()
