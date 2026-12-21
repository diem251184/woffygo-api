import hmac

from fastapi import Depends, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.security import decode_access_token
from app.models.user import User, UserRole


bearer_scheme = HTTPBearer(auto_error=False)


def _session_version_matches(payload: dict, current_version: int) -> bool:
    # Compatibilidad transitoria QA para JWT anteriores.
    version = payload.get("session_version", None)
    return type(version) is int and version >= 0 and version == current_version


def _get_authenticated_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Falta el token de autenticacion",
            headers={"WWW-Authenticate": "Bearer"},
        )

    payload = decode_access_token(credentials.credentials)
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token invalido o expirado",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_id_str = payload.get("sub")
    if user_id_str is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token sin identificador de usuario",
        )

    try:
        user_id = int(user_id_str)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Identificador de usuario invalido",
        )

    user = db.get(User, user_id, populate_existing=True)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario no encontrado",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Usuario desactivado",
        )
    if not _session_version_matches(payload, user.auth_session_version):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sesion revocada. Inicia sesion nuevamente.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if "sid" in payload:
        from app.services.persistent_sessions import (
            validate_access_session,
        )

        validate_access_session(db, payload, user)

    return user



def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    user = _get_authenticated_user(credentials, db)

    if user.role == UserRole.VETERINARY:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acceso exclusivo al portal veterinario",
        )

    return user


def get_veterinary_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    user = _get_authenticated_user(credentials, db)

    if user.role != UserRole.VETERINARY:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acceso reservado a veterinarias",
        )

    return user



def get_identity_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    return _get_authenticated_user(credentials, db)


def require_role(*allowed: UserRole):
    def checker(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No tenes permisos para esta accion",
            )
        return current_user
    return checker


def require_admin_or_cron(
    x_cron_secret: str | None = Header(default=None, alias="X-Cron-Secret"),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User | None:
    """Permite el acceso de dos maneras:

    1) Cron externo: manda el header X-Cron-Secret con el valor de CRON_SECRET.
       En este caso devuelve None (no hay usuario humano detras).
    2) Admin logueado: manda Bearer token con rol admin.

    Si CRON_SECRET esta vacio en el entorno, la via cron queda deshabilitada
    y solo funciona la via admin.
    """
    if (
        x_cron_secret is not None
        and settings.CRON_SECRET
        and hmac.compare_digest(x_cron_secret, settings.CRON_SECRET)
    ):
        return None

    user = get_current_user(credentials=credentials, db=db)
    if user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tenes permisos para esta accion",
        )
    return user