from app.services.push import notify_admin_review
from datetime import datetime, timezone, date
from fastapi import Form
from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, UploadFile, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_role
from app.models.user import User, UserRole
from app.models.walker_profile import WalkerProfile
from app.models.walker_verification import (
    WalkerVerification,
    WalkerVerificationStatus,
    DocumentStatus,
)
from app.schemas.walker_verification import (
    RejectRequest,
    WalkerVerificationOut, WalkerVerificationAdminOut,
    WalkerVerificationStatusOut,
)
from app.services import admin_log, email, push
from app.services.cloudinary_service import upload_kyc_document, delete_kyc_attempt

router = APIRouter(prefix="/walker-verifications", tags=["walker-verifications"])
def _assert_review_version(v: WalkerVerification, reviewed_version: str) -> None:
    """Rechaza decisiones sobre documentacion modificada."""
    try:
        expected = datetime.fromisoformat(
            reviewed_version.replace("Z", "+00:00")
        )
    except (AttributeError, TypeError, ValueError):
        raise HTTPException(status_code=422, detail="Version documental invalida.")

    current = v.updated_at
    if (
        current is None
        or current.tzinfo is None
        or expected.tzinfo is None
        or current.utcoffset() is None
        or expected.utcoffset() is None
        or current != expected
    ):
        raise HTTPException(
            status_code=409,
            detail="La documentacion cambio. Actualiza la ficha y revisala nuevamente.",
        )


