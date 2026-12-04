"""Owner identity verification endpoints."""

from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_role
from app.models.user import User, UserRole
from app.services.owner_verification import (
    get_verification,
    status_payload,
    submit_identity,
)

router = APIRouter(
    prefix="/owner-verifications",
    tags=["owner-verifications"],
)


def private_response(data):
    return JSONResponse(
        content=data,
        headers={
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/me")
def get_my_verification(
    current_user: User = Depends(require_role(UserRole.OWNER)),
    db: Session = Depends(get_db),
):
    verification = get_verification(db, current_user.id)

    return private_response(
        status_payload(current_user, verification)
    )


@router.post("/upload/identity")
def upload_my_identity(
    dni_front: UploadFile = File(...),
    dni_back: UploadFile = File(...),
    selfie: UploadFile = File(...),
    current_user: User = Depends(require_role(UserRole.OWNER)),
    db: Session = Depends(get_db),
):
    from app.core.auth_rate_limit import reserve_owner_kyc_attempt

    reserve_owner_kyc_attempt(current_user.id)

    result = submit_identity(
        db,
        current_user,
        {
            "dni_front": dni_front,
            "dni_back": dni_back,
            "selfie": selfie,
        },
    )

    return private_response(result)


# Authenticated verification of an existing owner's email.
from app.core.auth_rate_limit import auth_rate_limit
from app.services import owner_email_verification as owner_email


@router.post(
    "/email-code",
    dependencies=[Depends(auth_rate_limit("registration_code"))],
)
def request_owner_email_code(
    current_user: User = Depends(require_role(UserRole.OWNER)),
    db: Session = Depends(get_db),
):
    try:
        return private_response(
            owner_email.request_code(db, current_user)
        )
    except Exception:
        db.rollback()
        raise


@router.post(
    "/email-confirm",
    dependencies=[Depends(auth_rate_limit("registration"))],
)
def confirm_owner_email_code(
    payload: dict,
    current_user: User = Depends(require_role(UserRole.OWNER)),
    db: Session = Depends(get_db),
):
    from fastapi import HTTPException

    if set(payload) != {"code"}:
        raise HTTPException(400, "Solicitud invalida.")

    try:
        return private_response(
            owner_email.confirm_code(
                db, current_user, payload["code"]
            )
        )
    except Exception:
        db.rollback()
        raise
