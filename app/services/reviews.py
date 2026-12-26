
from __future__ import annotations

from datetime import datetime, timezone
from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.booking import Booking
from app.models.user import User
from app.models.review import (
    Review,
    OwnerReview,
    provider_review_visible,
    owner_review_visible,
)
from app.models.transport_delivery_credential import TransportDeliveryCredential
from app.schemas.review import ReviewCreate
from app.services.peer_review_policy import (
    enum_value,
    participant_direction,
    deadline_for_receipt,
    can_submit,
)


def _booking(db, walk_id, lock=False):
    query = db.query(Booking).filter(Booking.id == walk_id)

    if lock:
        query = query.with_for_update().populate_existing()

    booking = query.one_or_none()

    if booking is None:
        raise HTTPException(404, "Servicio no encontrado")

    return booking


def _direction(booking, user):
    direction = participant_direction(
        user.role,
        user.id,
        booking.owner_id,
        booking.provider_id,
    )

    if direction is None:
        raise HTTPException(403, "No sos participante autorizado del servicio")

    return direction


def _deadline(db, booking, now):
    values = {
        "service_type": booking.service_type,
        "status": booking.status,
        "finished_at": booking.finished_at,
        "now": now,
        "walk_owner_received_at": booking.walk_owner_received_at,
    }

    if (
        enum_value(booking.service_type) == "TRANSPORT"
        and enum_value(booking.status) == "COMPLETED"
    ):
        credentials = (
            db.query(TransportDeliveryCredential)
            .filter(
                TransportDeliveryCredential.booking_id == booking.id,
                TransportDeliveryCredential.owner_received_at.isnot(None),
                TransportDeliveryCredential.invalidated_at.is_(None),
            )
            .limit(2)
            .all()
        )

        if len(credentials) != 1:
            return None

        credential = credentials[0]

        values.update(
            transport_owner_received_at=credential.owner_received_at,
            transport_used_at=credential.used_at,
            transport_invalidated_at=credential.invalidated_at,
        )

    return deadline_for_receipt(**values)


def _own_review(db, table, booking):
    return db.query(table).filter(
        table.walk_id == booking.id,
        table.owner_id == booking.owner_id,
        table.walker_id == booking.provider_id,
    ).one_or_none()


def _submit(db, walk_id, user, payload, required_direction):
    booking = _booking(db, walk_id, lock=True)
    direction = _direction(booking, user)

    if direction != required_direction:
        raise HTTPException(403, "Direccion de calificacion no autorizada")

    table = Review if direction == "OWNER_TO_PROVIDER" else OwnerReview

    if db.query(table).filter(table.walk_id == booking.id).first() is not None:
        raise HTTPException(409, "Ya calificaste este servicio")

    now = datetime.now(timezone.utc)
    deadline = _deadline(db, booking, now)

    if not can_submit(deadline, now):
        raise HTTPException(
            409,
            "El servicio no tiene recepcion habilitada o el plazo vencio",
        )

    if type(payload.rating) is not int or not 1 <= payload.rating <= 5:
        raise HTTPException(422, "La calificacion debe ser de 1 a 5")

    comment = payload.comment

    if comment is not None:
        if not isinstance(comment, str) or len(comment) > 500:
            raise HTTPException(422, "Comentario invalido")
        comment = comment.strip() or None

    review = table(
        walk_id=booking.id,
        owner_id=booking.owner_id,
        walker_id=booking.provider_id,
        rating=payload.rating,
        comment=comment,
        publish_after=deadline,
    )

    try:
        db.add(review)
        db.commit()
    except IntegrityError:
        db.rollback()

        if db.query(table).filter(table.walk_id == walk_id).first() is not None:
            raise HTTPException(409, "Ya calificaste este servicio") from None

        raise
    except Exception:
        db.rollback()
        raise

    db.refresh(review)
    return review


def create_review(db: Session, walk_id: int, owner: User, payload: ReviewCreate):
    return _submit(db, walk_id, owner, payload, "OWNER_TO_PROVIDER")


def create_owner_review(db: Session, walk_id: int, provider: User, payload: ReviewCreate):
    return _submit(db, walk_id, provider, payload, "PROVIDER_TO_OWNER")


def get_review_by_walk(db: Session, walk_id: int, user: User):
    booking = _booking(db, walk_id)

    query = db.query(Review).filter(
        Review.walk_id == booking.id,
        Review.owner_id == booking.owner_id,
        Review.walker_id == booking.provider_id,
    )

    if enum_value(user.role) == "admin":
        return query.one_or_none()

    direction = _direction(booking, user)

    if direction == "OWNER_TO_PROVIDER":
        return query.one_or_none()

    return query.filter(provider_review_visible()).one_or_none()


def list_walker_reviews(db: Session, walker_id: int, limit: int = 50):
    return (
        db.query(Review)
        .filter(
            Review.walker_id == walker_id,
            provider_review_visible(),
        )
        .order_by(Review.created_at.desc(), Review.id.desc())
        .limit(limit)
        .all()
    )


def get_peer_review_status(db: Session, walk_id: int, user: User):
    booking = _booking(db, walk_id)
    direction = _direction(booking, user)

    if direction == "OWNER_TO_PROVIDER":
        own_table = Review
        other_table = OwnerReview
        visible = owner_review_visible()
    else:
        own_table = OwnerReview
        other_table = Review
        visible = provider_review_visible()

    own = _own_review(db, own_table, booking)

    received = db.query(other_table).filter(
        other_table.walk_id == booking.id,
        other_table.owner_id == booking.owner_id,
        other_table.walker_id == booking.provider_id,
        visible,
    ).one_or_none()

    now = datetime.now(timezone.utc)
    deadline = _deadline(db, booking, now)
    allowed = own is None and can_submit(deadline, now)

    if own is not None:
        reason = "ALREADY_REVIEWED"
    elif allowed:
        reason = "AVAILABLE"
    elif deadline is not None:
        reason = "WINDOW_EXPIRED"
    else:
        reason = "NOT_ELIGIBLE"

    return {
        "my_review": own,
        "received_review": received,
        "can_review": allowed,
        "deadline": deadline,
        "reason": reason,
    }


def get_owner_reputation(db: Session, owner_id: int):
    average, count = db.query(
        func.avg(OwnerReview.rating),
        func.count(OwnerReview.id),
    ).filter(
        OwnerReview.owner_id == owner_id,
        owner_review_visible(),
    ).one()

    return {
        "rating_avg": round(float(average), 2) if average is not None else None,
        "rating_count": int(count),
    }


def get_owner_reputations(
    db: Session, owner_ids: set[int]
) -> dict[int, dict]:
    """Aggregate only published reviews for the supplied eligible owners."""
    if not owner_ids:
        return {}

    result = {
        owner_id: {"rating_avg": None, "rating_count": 0}
        for owner_id in owner_ids
    }

    rows = (
        db.query(
            OwnerReview.owner_id,
            func.avg(OwnerReview.rating),
            func.count(OwnerReview.id),
        )
        .filter(
            OwnerReview.owner_id.in_(owner_ids),
            owner_review_visible(),
        )
        .group_by(OwnerReview.owner_id)
        .all()
    )

    for owner_id, average, count in rows:
        result[owner_id] = {
            "rating_avg": round(float(average), 2),
            "rating_count": int(count),
        }

    return result