def _suspend_provider_availability(db: Session, user_id: int) -> None:
    """Desactiva disponibilidad en la misma transaccion del cambio KYC."""
    profile = (
        db.query(WalkerProfile)
        .filter(WalkerProfile.user_id == user_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if profile is not None:
        profile.is_online = False

def _lock_kyc_provider(
    db: Session,
    user_id: int,
    *,
    error_status: int = 403,
) -> User:
    """Serialize KYC with availability and personal review."""
    user = (
        db.query(User)
        .filter(User.id == user_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )

    if (
        user is None
        or not user.is_active
        or user.role != UserRole.WALKER
    ):
        raise HTTPException(
            status_code=error_status,
            detail="Prestador no habilitado.",
        )

    return user


def _get_or_create_verification(
    db: Session, user_id: int
) -> WalkerVerification:
    _lock_kyc_provider(db, user_id)

    v = (
        db.query(WalkerVerification)
        .filter(WalkerVerification.user_id == user_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )

    if v is None:
        v = WalkerVerification(user_id=user_id)
        db.add(v)
        db.flush()

    return v


def _get_verification_for_decision(
    db: Session, verification_id: int
):
    owner_id = (
        db.query(WalkerVerification.user_id)
        .filter(WalkerVerification.id == verification_id)
        .scalar()
    )

    if owner_id is None:
        raise HTTPException(
            status_code=404,
            detail="Verificacion no encontrada",
        )

    target_user = _lock_kyc_provider(
        db, owner_id, error_status=409
    )

    v = db.get(
        WalkerVerification,
        verification_id,
        with_for_update=True,
        populate_existing=True,
    )

    if v is None or v.user_id != target_user.id:
        raise HTTPException(
            status_code=409,
            detail="La verificacion cambio durante la revision.",
        )

    return v, target_user

def _fill_user_data(out: WalkerVerificationOut, u: User | None) -> WalkerVerificationOut:
    if u:
        out.user_full_name = u.full_name
        out.user_email = u.email
        out.user_phone = u.phone
        out.user_dni_number = u.dni_number
        out.user_address = u.address
        out.user_birth_date = u.birth_date
        out.user_emergency_contact = u.emergency_contact
    return out

def _validate_identity_upload_profile(user, dni_number, address):
    from app.core.residential_address import plausible_birth_date

    if (
        not user.is_active
        or user.role != UserRole.WALKER
    ):
        raise HTTPException(403, "Prestador no habilitado.")

    if user.profile_review_status != "clear":
        raise HTTPException(
            409,
            "Espera la resolucion de tus datos personales antes de presentar identidad.",
        )

    if user.email_verified_at is None:
        raise HTTPException(
            409,
            "Verifica tu correo antes de presentar identidad.",
        )

    dni = (user.dni_number or "").strip()
    domicile = (user.address or "").strip()
    name = (user.full_name or "").strip()
    phone = (user.phone or "").strip()
    birth = user.birth_date

    if (
        len(name.split()) < 2
        or not 6 <= len(phone) <= 30
        or len(dni) not in (7, 8)
        or not dni.isascii()
        or not dni.isdigit()
        or not domicile
        or not plausible_birth_date(birth)
    ):
        raise HTTPException(
            422,
            "Completa tus datos obligatorios desde Mi perfil.",
        )

    if (
        (dni_number is not None and dni_number.strip() != dni)
        or (address is not None and address.strip() != domicile)
    ):
        raise HTTPException(
            409,
            "Actualiza DNI y domicilio mediante la revision de perfil.",
        )


@router.post("/upload/identity", response_model=WalkerVerificationOut)
def upload_identity(
    dni_front: UploadFile = File(...),
    dni_back: UploadFile = File(...),
    selfie: UploadFile = File(...),
    dni_number: str = None,
    address: str = None,
    current_user: User = Depends(require_role(UserRole.WALKER)),
    db: Session = Depends(get_db),
):
    user_id = current_user.id
    session_version = current_user.auth_session_version

    locked_user = _lock_kyc_provider(db, user_id)

    if locked_user.auth_session_version != session_version:
        raise HTTPException(401, "Sesion no vigente.")

    _validate_identity_upload_profile(
        locked_user, dni_number, address
    )

    current_user = locked_user
    v = _get_or_create_verification(db, user_id)
    uploaded_attempts = []
    commit_attempted = False
    try:
        v.dni_front_url = upload_kyc_document(dni_front.file.read(), current_user.id, "dni_front", register_attempt=uploaded_attempts.append)
        v.dni_back_url = upload_kyc_document(dni_back.file.read(), current_user.id, "dni_back", register_attempt=uploaded_attempts.append)
        v.selfie_url = upload_kyc_document(selfie.file.read(), current_user.id, "selfie", register_attempt=uploaded_attempts.append)
        v.identity_status = DocumentStatus.PENDING
        v.status = WalkerVerificationStatus.PENDING
        _suspend_provider_availability(db, current_user.id)
        v.identity_rejection_reason = None
        v.rejection_reason = None
        commit_attempted = True
        db.commit()
        notify_admin_review(db, "provider_identity")
    except Exception as e:
        db.rollback()
        for attempt_id in (uploaded_attempts if not commit_attempted else ()):
            try:
                cleaned = delete_kyc_attempt(attempt_id, current_user.id)
                if not cleaned:
                    print("ADVERTENCIA KYC: limpieza no confirmada")
            except Exception:
                print("ADVERTENCIA KYC: fallo de limpieza compensatoria")
        raise HTTPException(status_code=500, detail="No se pudo procesar la identidad.") from None

    db.refresh(v)
    return _fill_user_data(WalkerVerificationOut.model_validate(v), current_user)

@router.post("/upload/license", response_model=WalkerVerificationOut)
def upload_license(
    license_number: str = Form(...),
    license_class: str = Form(...),
    license_jurisdiction: str = Form(...),
    license_expiration: str = Form(...),
    license_front: UploadFile = File(...),
    license_back: UploadFile = File(...),
    current_user: User = Depends(require_role(UserRole.WALKER)),
    db: Session = Depends(get_db),
):
    v = _get_or_create_verification(db, current_user.id)
    uploaded_attempts = []
    commit_attempted = False
    try:
        v.license_number = license_number
        v.license_class = license_class
        v.license_jurisdiction = license_jurisdiction
        v.license_expiration = datetime.strptime(license_expiration, "%Y-%m-%d").date()
        v.license_front_url = upload_kyc_document(license_front.file.read(), current_user.id, "license_front", register_attempt=uploaded_attempts.append)
        v.license_back_url = upload_kyc_document(license_back.file.read(), current_user.id, "license_back", register_attempt=uploaded_attempts.append)
        v.license_status = DocumentStatus.PENDING
        v.status = WalkerVerificationStatus.PENDING
        _suspend_provider_availability(db, current_user.id)
        v.license_rejection_reason = None
        v.rejection_reason = None
        commit_attempted = True
        db.commit()
        notify_admin_review(db, "provider_license")
    except Exception as e:
        db.rollback()
        for attempt_id in (uploaded_attempts if not commit_attempted else ()):
            try:
                cleaned = delete_kyc_attempt(attempt_id, current_user.id)
                if not cleaned:
                    print("ADVERTENCIA KYC: limpieza no confirmada")
            except Exception:
                print("ADVERTENCIA KYC: fallo de limpieza compensatoria")
        raise HTTPException(status_code=500, detail="No se pudo procesar la licencia.") from None

    db.refresh(v)
    return _fill_user_data(WalkerVerificationOut.model_validate(v), current_user)

@router.post("/upload/vehicle", response_model=WalkerVerificationOut)
def upload_vehicle(
    vehicle_plate: str = Form(...),
    vehicle_brand: str = Form(...),
    vehicle_model: str = Form(...),
    vehicle_year: int = Form(...),
    vehicle_photo: UploadFile = File(...),
    vehicle_cedula: UploadFile = File(...),
    vehicle_insurance: UploadFile = File(None),
    current_user: User = Depends(require_role(UserRole.WALKER)),
    db: Session = Depends(get_db),
):
    v = _get_or_create_verification(db, current_user.id)
    if current_user.service_type == "transport" and vehicle_insurance is None:
        raise HTTPException(status_code=422, detail="El seguro del vehículo es obligatorio para Woofy Traslados.")
    uploaded_attempts = []
    commit_attempted = False
    try:
        v.vehicle_plate = vehicle_plate
        v.vehicle_brand = vehicle_brand
        v.vehicle_model = vehicle_model
        v.vehicle_year = vehicle_year
        v.vehicle_photo_url = upload_kyc_document(vehicle_photo.file.read(), current_user.id, "vehicle_photo", register_attempt=uploaded_attempts.append)
        v.vehicle_cedula_url = upload_kyc_document(vehicle_cedula.file.read(), current_user.id, "vehicle_cedula", register_attempt=uploaded_attempts.append)
        if vehicle_insurance:
            v.vehicle_insurance_url = upload_kyc_document(vehicle_insurance.file.read(), current_user.id, "vehicle_insurance", register_attempt=uploaded_attempts.append)

        v.vehicle_status = DocumentStatus.PENDING
        v.status = WalkerVerificationStatus.PENDING
        _suspend_provider_availability(db, current_user.id)
        v.vehicle_rejection_reason = None
        v.rejection_reason = None
        commit_attempted = True
        db.commit()
        notify_admin_review(db, "provider_vehicle")
    except Exception as e:
        db.rollback()
        for attempt_id in (uploaded_attempts if not commit_attempted else ()):
            try:
                cleaned = delete_kyc_attempt(attempt_id, current_user.id)
                if not cleaned:
                    print("ADVERTENCIA KYC: limpieza no confirmada")
            except Exception:
                print("ADVERTENCIA KYC: fallo de limpieza compensatoria")
        raise HTTPException(status_code=500, detail="No se pudo procesar la documentacion del vehiculo.") from None

    db.refresh(v)
    return _fill_user_data(WalkerVerificationOut.model_validate(v), current_user)

@router.get("/me", response_model=WalkerVerificationStatusOut)
def get_my_verification(
    current_user: User = Depends(require_role(UserRole.WALKER)),
    db: Session = Depends(get_db),
):
    from app.services.kyc_eligibility import (
        provider_identity_ready,
        is_provider_operationally_approved,
    )

    v = (
        db.query(WalkerVerification)
        .filter(WalkerVerification.user_id == current_user.id)
        .order_by(WalkerVerification.id.desc())
        .first()
    )

    identity_complete = provider_identity_ready(current_user)

    if not v:
        return WalkerVerificationStatusOut(
            has_verification=False,
            operationally_approved=False,
            identity_requirements_complete=identity_complete,
        )

    return WalkerVerificationStatusOut(
        has_verification=True,
        operationally_approved=is_provider_operationally_approved(
            current_user, v
        ),
        identity_requirements_complete=identity_complete,
        has_dni_front=bool(v.dni_front_url),
        has_dni_back=bool(v.dni_back_url),
        has_selfie=bool(v.selfie_url),
        has_license_front=bool(v.license_front_url),
        has_license_back=bool(v.license_back_url),
        has_vehicle_photo=bool(v.vehicle_photo_url),
        has_vehicle_cedula=bool(v.vehicle_cedula_url),
        has_vehicle_insurance=bool(v.vehicle_insurance_url),
        status=v.status.value,
        identity_status=v.identity_status.value,
        license_status=v.license_status.value,
        vehicle_status=v.vehicle_status.value,
        rejection_reason=v.rejection_reason,
    )

@router.get("/admin/pending", response_model=list[WalkerVerificationAdminOut])
def list_pending(
    status_filter: str | None = Query(default="pending"),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    query = db.query(WalkerVerification, User).join(User, WalkerVerification.user_id == User.id)
    allowed_statuses = {
        "pending": WalkerVerificationStatus.PENDING,
        "approved": WalkerVerificationStatus.APPROVED,
        "rejected": WalkerVerificationStatus.REJECTED,
    }
    if status_filter not in allowed_statuses:
        raise HTTPException(
            status_code=422,
            detail="Filtro de verificacion invalido",
        )
    query = query.filter(
        WalkerVerification.status == allowed_statuses[status_filter]
    )

    results = query.order_by(WalkerVerification.updated_at.desc()).all()
    return [WalkerVerificationAdminOut.model_validate({**_fill_user_data(WalkerVerificationOut.model_validate(v), u).model_dump(), "user_is_active": u.is_active, "user_service_type": u.service_type}) for v, u in results]

@router.post("/admin/{verification_id}/approve/{block}", response_model=WalkerVerificationOut)
def approve_block(
    verification_id: int,
    block: str,
    expected_updated_at: str = Header(..., alias="X-KYC-Reviewed-At"),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    v, target_user = _get_verification_for_decision(db, verification_id)
    if target_user is None or not target_user.is_active:
        raise HTTPException(
            status_code=409,
            detail="No se puede aprobar KYC de una cuenta inactiva o inexistente",
        )

    if target_user.service_type not in ("walk", "transport"):
        raise HTTPException(status_code=422, detail="Tipo de servicio KYC no permitido.")

    if v.status != WalkerVerificationStatus.PENDING:
        raise HTTPException(status_code=409, detail="La solicitud KYC no esta pendiente.")

    _assert_review_version(v, expected_updated_at)

    if block == "identity":
        if v.identity_status != DocumentStatus.PENDING:
            raise HTTPException(status_code=409, detail="La identidad no esta pendiente de revision.")
        if not all([v.dni_front_url, v.dni_back_url, v.selfie_url]):
            raise HTTPException(status_code=422, detail="No se puede aprobar la identidad sin DNI frente, DNI dorso y selfie.")
        v.identity_status = DocumentStatus.APPROVED
        v.identity_rejection_reason = None
    elif block == "license":
        if target_user.service_type != "transport":
            raise HTTPException(status_code=422, detail="La licencia no aplica a este servicio.")
        if v.license_status != DocumentStatus.PENDING:
            raise HTTPException(status_code=409, detail="La licencia no esta pendiente de revision.")
        required_license = [
            v.license_number,
            v.license_class,
            v.license_jurisdiction,
            v.license_expiration,
            v.license_front_url,
            v.license_back_url,
        ]
        if not all(
            value is not None
            and (not isinstance(value, str) or bool(value.strip()))
            for value in required_license
        ):
            raise HTTPException(
                status_code=422,
                detail="No se puede aprobar la licencia sin todos los datos y documentos.",
            )
        if v.license_expiration < date.today():
            raise HTTPException(
                status_code=422,
                detail="No se puede aprobar una licencia vencida.",
            )
        v.license_status = DocumentStatus.APPROVED
        v.license_rejection_reason = None
    elif block == "vehicle":
        if target_user.service_type != "transport":
            raise HTTPException(status_code=422, detail="El vehiculo no aplica a este servicio.")
        if v.vehicle_status != DocumentStatus.PENDING:
            raise HTTPException(status_code=409, detail="El vehiculo no esta pendiente de revision.")
        vehicle_user = db.get(User, v.user_id)
        if vehicle_user is None:
            raise HTTPException(status_code=404, detail="Usuario del prestador no encontrado.")

        required_vehicle = [
            v.vehicle_plate,
            v.vehicle_brand,
            v.vehicle_model,
            v.vehicle_year,
            v.vehicle_photo_url,
            v.vehicle_cedula_url,
        ]
        if not all(
            value is not None
            and (not isinstance(value, str) or bool(value.strip()))
            for value in required_vehicle
        ):
            raise HTTPException(
                status_code=422,
                detail="No se puede aprobar el vehículo sin todos los datos y documentos.",
            )
        if vehicle_user.service_type == "transport" and (
            not v.vehicle_insurance_url or not v.vehicle_insurance_url.strip()
        ):
            raise HTTPException(
                status_code=422,
                detail="No se puede aprobar el vehículo de Woofy Traslados sin seguro registrado.",
            )
        v.vehicle_status = DocumentStatus.APPROVED
        v.vehicle_rejection_reason = None
    else:
        raise HTTPException(status_code=400, detail="Bloque invalido")

    # Si todos los bloques aplicables estan aprobados, aprobamos el global
    target_user = db.get(User, v.user_id)
    is_approved = (v.identity_status == DocumentStatus.APPROVED)
    if target_user and target_user.service_type == "transport":
        is_approved = is_approved and (v.license_status == DocumentStatus.APPROVED) and (v.vehicle_status == DocumentStatus.APPROVED)

    notify_approval = is_approved and v.status != WalkerVerificationStatus.APPROVED
    if is_approved:
        v.status = WalkerVerificationStatus.APPROVED
        v.reviewed_at = datetime.now(timezone.utc)
    else:
        v.status = WalkerVerificationStatus.PENDING
        v.reviewed_at = None
    v.rejection_reason = None

    db.commit()
    db.refresh(v)

    if notify_approval and target_user:
        try:
            push.send_to_user(db=db, user_id=target_user.id, title="Cuenta Aprobada", body="Tu documentacion KYC fue aprobada. Revisa tu estado de habilitacion en la aplicacion.", data={"type": "kyc_approved"})
        except Exception:
            # La aprobacion confirmada no depende del servicio push.
            pass

    return _fill_user_data(WalkerVerificationOut.model_validate(v), db.get(User, v.user_id))

@router.post("/admin/{verification_id}/reject/{block}", response_model=WalkerVerificationOut)
def reject_block(
    verification_id: int,
    block: str,
    body: RejectRequest,
    expected_updated_at: str = Header(..., alias="X-KYC-Reviewed-At"),
    current_user: User = Depends(require_role(UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    v, target_user = _get_verification_for_decision(db, verification_id)
    if target_user is None or not target_user.is_active:
        raise HTTPException(status_code=409, detail="Cuenta inactiva o inexistente.")
    if target_user.service_type not in ("walk", "transport"):
        raise HTTPException(status_code=422, detail="Tipo de servicio KYC no permitido.")
    if v.status != WalkerVerificationStatus.PENDING:
        raise HTTPException(status_code=409, detail="La solicitud KYC no esta pendiente.")

    _assert_review_version(v, expected_updated_at)

    if block == "identity":
        if v.identity_status != DocumentStatus.PENDING:
            raise HTTPException(status_code=409, detail="Identidad no pendiente.")
        v.identity_status = DocumentStatus.REJECTED
        v.identity_rejection_reason = body.reason
    elif block == "license":
        if target_user.service_type != "transport":
            raise HTTPException(status_code=422, detail="Licencia no aplicable.")
        if v.license_status != DocumentStatus.PENDING:
            raise HTTPException(status_code=409, detail="Licencia no pendiente.")
        v.license_status = DocumentStatus.REJECTED
        v.license_rejection_reason = body.reason
    elif block == "vehicle":
        if target_user.service_type != "transport":
            raise HTTPException(status_code=422, detail="Vehiculo no aplicable.")
        if v.vehicle_status != DocumentStatus.PENDING:
            raise HTTPException(status_code=409, detail="Vehiculo no pendiente.")
        v.vehicle_status = DocumentStatus.REJECTED
        v.vehicle_rejection_reason = body.reason
    else:
        raise HTTPException(status_code=400, detail="Bloque invalido")

    v.status = WalkerVerificationStatus.REJECTED
    v.rejection_reason = body.reason
    _suspend_provider_availability(db, v.user_id)
    db.commit()
    db.refresh(v)

    if target_user:
        try:
            push.send_to_user(db=db, user_id=target_user.id, title="Documento Rechazado", body=f"Motivo: {body.reason}.", data={"type": "kyc_rejected"})
        except Exception:
            # El rechazo confirmado no depende del servicio push.
            pass

    return _fill_user_data(WalkerVerificationOut.model_validate(v), target_user)


@router.get(
    "/admin/{verification_id}/document/{document_type}/temporary-url"
)
async def get_admin_kyc_document_temporary_url(
    verification_id: int,
    document_type: str,
    current_user: User = Depends(require_role(UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    """Prepara una URL temporal para documentos KYC authenticated."""
    from time import time
    from fastapi.responses import JSONResponse
    from cloudinary.utils import private_download_url
    from app.core.config import settings
    from app.services.kyc_document_access import (
        KYCDocumentAccessError,
        select_authenticated_kyc_document,
    )

    if verification_id <= 0:
        raise HTTPException(status_code=404, detail="Documento no disponible")

    verification = db.get(WalkerVerification, verification_id)
    if verification is None:
        raise HTTPException(status_code=404, detail="Documento no disponible")

    try:
        public_id, file_format = select_authenticated_kyc_document(
            verification,
            document_type,
            settings.CLOUDINARY_CLOUD_NAME,
        )
    except KYCDocumentAccessError:
        raise HTTPException(status_code=404, detail="Documento no disponible")

    expires_in = 60
    expires_at = int(time()) + expires_in

    try:
        signed_url = private_download_url(
            public_id,
            file_format,
            type="authenticated",
            expires_at=expires_at,
        )
    except Exception:
        raise HTTPException(
            status_code=503,
            detail="No se pudo generar el acceso temporal",
        )

    if (
        not isinstance(signed_url, str)
        or not signed_url.startswith("https://")
    ):
        raise HTTPException(
            status_code=503,
            detail="No se pudo generar el acceso temporal",
        )

    return JSONResponse(
        content={
            "url": signed_url,
            "expires_in": expires_in,
        },
        headers={
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )
