"""Private owner identity verification."""

from app.services.push import notify_admin_review
import hashlib
import hmac
import json
import logging
import warnings

from datetime import datetime, timedelta, timezone
from io import BytesIO
from PIL import Image, ImageOps
from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.user import User, UserRole
from app.models.owner_verification import (
    OwnerVerification,
    OwnerVerificationHistory,
)
from app.services.cloudinary_service import (
    upload_kyc_document,
    delete_kyc_attempt,
)
from app.services.kyc_document_access import (
    select_authenticated_kyc_document,
)

logger = logging.getLogger(__name__)

DOCUMENTS = ("dni_front", "dni_back", "selfie")
MAX_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 20_000_000
MAX_DAILY_SUBMISSIONS = 5
MIN_INTERVAL_SECONDS = 60

IDENTITY_FIELDS = (
    "full_name",
    "email",
    "phone",
    "dni_number",
    "address",
    "birth_date",
)


def lock_owner(db: Session, user_id: int) -> User:
    user = (
        db.query(User)
        .filter(User.id == user_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )

    if (
        user is None
        or user.role != UserRole.OWNER
        or not user.is_active
    ):
        raise HTTPException(403, "Propietario no habilitado.")

    return user


def missing_requirements(user):
    from app.services.kyc_eligibility import missing_identity_fields

    return missing_identity_fields(user)


from app.core.residential_address import ADDRESS_FIELDS


def identity_fingerprint(user):
    values = {}

    for field in IDENTITY_FIELDS:
        value = getattr(user, field)

        if field == "birth_date" and value is not None:
            value = value.isoformat()

        values[field] = value

    structured_address = {
        name: getattr(user, name, None)
        for name in sorted(ADDRESS_FIELDS)
    }

    if any(value is not None for value in structured_address.values()):
        values["structured_address"] = structured_address

    secret = settings.SECRET_KEY

    if hasattr(secret, "get_secret_value"):
        secret = secret.get_secret_value()

    if not isinstance(secret, str) or not secret:
        raise HTTPException(
            503, "Verificacion temporalmente no disponible."
        )

    payload = json.dumps(
        {"user_id": user.id, "identity": values},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    return hmac.new(
        secret.encode("utf-8"),
        b"woffygo-owner-identity-v1\x00" + payload,
        hashlib.sha256,
    ).hexdigest()


def get_verification(db, user_id, *, lock=False):
    query = (
        db.query(OwnerVerification)
        .filter(OwnerVerification.user_id == user_id)
    )

    if lock:
        query = query.with_for_update().populate_existing()

    return query.one_or_none()


def effective_status(user, verification):
    if (
        user.role != UserRole.OWNER
        or not user.is_active
        or missing_requirements(user)
        or user.profile_review_status != "clear"
        or verification is None
    ):
        return "missing"

    if verification.user_id != user.id:
        return "missing"

    if not hmac.compare_digest(
        verification.identity_fingerprint,
        identity_fingerprint(user),
    ):
        return "missing"

    return verification.status


def status_payload(user, verification):
    status = effective_status(user, verification)

    return {
        "status": status,
        "has_verification": verification is not None,
        "email_verified": user.email_verified_at is not None,
        "missing_requirements": missing_requirements(user),
        "profile_review_status": user.profile_review_status,
        "version": (
            verification.version
            if verification is not None else None
        ),
        "rejection_reason": (
            verification.rejection_reason
            if status == "rejected" else None
        ),
    }


def sanitize_image(upload):
    raw = upload.file.read(MAX_BYTES + 1)

    if not raw or len(raw) > MAX_BYTES:
        raise HTTPException(
            422, "Cada documento debe ocupar hasta 10 MB."
        )

    try:
        with warnings.catch_warnings():
            warnings.simplefilter(
                "error", Image.DecompressionBombWarning
            )

            with Image.open(BytesIO(raw)) as image:
                if image.format not in ("JPEG", "PNG", "WEBP"):
                    raise ValueError("Formato no admitido")

                if image.width * image.height > MAX_PIXELS:
                    raise ValueError("Imagen demasiado grande")

                if getattr(image, "n_frames", 1) != 1:
                    raise ValueError("Imagen animada")

                image.verify()

            with Image.open(BytesIO(raw)) as image:
                image.load()

                oriented = ImageOps.exif_transpose(image)
                rgb = oriented.convert("RGB")

                # Nueva imagen sin EXIF, GPS ni metadatos originales.
                clean = Image.new("RGB", rgb.size)
                clean.paste(rgb)

                output = BytesIO()

                clean.save(
                    output,
                    format="JPEG",
                    quality=95,
                    subsampling=0,
                )

                data = output.getvalue()

        if not data or len(data) > MAX_BYTES:
            raise ValueError("Resultado demasiado grande")

        return data

    except Exception:
        raise HTTPException(
            422,
            "Imagen invalida. Utiliza JPG, PNG o WEBP.",
        ) from None


def add_event(db, verification, action, actor_id, note=None):
    db.add(OwnerVerificationHistory(
        verification_id=verification.id,
        version=verification.version,
        action=action,
        actor_user_id=actor_id,
        note=note,
    ))


def submit_identity(db, current_user, uploads):
    attempts = []
    commit_attempted = False

    user_id = current_user.id
    session_version = current_user.auth_session_version

    try:
        user = lock_owner(db, user_id)

        if user.auth_session_version != session_version:
            raise HTTPException(401, "Sesion no vigente.")

        if missing_requirements(user):
            raise HTTPException(
                409, "Completa primero los datos de identidad."
            )

        if user.profile_review_status != "clear":
            raise HTTPException(
                409, "Tu perfil requiere revision administrativa."
            )

        verification = get_verification(
            db, user.id, lock=True
        )

        now = datetime.now(timezone.utc)

        fingerprint = identity_fingerprint(user)

        if verification is not None:
            if (
                verification.status == "pending"
                and hmac.compare_digest(
                    verification.identity_fingerprint,
                    fingerprint,
                )
            ):
                raise HTTPException(
                    409, "Ya existe una verificacion en revision."
                )

            if verification.submitted_at > (
                now - timedelta(seconds=MIN_INTERVAL_SECONDS)
            ):
                raise HTTPException(
                    429, "Espera antes de volver a enviar documentos."
                )

            recent = (
                db.query(func.count(OwnerVerificationHistory.id))
                .filter(
                    OwnerVerificationHistory.verification_id
                    == verification.id,
                    OwnerVerificationHistory.action == "submitted",
                    OwnerVerificationHistory.created_at
                    > now - timedelta(hours=24),
                )
                .scalar()
            )

            if recent >= MAX_DAILY_SUBMISSIONS:
                raise HTTPException(
                    429, "Limite diario de presentaciones alcanzado."
                )

        if set(uploads) != set(DOCUMENTS):
            raise HTTPException(422, "Documentacion incompleta.")

        # Validar todo antes del primer envio a Cloudinary.
        documents = {
            kind: sanitize_image(uploads[kind])
            for kind in DOCUMENTS
        }

        references = {}

        for kind in DOCUMENTS:
            reference = upload_kyc_document(
                documents[kind],
                user.id,
                kind,
                register_attempt=attempts.append,
            )

            # Aceptar solamente el documento privado generado
            # por esta misma operacion.
            from types import SimpleNamespace

            probe = SimpleNamespace(
                user_id=user.id,
                **{kind + "_url": reference},
            )

            public_id, _ = select_authenticated_kyc_document(
                probe,
                kind,
                settings.CLOUDINARY_CLOUD_NAME,
            )

            if not attempts or public_id != attempts[-1]:
                raise RuntimeError(
                    "Referencia documental no coincidente"
                )

            references[kind + "_url"] = reference

        if verification is None:
            verification = OwnerVerification(
                user_id=user.id,
                version=1,
                identity_fingerprint=fingerprint,
                status="pending",
                **references,
            )

            db.add(verification)

        else:
            if verification.status in ("approved", "pending"):
                add_event(
                    db,
                    verification,
                    "invalidated",
                    user.id,
                    "Nueva presentacion de identidad.",
                )

                db.flush()

            verification.version += 1
            verification.identity_fingerprint = fingerprint

            for field, value in references.items():
                setattr(verification, field, value)

        verification.status = "pending"
        verification.rejection_reason = None
        verification.reviewed_by_admin_id = None
        verification.reviewed_at = None
        verification.submitted_at = now
        verification.updated_at = now

        db.flush()

        add_event(
            db, verification, "submitted", user.id
        )

        db.flush()

        result = status_payload(user, verification)

        commit_attempted = True
        db.commit()
        notify_admin_review(db, "owner_identity")

        return result

    except Exception as exc:
        db.rollback()

        # Si el commit pudo haber ocurrido, no eliminar
        # documentos posiblemente referenciados en la BD.
        if not commit_attempted:
            for public_id in attempts:
                try:
                    if not delete_kyc_attempt(public_id, user_id):
                        logger.warning(
                            "Owner KYC cleanup not confirmed"
                        )
                except Exception:
                    logger.warning(
                        "Owner KYC cleanup failed"
                    )

        if isinstance(exc, HTTPException):
            raise

        logger.warning("Owner KYC submission failed")

        raise HTTPException(
            503, "No se pudo procesar la documentacion."
        ) from None


def ensure_owner_can_contract(db, current_user):
    """Require current, approved identity under transaction locks."""

    if current_user.role != UserRole.OWNER:
        raise HTTPException(403, "Operacion exclusiva del propietario.")

    user_id = current_user.id
    session_version = current_user.auth_session_version

    owner = lock_owner(db, user_id)

    if owner.auth_session_version != session_version:
        raise HTTPException(401, "Sesion no vigente.")

    verification = get_verification(db, owner.id, lock=True)

    if effective_status(owner, verification) != "approved":
        raise HTTPException(
            403,
            "Completa y verifica tu identidad antes de contratar o pagar.",
        )

    return owner
