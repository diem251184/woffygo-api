"""Limites persistentes de seguridad para autenticacion."""

import hashlib
import hmac
import ipaddress
import os

from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.database import engine


POLICY = {
    "login": (20, 300),
    "registration_code": (10, 3600),
    "registration": (10, 3600),
    "forgot_password": (10, 3600),
    "reset_password": (10, 900),
}


def normalize_origin(host: str) -> str:
    address = ipaddress.ip_address(host)

    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)

        if address.scope_id is not None:
            raise ValueError("Origen no admitido")

        return str(
            ipaddress.ip_network(
                (address, 64),
                strict=False,
            )
        )

    return str(address)


def origin_digest(secret, origin: str) -> str:
    if hasattr(secret, "get_secret_value"):
        secret = secret.get_secret_value()

    if isinstance(secret, str):
        secret = secret.encode("utf-8")

    if not isinstance(secret, bytes) or not secret:
        raise ValueError("Configuracion no disponible")

    return hmac.new(
        secret,
        ("woffygo:auth-rate:v1:" + origin).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


CONSUME_SQL = """
INSERT INTO auth_rate_limits (
    scope,
    client_key,
    attempts,
    expires_at
)
VALUES (
    :scope,
    :client_key,
    1,
    statement_timestamp()
        + CAST(:window_seconds AS integer)
        * INTERVAL '1 second'
)
ON CONFLICT (scope, client_key)
DO UPDATE SET
    attempts = CASE
        WHEN auth_rate_limits.expires_at
             <= statement_timestamp()
        THEN 1
        ELSE auth_rate_limits.attempts + 1
    END,
    expires_at = CASE
        WHEN auth_rate_limits.expires_at
             <= statement_timestamp()
        THEN EXCLUDED.expires_at
        ELSE auth_rate_limits.expires_at
    END
WHERE
    auth_rate_limits.expires_at <= statement_timestamp()
    OR auth_rate_limits.attempts < :max_attempts
RETURNING attempts
"""


CLEANUP_SQL = """
DELETE FROM auth_rate_limits
WHERE (scope, client_key) IN (
    SELECT scope, client_key
    FROM auth_rate_limits
    WHERE expires_at <= statement_timestamp()
    ORDER BY expires_at
    LIMIT 100
    FOR UPDATE SKIP LOCKED
)
"""


def consume_attempt(
    db_engine,
    scope: str,
    client_key: str,
    max_attempts: int,
    window_seconds: int,
) -> bool:
    # Transaccion independiente.
    # Los errores del endpoint no revierten el contador.
    with db_engine.begin() as connection:
        accepted = connection.execute(
            text(CONSUME_SQL),
            {
                "scope": scope,
                "client_key": client_key,
                "max_attempts": max_attempts,
                "window_seconds": window_seconds,
            },
        ).scalar_one_or_none()

        if accepted is not None:
            connection.execute(text(CLEANUP_SQL))

    return accepted is not None


def request_origin(request: Request) -> str:
    """Resolver el origen segun el entorno autorizado."""
    render = os.environ.get("RENDER") == "true"
    edge_mode = os.environ.get(
        "WOFFY_AUTH_RENDER_FREE_EDGE", ""
    )

    if not render:
        # Desarrollo local: no confiar en cabeceras
        # de identidad suministradas por el cliente.
        if edge_mode not in ("", "0"):
            raise ValueError("Configuracion de origen invalida")

        if request.client is None:
            raise ValueError("Origen no disponible")

        return normalize_origin(request.client.host)

    # Esta politica requiere un Render Free web service
    # sin ingreso desde la red privada.
    if (
        edge_mode != "1"
        or os.environ.get("RENDER_SERVICE_TYPE") != "web"
    ):
        raise ValueError("Proxy no acreditado")

    values = request.headers.getlist("cf-connecting-ip")

    if len(values) != 1:
        raise ValueError("Origen de proxy no disponible")

    value = values[0].strip()

    if not value or "," in value or "%" in value:
        raise ValueError("Origen de proxy invalido")

    return normalize_origin(value)


def auth_rate_limit(scope: str):
    max_attempts, window_seconds = POLICY[scope]

    def guard(request: Request):
        try:
            origin = request_origin(request)

            client_key = origin_digest(
                settings.SECRET_KEY,
                origin,
            )

        except (ValueError, TypeError):
            raise HTTPException(
                status_code=503,
                detail="Servicio temporalmente no disponible.",
            ) from None

        try:
            allowed = consume_attempt(
                engine,
                scope,
                client_key,
                max_attempts,
                window_seconds,
            )

        except SQLAlchemyError:
            # Fallo cerrado: no omitir la proteccion.
            raise HTTPException(
                status_code=503,
                detail="Servicio temporalmente no disponible.",
            ) from None

        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=(
                    "Demasiadas solicitudes. "
                    "Intenta nuevamente mas tarde."
                ),
                headers={
                    "Retry-After": str(window_seconds)
                },
            )

    return guard


# Cupos globales de autenticacion, independientes de la IP.
# No incluyen recordatorios sanitarios ni otros correos.
AUTH_EMAIL_BUDGETS = {
    "registration_code": 30,
    "forgot_password": 20,
}


def email_budget_key(scope: str) -> str:
    if scope not in AUTH_EMAIL_BUDGETS:
        raise ValueError("Cupo no reconocido")

    return hashlib.sha256(
        ("woffygo:global-auth-email:v1:" + scope).encode("ascii")
    ).hexdigest()


def reserve_auth_email(db, scope: str) -> bool:
    """Reservar cupo en la transaccion de emision existente."""
    maximum = AUTH_EMAIL_BUDGETS[scope]

    try:
        accepted = db.execute(
            text(CONSUME_SQL),
            {
                "scope": scope,
                "client_key": email_budget_key(scope),
                "max_attempts": maximum,
                "window_seconds": 86400,
            },
        ).scalar_one_or_none()

    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Servicio temporalmente no disponible.",
        ) from None

    return accepted is not None

def reserve_owner_kyc_attempt(user_id: int) -> None:
    """Limit authenticated owner uploads independently of KYC transactions."""
    import hashlib
    import hmac

    try:
        if type(user_id) is not int or user_id <= 0:
            raise ValueError("Invalid owner identifier")

        secret = settings.SECRET_KEY

        if hasattr(secret, "get_secret_value"):
            secret = secret.get_secret_value()

        if not isinstance(secret, str) or not secret:
            raise ValueError("Invalid rate limit configuration")

        client_key = hmac.new(
            secret.encode("utf-8"),
            f"woffy-owner-kyc-upload-v1:{user_id}".encode("ascii"),
            hashlib.sha256,
        ).hexdigest()

        allowed = consume_attempt(
            engine,
            "owner_kyc_upload",
            client_key,
            10,
            3600,
        )

    except (SQLAlchemyError, ValueError, TypeError):
        raise HTTPException(
            status_code=503,
            detail="Servicio temporalmente no disponible.",
        ) from None

    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=(
                "Demasiados intentos de enviar documentacion. "
                "Intenta nuevamente mas tarde."
            ),
            headers={"Retry-After": "3600"},
        )
