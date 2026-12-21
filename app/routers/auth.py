from app.services.push import notify_admin_review
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.auth_rate_limit import auth_rate_limit
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.deps import get_identity_user
from app.core.security import (
    create_access_token,
    generate_reset_token,
    hash_password,
    hash_reset_token,
    verify_password,
)
from app.models.password_reset_token import PasswordResetToken
from app.models.user import User, UserRole
from app.schemas.user import (
    ForgotPasswordRequest,
    RegistrationEmailRequest,
    VerifiedUserCreate,
    PasswordResetResponse,
    ResetPasswordRequest,
    Token,
    UserCreate,
    UserLogin,
    UserResponse,
    UserUpdate,
)
from app.schemas.device_token import DeviceTokenCreate
from app.models.device_token import DeviceToken
from app.services import account
from app.services import email as email_service
from app.services import registration_email


router = APIRouter(prefix="/auth", tags=["auth"])


ALLOWED_REGISTRATION_EMAIL_DOMAINS = frozenset({
    "gmail.com",
    "hotmail.com",
    "outlook.com",
    "live.com",
    "yahoo.com",
    "icloud.com",
    "proton.me",
    "protonmail.com",
    "aol.com",
})


def _registration_email_domain_allowed(email: str) -> bool:
    local, separator, domain = str(email).rpartition("@")
    return bool(
        local
        and separator
        and domain.lower() in ALLOWED_REGISTRATION_EMAIL_DOMAINS
    )


@router.post(
    "/register/email-code", dependencies=[Depends(auth_rate_limit("registration_code"))],
    response_model=PasswordResetResponse,
)
def request_registration_email_code(
    payload: RegistrationEmailRequest,
    db: Session = Depends(get_db),
) -> PasswordResetResponse:
    if not _registration_email_domain_allowed(payload.email):
        raise HTTPException(
            status_code=422,
            detail="El dominio del correo no esta autorizado.",
        )

    registration_email.request_code(db, payload.email)

    return PasswordResetResponse(
        message=(
            "Si el correo puede utilizarse, "
            "recibiras un codigo de verificacion."
        )
    )


@router.post("/register", dependencies=[Depends(auth_rate_limit("registration"))], response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def register(payload: VerifiedUserCreate, db: Session = Depends(get_db)) -> User:
    if not _registration_email_domain_allowed(payload.email):
        raise HTTPException(
            status_code=422,
            detail=(
                "El dominio del correo no está autorizado. "
                "Usá un correo válido de un proveedor admitido. "
                "No se permiten correos temporales o desechables."
            ),
        )

    email = registration_email.canonical_email(payload.email)
    existing = registration_email.find_existing_user(db, email)
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ya existe un usuario con ese email",
        )

    if payload.role not in (UserRole.OWNER, UserRole.WALKER):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No se puede registrar un administrador publicamente",
        )

    verified_at = registration_email.consume_code(
        db, email, payload.verification_code
    )

    user = User(
        email=email,
        email_verified_at=verified_at,
        password_hash=hash_password(payload.password),
        full_name=payload.full_name,
        phone=payload.phone,
        role=payload.role,
        dni_number=payload.dni_number,
        address=payload.address,
        address_street=payload.address_street,
        address_number=payload.address_number,
        address_floor=payload.address_floor,
        address_unit=payload.address_unit,
        address_neighborhood=payload.address_neighborhood,
        address_locality=payload.address_locality,
        address_province=payload.address_province,
        address_postal_code=payload.address_postal_code,
        address_country=payload.address_country,
        birth_date=payload.birth_date,
        emergency_contact=payload.emergency_contact,
        service_type=payload.service_type if payload.role == UserRole.WALKER else "walk",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@router.post("/login", dependencies=[Depends(auth_rate_limit("login"))], response_model=Token)
def login(payload: UserLogin, db: Session = Depends(get_db)) -> Token:
    user = _authenticate_session_login(payload, db)

    token = create_access_token(
        user.id,
        {
            "role": user.role.value,
            "session_version": user.auth_session_version,
        },
    )
    return Token(access_token=token, user=user)

def _authenticate_session_login(
    payload: UserLogin,
    db: Session,
    lock: bool = False,
) -> User:
    query = db.query(User).filter(
        User.email == payload.email
    )

    if lock:
        query = query.populate_existing().with_for_update()

    user = query.first()
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Email o contrasena incorrectos",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Usuario desactivado",
        )
    return user


