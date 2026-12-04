"""Administrative review of owner identity verification."""

from datetime import datetime, timezone
from time import time

from fastapi import HTTPException
from cloudinary.utils import private_download_url

from app.core.config import settings
from app.models.user import User, UserRole
from app.models.owner_verification import (
    OwnerVerification,
    OwnerVerificationHistory,
)
from app.services.owner_verification import (
    DOCUMENTS,
    lock_owner,
    get_verification,
    effective_status,
    status_payload,
    add_event,
)
from app.services.kyc_document_access import (
    KYCDocumentAccessError,
    select_authenticated_kyc_document,
)


def require_admin_actor(admin):
    if (
        admin is None
        or admin.role != UserRole.ADMIN
        or not admin.is_active
    ):
        raise HTTPException(403, "Acceso no autorizado.")


def get_target(db, admin, verification_id):
    require_admin_actor(admin)

    owner_id = (
        db.query(OwnerVerification.user_id)
        .filter(OwnerVerification.id == verification_id)
        .scalar()
    )

    if owner_id is None:
        raise HTTPException(404, "Verificacion no encontrada.")

    # Orden de bloqueo compartido con la presentacion:
    # usuario primero, expediente despues.
    owner = lock_owner(db, owner_id)

    verification = get_verification(
        db, owner.id, lock=True
    )

    if (
        verification is None
        or verification.id != verification_id
        or verification.user_id != owner.id
    ):
        raise HTTPException(409, "El expediente cambio.")

    return owner, verification


def assert_reviewable(owner, verification, version):
    if (
        type(version) is not int
        or version < 1
        or verification.version != version
    ):
        raise HTTPException(
            409,
            "La documentacion cambio. Actualiza el expediente.",
        )

    if (
        verification.status != "pending"
        or effective_status(owner, verification) != "pending"
    ):
        raise HTTPException(
            409,
            "El expediente no esta disponible para revision.",
        )


def summary(owner, verification):
    result = status_payload(owner, verification)

    result.update({
        "id": verification.id,
        "user_id": owner.id,
        "full_name": owner.full_name,
        "email": owner.email,
        "stored_status": verification.status,
        "submitted_at": verification.submitted_at.isoformat(),
        "reviewed_at": (
            verification.reviewed_at.isoformat()
            if verification.reviewed_at else None
        ),
    })

    return result


def list_verifications(db, admin, state, offset, limit):
    require_admin_actor(admin)

    rows = (
        db.query(OwnerVerification, User)
        .join(User, User.id == OwnerVerification.user_id)
        .filter(
            User.role == UserRole.OWNER,
            User.is_active.is_(True),
            OwnerVerification.status == state,
        )
        .order_by(
            OwnerVerification.submitted_at.desc(),
            OwnerVerification.id.desc(),
        )
        .offset(offset)
        .limit(limit + 1)
        .all()
    )

    return {
        "items": [
            summary(owner, verification)
            for verification, owner in rows[:limit]
        ],
        "has_more": len(rows) > limit,
    }


def detail(db, admin, verification_id):
    owner, verification = get_target(
        db, admin, verification_id
    )

    result = summary(owner, verification)

    result.update({
        "phone": owner.phone,
        "dni_number": owner.dni_number,
        "address": owner.address,
        "birth_date": (
            owner.birth_date.isoformat()
            if owner.birth_date else None
        ),
        "documents": {
            kind: bool(getattr(
                verification, kind + "_url"
            ))
            for kind in DOCUMENTS
        },
    })

    return result


def document_access(
    db, admin, verification_id, document_type, version
):
    require_admin_actor(admin)

    if document_type not in DOCUMENTS:
        raise HTTPException(404, "Documento no disponible.")

    owner, verification = get_target(
        db, admin, verification_id
    )

    assert_reviewable(owner, verification, version)

    try:
        public_id, file_format = (
            select_authenticated_kyc_document(
                verification,
                document_type,
                settings.CLOUDINARY_CLOUD_NAME,
            )
        )

    except (KYCDocumentAccessError, ValueError):
        raise HTTPException(
            404, "Documento no disponible."
        ) from None

    try:
        url = private_download_url(
            public_id,
            file_format,
            type="authenticated",
            expires_at=int(time()) + 60,
        )

    except Exception:
        raise HTTPException(
            503, "Acceso temporal no disponible."
        ) from None

    if (
        not isinstance(url, str)
        or not url.startswith("https://")
    ):
        raise HTTPException(
            503, "Acceso temporal no disponible."
        )

    return {"url": url, "expires_in": 60}


def decide(
    db, admin, verification_id, version, approve, note=None
):
    require_admin_actor(admin)

    if type(approve) is not bool:
        raise HTTPException(422, "Decision invalida.")

    if note is not None and not isinstance(note, str):
        raise HTTPException(422, "Observacion invalida.")

    reason = (note or "").strip()

    if len(reason) > 500:
        raise HTTPException(422, "Observacion demasiado extensa.")

    if not approve and not reason:
        raise HTTPException(
            422, "El motivo de rechazo es obligatorio."
        )

    owner, verification = get_target(
        db, admin, verification_id
    )

    assert_reviewable(owner, verification, version)

    # Una aprobacion exige las tres referencias privadas validas.
    if approve:
        try:
            for kind in DOCUMENTS:
                select_authenticated_kyc_document(
                    verification,
                    kind,
                    settings.CLOUDINARY_CLOUD_NAME,
                )

        except (KYCDocumentAccessError, ValueError):
            raise HTTPException(
                409, "Documentacion no valida para aprobar."
            ) from None

    now = datetime.now(timezone.utc)

    verification.status = (
        "approved" if approve else "rejected"
    )

    verification.rejection_reason = (
        None if approve else reason
    )

    verification.reviewed_by_admin_id = admin.id
    verification.reviewed_at = now
    verification.updated_at = now

    add_event(
        db,
        verification,
        verification.status,
        admin.id,
        reason or None,
    )

    db.flush()

    return summary(owner, verification)


def history(
    db, admin, verification_id, offset, limit
):
    _, verification = get_target(
        db, admin, verification_id
    )

    rows = (
        db.query(OwnerVerificationHistory)
        .filter(
            OwnerVerificationHistory.verification_id
            == verification.id
        )
        .order_by(
            OwnerVerificationHistory.created_at.desc(),
            OwnerVerificationHistory.id.desc(),
        )
        .offset(offset)
        .limit(limit + 1)
        .all()
    )

    return {
        "items": [
            {
                "version": item.version,
                "action": item.action,
                "actor_user_id": item.actor_user_id,
                "note": item.note,
                "created_at": item.created_at.isoformat(),
            }
            for item in rows[:limit]
        ],
        "has_more": len(rows) > limit,
    }
