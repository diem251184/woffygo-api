"""Protected administrative owner verification endpoints."""

from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_role
from app.models.user import User, UserRole
from app.routers.owner_verifications import private_response
from app.services import owner_verification_admin as svc

router = APIRouter(
    prefix="/owner-verifications/admin",
    tags=["owner-verifications-admin"],
)


class ReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(strict=True, ge=1)
    approve: StrictBool
    note: str | None = Field(default=None, max_length=500)


@router.get("")
def list_items(
    state: Literal[
        "pending", "approved", "rejected", "missing"
    ] = "pending",
    offset: int = Query(0, ge=0),
    limit: int = Query(30, ge=1, le=100),
    admin: User = Depends(require_role(UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    return private_response(
        svc.list_verifications(
            db, admin, state, offset, limit
        )
    )


@router.get("/{verification_id}")
def get_detail(
    verification_id: int,
    admin: User = Depends(require_role(UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    return private_response(
        svc.detail(db, admin, verification_id)
    )


@router.get("/{verification_id}/documents/{document_type}")
def get_document(
    verification_id: int,
    document_type: str,
    version: int = Query(..., ge=1),
    admin: User = Depends(require_role(UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    return private_response(
        svc.document_access(
            db,
            admin,
            verification_id,
            document_type,
            version,
        )
    )


@router.post("/{verification_id}/decision")
def review(
    verification_id: int,
    payload: ReviewDecision,
    admin: User = Depends(require_role(UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    try:
        result = svc.decide(
            db,
            admin,
            verification_id,
            payload.version,
            payload.approve,
            payload.note,
        )

        response = private_response(result)
        db.commit()

        return response

    except Exception:
        db.rollback()
        raise


@router.get("/{verification_id}/history")
def get_history(
    verification_id: int,
    offset: int = Query(0, ge=0),
    limit: int = Query(30, ge=1, le=100),
    admin: User = Depends(require_role(UserRole.ADMIN)),
    db: Session = Depends(get_db),
):
    return private_response(
        svc.history(
            db, admin, verification_id, offset, limit
        )
    )