from fastapi import Response
from app.schemas.persistent_session import (
    PersistentSessionToken,
    RefreshSessionRequest,
    RevokeSessionRequest,
)
from app.services import persistent_sessions


def _session_no_cache(response: Response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


@router.post(
    "/session/login",
    dependencies=[Depends(auth_rate_limit("login"))],
    response_model=PersistentSessionToken,
)
def persistent_login(
    payload: UserLogin,
    response: Response,
    db: Session = Depends(get_db),
):
    _session_no_cache(response)

    user = _authenticate_session_login(
        payload, db, lock=True
    )

    return persistent_sessions.start_session(db, user)


@router.post(
    "/session/refresh",
    dependencies=[Depends(auth_rate_limit("login"))],
    response_model=PersistentSessionToken,
)
def refresh_session(
    payload: RefreshSessionRequest,
    response: Response,
    db: Session = Depends(get_db),
):
    _session_no_cache(response)

    return persistent_sessions.rotate_session(
        db,
        payload.refresh_token,
        payload.request_id,
    )


@router.post(
    "/session/logout",
    dependencies=[Depends(auth_rate_limit("login"))],
)
def revoke_persistent_session(
    payload: RevokeSessionRequest,
    response: Response,
    db: Session = Depends(get_db),
):
    _session_no_cache(response)

    return persistent_sessions.revoke_session(
        db, payload.refresh_token
    )



@router.get("/me", response_model=UserResponse)
def me(current_user: User = Depends(get_identity_user)) -> User:
    return current_user


@router.patch("/me", response_model=UserResponse)
def update_me(
    payload: UserUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> User:
    """Register profile modifications for administrative review."""

    from app.models.user import UserRole
    from app.services.profile_review import request_profile_review

    if current_user.role == UserRole.ADMIN:
        from sqlalchemy import text as sql_text

        # Serializar solicitudes administrativas hasta el commit.
        # Evita que dos administradores queden pending a la vez.
        db.execute(
            sql_text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": 146031},
        )

        # Debe permanecer otro administrador activo y habilitado.
        other_admin = (
            db.query(User.id)
            .filter(
                User.role == UserRole.ADMIN,
                User.is_active.is_(True),
                User.profile_review_status == "clear",
                User.id != current_user.id,
            )
            .first()
        )
        if other_admin is None:
            raise HTTPException(
                status_code=409,
                detail="La edición administrativa requiere otro administrador activo para su revisión",
            )
    elif current_user.role not in (UserRole.OWNER, UserRole.WALKER):
        raise HTTPException(
            status_code=403,
            detail="Esta operación no corresponde al perfil de la cuenta",
        )

    changes = payload.model_dump(exclude_unset=True)

    for required_field in ("full_name", "phone"):
        if required_field in changes and changes[required_field] is None:
            raise HTTPException(
                status_code=422,
                detail="Nombre y teléfono son obligatorios",
            )

    try:
        admin_review = request_profile_review(
            db,
            user_id=current_user.id,
            changes=changes,
        )

        db.commit()
        if admin_review is not None:
            notify_admin_review(db, "profile_review")
        db.refresh(current_user)
        return current_user

    except Exception:
        db.rollback()
        raise

@router.delete("/me", status_code=status.HTTP_204_NO_CONTENT)
def delete_me(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Elimina la cuenta del usuario autenticado (anonimiza datos)."""
    account.delete_account(db, current_user)


@router.post("/device-token", status_code=status.HTTP_204_NO_CONTENT)
def register_device_token(
    payload: DeviceTokenCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # Serializar el registro push con el restablecimiento.
    push_user_id = current_user.id
    push_session_version = current_user.auth_session_version

    push_locked_user = (
        db.query(User)
        .filter(User.id == push_user_id)
        .with_for_update()
        .populate_existing()
        .first()
    )

    if (
        push_locked_user is None
        or not push_locked_user.is_active
        or push_locked_user.auth_session_version
        != push_session_version
    ):
        raise HTTPException(
            status_code=401,
            detail="Sesion invalidada",
        )

    from sqlalchemy import func, text

    # Serialize registration, reassignment and revocation.
    db.execute(text("SELECT pg_advisory_xact_lock(145, 5201)"))

    db.query(DeviceToken).filter(
        DeviceToken.user_id == current_user.id,
        DeviceToken.token != payload.token,
        DeviceToken.is_active.is_(True),
    ).update(
        {"is_active": False},
        synchronize_session=False,
    )

    existing = (
        db.query(DeviceToken)
        .filter(DeviceToken.token == payload.token)
        .with_for_update()
        .populate_existing()
        .first()
    )

    if existing is not None:
        existing.user_id = current_user.id
        existing.platform = payload.platform
        existing.is_active = True
        existing.updated_at = func.clock_timestamp()
    else:
        db.add(DeviceToken(
            user_id=current_user.id,
            token=payload.token,
            platform=payload.platform,
            is_active=True,
        ))

    db.commit()


@router.post("/device-token/revoke", status_code=status.HTTP_204_NO_CONTENT)
def revoke_device_token(
    payload: DeviceTokenCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from sqlalchemy import text

    db.execute(text("SELECT pg_advisory_xact_lock(145, 5201)"))

    # Idempotent and limited to the authenticated owner.
    db.query(DeviceToken).filter(
        DeviceToken.user_id == current_user.id,
        DeviceToken.token == payload.token,
        DeviceToken.is_active.is_(True),
    ).update(
        {"is_active": False},
        synchronize_session=False,
    )

    db.commit()


@router.post("/forgot-password", dependencies=[Depends(auth_rate_limit("forgot_password"))], response_model=PasswordResetResponse)
def forgot_password(
    payload: ForgotPasswordRequest,
    db: Session = Depends(get_db),
) -> PasswordResetResponse:
    user = (
        db.query(User)
        .filter(User.email == payload.email)
        .with_for_update()
        .populate_existing()
        .first()
    )

    if (
        user is not None
        and user.is_active
        and user.email_verified_at is not None
    ):
        now = datetime.now(timezone.utc)

        recent_tokens = db.query(PasswordResetToken).filter(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.created_at >= now - timedelta(hours=1),
        )

        too_soon = recent_tokens.filter(
            PasswordResetToken.created_at >= now - timedelta(seconds=60),
        ).first() is not None

        if too_soon or recent_tokens.count() >= 5:
            db.rollback()
            return PasswordResetResponse(
                message="Si el email esta registrado, te enviamos un link para restablecer la contrasena."
            )

        from app.core.auth_rate_limit import reserve_auth_email
        if not reserve_auth_email(db, "forgot_password"):
            db.rollback()
            return PasswordResetResponse(
                message="Si el email esta registrado, te enviamos un link para restablecer la contrasena."
            )

        (
            db.query(PasswordResetToken)
            .filter(PasswordResetToken.user_id == user.id)
            .filter(PasswordResetToken.used_at.is_(None))
            .update({PasswordResetToken.used_at: now}, synchronize_session=False)
        )

        raw_token = generate_reset_token()
        token_hash = hash_reset_token(raw_token)
        expires_at = now + timedelta(minutes=settings.PASSWORD_RESET_TOKEN_MINUTES)

        db.add(PasswordResetToken(
            user_id=user.id,
            token_hash=token_hash,
            expires_at=expires_at,
        ))
        db.commit()

        email_service.send_password_reset_email(
            to=user.email,
            full_name=user.full_name,
            token=raw_token,
        )

    return PasswordResetResponse(
        message="Si el email esta registrado, te enviamos un link para restablecer la contrasena."
    )


@router.post("/reset-password", dependencies=[Depends(auth_rate_limit("reset_password"))], response_model=PasswordResetResponse)
def reset_password(
    payload: ResetPasswordRequest,
    db: Session = Depends(get_db),
) -> PasswordResetResponse:
    token_hash = hash_reset_token(payload.token)

    user_id = (
        db.query(PasswordResetToken.user_id)
        .filter(PasswordResetToken.token_hash == token_hash)
        .scalar()
    )

    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token invalido o expirado",
        )

    user = (
        db.query(User)
        .filter(User.id == user_id)
        .with_for_update()
        .populate_existing()
        .first()
    )

    if (
        user is None
        or not user.is_active
        or user.email_verified_at is None
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token invalido o expirado",
        )

    row = (
        db.query(PasswordResetToken)
        .filter(
            PasswordResetToken.token_hash == token_hash,
            PasswordResetToken.user_id == user.id,
        )
        .with_for_update()
        .populate_existing()
        .first()
    )

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token invalido o expirado",
        )

    now = datetime.now(timezone.utc)

    expires_at = row.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    # A reset link must belong to the current verified email period.
    verified_at = user.email_verified_at
    issued_at = row.created_at

    if verified_at.tzinfo is None:
        verified_at = verified_at.replace(tzinfo=timezone.utc)

    if issued_at is not None and issued_at.tzinfo is None:
        issued_at = issued_at.replace(tzinfo=timezone.utc)

    if issued_at is None or issued_at <= verified_at:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token invalido o expirado",
        )

    if row.used_at is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Este link ya fue usado",
        )

    if expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token expirado",
        )

    user.password_hash = hash_password(payload.new_password)
    row.used_at = now

    db.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.id != row.id,
        PasswordResetToken.used_at.is_(None),
    ).update(
        {PasswordResetToken.used_at: now},
        synchronize_session=False,
    )

    # Invalidar dispositivos junto con el cambio de contrasena.
    db.query(DeviceToken).filter(
        DeviceToken.user_id == user.id,
        DeviceToken.is_active.is_(True),
    ).update(
        {DeviceToken.is_active: False},
        synchronize_session=False,
    )

    db.commit()

    return PasswordResetResponse(
        message="Contrasena actualizada. Ya podes iniciar sesion con la nueva."
    )


def _redirect_html(deep_link: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Woofy Go - Restablecer contrasena</title>
<style>
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: #1B4332;
    color: #FFFFFF;
    display: flex;
    min-height: 100vh;
    align-items: center;
    justify-content: center;
    padding: 24px;
    box-sizing: border-box;
  }}
  .card {{
    background: #FFFFFF;
    color: #1F2937;
    border-radius: 16px;
    padding: 32px 24px;
    max-width: 420px;
    width: 100%;
    text-align: center;
    box-shadow: 0 10px 30px rgba(0,0,0,0.25);
  }}
  .logo {{
    font-size: 22px;
    font-weight: 800;
    color: #1B4332;
    letter-spacing: 0.5px;
    margin-bottom: 8px;
  }}
  h1 {{
    font-size: 20px;
    margin: 16px 0 8px 0;
    color: #1F2937;
  }}
  p {{
    font-size: 14px;
    color: #6B7280;
    line-height: 21px;
    margin: 0 0 20px 0;
  }}
  .btn {{
    display: inline-block;
    background: #C9A961;
    color: #FFFFFF;
    padding: 14px 28px;
    border-radius: 10px;
    text-decoration: none;
    font-weight: 700;
    font-size: 15px;
    margin-top: 8px;
  }}
  .hint {{
    font-size: 12px;
    color: #9CA3AF;
    margin-top: 20px;
  }}
</style>
</head>
<body>
  <div class="card">
    <div class="logo">Woofy Go</div>
    <h1>Restablecer contrasena</h1>
    <p>Estamos abriendo la app para que puedas elegir una nueva contrasena...</p>
    <a class="btn" href="{deep_link}">Abrir Woofy Go</a>
    <p class="hint">Si no se abre sola, toc&aacute; el bot&oacute;n de arriba.</p>
  </div>
  <script>
    window.location.href = "{deep_link}";
    setTimeout(function() {{
      window.location.href = "{deep_link}";
    }}, 300);
  </script>
</body>
</html>
"""


def _invalid_link_html() -> str:
    return """<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Woofy Go - Link invalido</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: #1B4332; color: #FFFFFF; display: flex; min-height: 100vh;
         align-items: center; justify-content: center; padding: 24px; margin: 0; box-sizing: border-box; }
  .card { background: #FFFFFF; color: #1F2937; border-radius: 16px; padding: 32px 24px;
          max-width: 420px; width: 100%; text-align: center; box-shadow: 0 10px 30px rgba(0,0,0,0.25); }
  .logo { font-size: 22px; font-weight: 800; color: #1B4332; margin-bottom: 12px; }
  h1 { font-size: 20px; margin: 8px 0; color: #B91C1C; }
  p { font-size: 14px; color: #6B7280; line-height: 21px; margin: 0; }
</style>
</head>
<body>
  <div class="card">
    <div class="logo">Woofy Go</div>
    <h1>Link invalido</h1>
    <p>Este link no tiene un token valido. Pedi uno nuevo desde la pantalla de inicio de sesion.</p>
  </div>
</body>
</html>
"""


@router.get("/reset-redirect", response_class=HTMLResponse, include_in_schema=False)
def reset_redirect(token: str = "") -> HTMLResponse:
    # Admitir exclusivamente tokens URL-safe de 32 bytes.
    if (
        not isinstance(token, str)
        or len(token) != 43
        or any(
            char not in
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
            for char in token
        )
    ):
        return _private_reset_redirect_response(
            HTMLResponse(
                content="Enlace de recuperacion invalido.",
                status_code=400,
            )
        )

    if not token or len(token) < 10:
        return _private_reset_redirect_response(HTMLResponse(content=_invalid_link_html(), status_code=400))

    deep_link = f"woffygo://reset-password?token={token}"
    return _private_reset_redirect_response(HTMLResponse(content=_redirect_html(deep_link)))


def _private_reset_redirect_response(value):
    from starlette.responses import Response, HTMLResponse

    response = (
        value
        if isinstance(value, Response)
        else HTMLResponse(content=value)
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


# Regularizacion de cuentas historicas sin correo verificado.

@router.post(
    "/email-regularization/request",
    dependencies=[
        Depends(auth_rate_limit("login")),
        Depends(auth_rate_limit("registration_code")),
    ],
)
def request_email_regularization(
    payload: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services import email_regularization
    from fastapi.responses import JSONResponse

    try:
        result = email_regularization.request_code(
            db, current_user, payload
        )
        return JSONResponse(
            content=result,
            headers={"Cache-Control": "no-store"},
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(
            503, "No se pudo completar la solicitud."
        ) from None


@router.post(
    "/email-regularization/confirm",
    dependencies=[Depends(auth_rate_limit("login"))],
)
def confirm_email_regularization(
    payload: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services import email_regularization
    from fastapi.responses import JSONResponse

    try:
        result = email_regularization.confirm_code(
            db, current_user, payload
        )
        return JSONResponse(
            content=result,
            headers={"Cache-Control": "no-store"},
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(
            503, "No se pudo confirmar la regularizacion."
        ) from None


@router.get("/email-regularization/status")
def email_regularization_status(
    current_user: User = Depends(get_current_user),
):
    from fastapi.responses import JSONResponse

    eligible = bool(
        current_user.is_active
        and current_user.role in (UserRole.OWNER, UserRole.WALKER)
        and current_user.email_verified_at is None
    )

    return JSONResponse(
        content={"eligible": eligible},
        headers={"Cache-Control": "no-store"},
    )
