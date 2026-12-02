from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import select, func

from app.models.user import User, UserRole
from app.models.pet import Pet
from app.models.pet_health_document import PetHealthDocument
from app.models.pet_health_grace import (
    PetHealthGraceHistory,
    PetHealthGraceException,
)


def lock_grace_owner(db, owner_id):
    result = db.execute(
        select(User.id)
        .where(
            User.id == owner_id,
            User.role == UserRole.OWNER,
            User.is_active.is_(True),
        )
        .with_for_update(of=User)
    ).scalar_one_or_none()

    if result is None:
        raise HTTPException(
            status_code=403,
            detail="Propietario no habilitado.",
        )


def remember_health_deletion(db, owner_id):
    # Caller holds the owner lock and the pet lock.
    if db.get(PetHealthGraceHistory, owner_id) is None:
        db.add(
            PetHealthGraceHistory(owner_id=owner_id)
        )


def register_restricted_pet(db, pet):
    # Caller holds the owner lock.
    history = db.get(
        PetHealthGraceHistory, pet.owner_id
    )

    if history is None:
        return

    now = db.execute(
        select(func.clock_timestamp())
    ).scalar_one()

    pet.health_documents_due_at = now

    db.flush()

    db.add(
        PetHealthGraceException(
            pet_id=pet.id,
            owner_id=pet.owner_id,
            restricted_at=now,
            original_due_at=now + timedelta(hours=240),
        )
    )


def grant_health_grace_exception(
    db, pet_id, admin, reason
):
    if (
        admin.role != UserRole.ADMIN
        or not admin.is_active
    ):
        raise HTTPException(
            status_code=403,
            detail="Solo administradores autorizados.",
        )

    if not isinstance(reason, str):
        raise HTTPException(
            status_code=422,
            detail="Justificacion obligatoria.",
        )

    reason = reason.strip()

    if not 10 <= len(reason) <= 500:
        raise HTTPException(
            status_code=422,
            detail="La justificacion debe tener entre 10 y 500 caracteres.",
        )

    pet = db.execute(
        select(Pet)
        .where(Pet.id == pet_id)
        .with_for_update(of=Pet)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()

    if pet is None:
        raise HTTPException(
            status_code=404,
            detail="Mascota no encontrada.",
        )

    event = db.get(
        PetHealthGraceException,
        pet.id,
        with_for_update=True,
        populate_existing=True,
    )

    if (
        event is None
        or event.owner_id != pet.owner_id
        or event.granted_at is not None
        or pet.health_documents_due_at != event.restricted_at
    ):
        raise HTTPException(
            status_code=409,
            detail="No existe una excepcion pendiente elegible.",
        )

    now = db.execute(
        select(func.clock_timestamp())
    ).scalar_one()

    if now >= event.original_due_at:
        raise HTTPException(
            status_code=409,
            detail="Vencio el plazo original. Presenta la libreta.",
        )

    has_documents = db.execute(
        select(PetHealthDocument.id)
        .where(PetHealthDocument.pet_id == pet.id)
        .limit(1)
    ).first()

    if has_documents is not None:
        raise HTTPException(
            status_code=409,
            detail="La mascota ya tiene documentacion presentada.",
        )

    pet.health_documents_due_at = event.original_due_at

    event.granted_at = now
    event.granted_by = admin.id
    event.reason = reason

    result = {
        "pet_id": pet.id,
        "due_at": event.original_due_at,
        "granted_at": now,
        "granted_by": admin.id,
    }

    db.commit()

    return result
