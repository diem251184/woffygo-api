"""Mandatory private health documentation policy."""

from datetime import datetime, timezone
from math import ceil


def evaluate_health_documents(
    due_at: datetime,
    document_count: int,
    now: datetime,
) -> dict:
    if (
        not isinstance(due_at, datetime)
        or due_at.utcoffset() is None
        or not isinstance(now, datetime)
        or now.utcoffset() is None
        or type(document_count) is not int
        or document_count < 0
    ):
        raise ValueError("Invalid health documentation state")

    due_at = due_at.astimezone(timezone.utc)
    now = now.astimezone(timezone.utc)

    seconds = max(
        0,
        ceil((due_at - now).total_seconds()),
    )

    if document_count > 0:
        state = "PRESENTED"
    elif now >= due_at:
        state = "EXPIRED"
    else:
        state = "PENDING"

    return {
        "status": state,
        "due_at": due_at,
        "server_time": now,
        "remaining_seconds": seconds,
        "document_count": document_count,
    }


def health_documents_allow_service(
    due_at: datetime,
    document_count: int,
    now: datetime,
    scheduled_at: datetime | None = None,
) -> bool:
    state = evaluate_health_documents(
        due_at, document_count, now
    )

    if scheduled_at is not None:
        if (
            not isinstance(scheduled_at, datetime)
            or scheduled_at.utcoffset() is None
        ):
            raise ValueError("Invalid scheduled service time")

    if state["status"] == "PRESENTED":
        return True

    service_time = (
        now if scheduled_at is None
        else max(now, scheduled_at)
    )

    return (
        state["status"] == "PENDING"
        and service_time < due_at
    )


def lock_owned_pet(db, pet_id: int, owner_id: int):
    from fastapi import HTTPException
    from app.models.pet import Pet

    pet = (
        db.query(Pet)
        .filter(
            Pet.id == pet_id,
            Pet.owner_id == owner_id,
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )

    if pet is None:
        raise HTTPException(
            status_code=404,
            detail="Mascota no encontrada",
        )

    return pet


def ensure_pet_health_for_service(
    db,
    pet_ids,
    owner_id: int,
    scheduled_at: datetime | None = None,
):
    from fastapi import HTTPException
    from sqlalchemy import select, func
    from app.models.pet import Pet
    from app.models.pet_health_document import PetHealthDocument

    ids = list(pet_ids)

    if (
        not ids
        or any(type(i) is not int or i <= 0 for i in ids)
        or len(ids) != len(set(ids))
    ):
        raise HTTPException(
            status_code=409,
            detail="No se pudieron acreditar las mascotas del servicio.",
        )

    pets = db.execute(
        select(
            Pet.id,
            Pet.health_documents_due_at,
        )
        .where(
            Pet.id.in_(ids),
            Pet.owner_id == owner_id,
        )
        .order_by(Pet.id.asc())
        .with_for_update()
    ).all()

    if len(pets) != len(ids):
        raise HTTPException(
            status_code=409,
            detail="No se pudieron acreditar las mascotas del servicio.",
        )

    counts = dict(
        db.execute(
            select(
                PetHealthDocument.pet_id,
                func.count(PetHealthDocument.id),
            )
            .where(PetHealthDocument.pet_id.in_(ids))
            .group_by(PetHealthDocument.pet_id)
        ).all()
    )

    now = db.execute(
        select(func.clock_timestamp())
    ).scalar_one()

    for pet_id, due_at in pets:
        try:
            allowed = health_documents_allow_service(
                due_at,
                counts.get(pet_id, 0),
                now,
                scheduled_at,
            )
        except ValueError:
            raise HTTPException(
                status_code=503,
                detail="No se pudo acreditar el estado sanitario.",
            )

        if not allowed:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Libreta sanitaria obligatoria: regulariza la "
                    "documentacion de todas las mascotas seleccionadas "
                    "antes de contratar o iniciar este servicio."
                ),
            )


def ensure_booking_pet_health(
    db,
    booking,
    *,
    check_schedule: bool = True,
):
    from sqlalchemy import select
    from app.models.booking import BookingPet

    pet_ids = db.execute(
        select(BookingPet.pet_id)
        .where(BookingPet.booking_id == booking.id)
        .order_by(BookingPet.pet_id.asc())
    ).scalars().all()

    ensure_pet_health_for_service(
        db,
        pet_ids,
        booking.owner_id,
        booking.scheduled_pickup_at if check_schedule else None,
    )


def ensure_health_document_can_be_deleted(
    db,
    pet_id: int,
):
    from fastapi import HTTPException
    from sqlalchemy import select, func
    from app.models.booking import Booking, BookingPet, BookingStatus
    from app.models.pet_health_document import PetHealthDocument

    # Caller must already hold the pet row lock.
    count = db.execute(
        select(func.count(PetHealthDocument.id))
        .where(PetHealthDocument.pet_id == pet_id)
    ).scalar_one()

    if count <= 1:
        active = db.execute(
            select(Booking.id)
            .join(
                BookingPet,
                BookingPet.booking_id == Booking.id,
            )
            .where(
                BookingPet.pet_id == pet_id,
                Booking.status.in_([
                    BookingStatus.REQUESTED,
                    BookingStatus.ACCEPTED,
                    BookingStatus.IN_PROGRESS,
                ]),
            )
            .limit(1)
        ).first()

        if active is not None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "No podes eliminar el ultimo documento sanitario "
                    "mientras exista una reserva activa. Agrega primero "
                    "la documentacion nueva."
                ),
            )
