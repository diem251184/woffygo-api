from decimal import Decimal
from datetime import datetime, timezone
import math
from pydantic import BaseModel, Field
import json
from fastapi import APIRouter, Depends, HTTPException, Query, status
from geoalchemy2.elements import WKTElement
from geoalchemy2.functions import ST_X, ST_Y
from sqlalchemy import func, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.deps import get_current_user, require_role
from app.models.booking import Booking, BookingPet, BookingStatus, ServiceType
from app.models.user import User, UserRole
from app.models.walk_location import WalkLocation
from app.models.walker_profile import WalkerProfile
from app.models.walker_verification import WalkerVerification, WalkerVerificationStatus
from app.services.kyc_eligibility import is_kyc_operationally_approved
from app.schemas.booking import (
    BookingCreate,
    BookingLocationCreate,
    BookingLocationDetail,
    BookingQuoteRequest,
    BookingQuoteResponse,
    BookingResponse,
    BookingStatusUpdateRequest,
)
from app.services.bookings import (
    WALK_MAX_RADIUS_KM,
    accept_booking,
    calculate_quote,
    cancel_booking,
    create_booking,
    finish_booking,
    get_booking_or_404,
    start_booking,
)
from app.services.routing import (
    get_driving_distance_km,
    get_driving_route_details,
)

from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.responses import JSONResponse


class DeliveryProtectedRoute(APIRoute):
    def get_route_handler(self):
        original_handler = super().get_route_handler()

        sensitive_route = (
            self.path.endswith("/{booking_id}/status")
            or self.path.endswith("/{booking_id}/delivery-pin")
            or self.path.endswith("/{booking_id}/delivery-pin/renew")
            or self.path.endswith("/{booking_id}/delivery-receipt")
        )

        async def protected_handler(request):
            try:
                return await original_handler(request)

            except RequestValidationError as exc:
                if not sensitive_route:
                    raise

                # Never return raw input, request body,
                # exception context or user-controlled keys.

                return JSONResponse(
                    status_code=422,
                    content={
                        "detail": (
                            "Datos de reserva o entrega "
                            "no validos"
                        )
                    },
                    headers={
                        "Cache-Control": "no-store, private",
                    },
                )

        return protected_handler


router = APIRouter(prefix="/bookings", tags=["bookings"], route_class=DeliveryProtectedRoute)


def _attach_extra_fields(db: Session, booking: Booking) -> None:
    sql = text(
        "SELECT ST_Y(CAST(pickup_location AS geometry)) AS lat, "
        "ST_X(CAST(pickup_location AS geometry)) AS lon "
        "FROM bookings WHERE id = :id"
    )
    row = db.execute(sql, {"id": booking.id}).first()
    if row is not None:
        booking._pickup_latitude = float(row.lat) if row.lat is not None else None
        booking._pickup_longitude = float(row.lon) if row.lon is not None else None


@router.get("/walk-early-reviews/resolved")
def list_resolved_walk_early_reviews(
    limit: int = 30,
    after_id: int = 0,
    current_user: User = Depends(
        require_role(UserRole.ADMIN)
    ),
    db: Session = Depends(get_db),
):
    from fastapi.responses import JSONResponse

    if current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=403,
            detail="Acceso administrativo requerido",
        )

    if (
        limit < 1
        or limit > 50
        or after_id < 0
        or after_id > 2147483647
    ):
        raise HTTPException(
            status_code=422,
            detail="Parametros de paginacion invalidos",
        )

    # This queue is independent of payment disputes.
    # No payment transition or administrative resolution
    # is performed by this endpoint.

    bookings = (
        db.query(Booking)
        .filter(
            Booking.service_type == ServiceType.WALK,
            Booking.status == BookingStatus.COMPLETED,
            Booking.walk_early_finish_reason.isnot(None),
            Booking.walk_early_review_resolved_at.isnot(None),
            Booking.id > after_id,
        )
        .order_by(Booking.id.asc())
        .limit(limit + 1)
        .all()
    )

    has_more = len(bookings) > limit
    selected = bookings[:limit]

    items = [
        {
            "booking_id": booking.id,
            "resolution": booking.walk_early_review_resolution,
            "resolved_by_id": booking.walk_early_review_resolved_by_id,
            "resolved_at": (
                booking.walk_early_review_resolved_at.astimezone(timezone.utc).isoformat()
                if booking.walk_early_review_resolved_at is not None
                else None
            ),
            "owner_id": booking.owner_id,
            "provider_id": booking.provider_id,
            "duration_minutes": booking.duration_minutes,
            "finished_at": (
                booking.finished_at.astimezone(timezone.utc).isoformat()
                if booking.finished_at is not None
                else None
            ),
            "reason": booking.walk_early_finish_reason,
            "receipt_confirmed": (
                booking.walk_owner_received_at is not None
            ),
        }
        for booking in selected
    ]

    return JSONResponse(
        content={
            "items": items,
            "has_more": has_more,
            "next_after_id": (
                selected[-1].id
                if has_more and selected
                else None
            ),
        },
        headers={"Cache-Control": "no-store, private"},
    )


@router.get("/walk-early-reviews/pending")
def list_pending_walk_early_reviews(
    limit: int = 30,
    after_id: int = 0,
    current_user: User = Depends(
        require_role(UserRole.ADMIN)
    ),
    db: Session = Depends(get_db),
):
    from fastapi.responses import JSONResponse

    if current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=403,
            detail="Acceso administrativo requerido",
        )

    if (
        limit < 1
        or limit > 50
        or after_id < 0
        or after_id > 2147483647
    ):
        raise HTTPException(
            status_code=422,
            detail="Parametros de paginacion invalidos",
        )

    # This queue is independent of payment disputes.
    # No payment transition or administrative resolution
    # is performed by this endpoint.

    bookings = (
        db.query(Booking)
        .filter(
            Booking.service_type == ServiceType.WALK,
            Booking.status == BookingStatus.COMPLETED,
            Booking.walk_early_finish_reason.isnot(None),
            (
                Booking.walk_early_review_resolved_at.is_(None)
                | (
                    Booking.walk_early_review_resolution
                    == "RELEASE_DENIED"
                )
            ),
            Booking.id > after_id,
        )
        .order_by(Booking.id.asc())
        .limit(limit + 1)
        .all()
    )

    has_more = len(bookings) > limit
    selected = bookings[:limit]

    items = [
        {
            "booking_id": booking.id,
            "resolution": booking.walk_early_review_resolution,
            "resolved_by_id": booking.walk_early_review_resolved_by_id,
            "resolved_at": (
                booking.walk_early_review_resolved_at.astimezone(timezone.utc).isoformat()
                if booking.walk_early_review_resolved_at is not None
                else None
            ),
            "owner_id": booking.owner_id,
            "provider_id": booking.provider_id,
            "duration_minutes": booking.duration_minutes,
            "finished_at": (
                booking.finished_at.astimezone(timezone.utc).isoformat()
                if booking.finished_at is not None
                else None
            ),
            "reason": booking.walk_early_finish_reason,
            "receipt_confirmed": (
                booking.walk_owner_received_at is not None
            ),
        }
        for booking in selected
    ]

    return JSONResponse(
        content={
            "items": items,
            "has_more": has_more,
            "next_after_id": (
                selected[-1].id
                if has_more and selected
                else None
            ),
        },
        headers={"Cache-Control": "no-store, private"},
    )


@router.get("/unread-message-ids", response_model=dict[str, list[int]])
def list_unread_message_ids(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, list[int]]:
    """Identificadores pendientes del participante autenticado."""
    from sqlalchemy import or_
    from app.models.message import Message

    if current_user.role not in (
        UserRole.OWNER,
        UserRole.WALKER,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acceso no autorizado.",
        )

    rows = (
        db.query(
            Message.walk_id,
            Message.id,
        )
        .join(
            Booking,
            Booking.id == Message.walk_id,
        )
        .filter(
            or_(
                Booking.owner_id == current_user.id,
                Booking.provider_id == current_user.id,
            ),
            Message.sender_id != current_user.id,
            Message.read_at.is_(None),
        )
        .order_by(Message.walk_id, Message.id)
        .all()
    )

    result: dict[str, list[int]] = {}

    for booking_id, message_id in rows:
        result.setdefault(str(booking_id), []).append(
            int(message_id)
        )

    return result


@router.get("/unread-counts", response_model=dict[str, int])
def list_unread_counts(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, int]:
    from sqlalchemy import func, or_
    from app.models.message import Message

    if current_user.role not in (
        UserRole.OWNER,
        UserRole.WALKER,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acceso no autorizado.",
        )

    rows = (
        db.query(
            Message.walk_id,
            func.count(Message.id),
        )
        .join(
            Booking,
            Booking.id == Message.walk_id,
        )
        .filter(
            or_(
                Booking.owner_id == current_user.id,
                Booking.provider_id == current_user.id,
            ),
            Message.sender_id != current_user.id,
            Message.read_at.is_(None),
        )
        .group_by(Message.walk_id)
        .all()
    )

    return {
        str(booking_id): int(unread_count)
        for booking_id, unread_count in rows
    }


@router.post("", response_model=BookingResponse, status_code=status.HTTP_201_CREATED)
def create(
    payload: BookingCreate,
    current_user: User = Depends(require_role(UserRole.OWNER)),
    db: Session = Depends(get_db),
):
    booking = create_booking(db, current_user, payload)
    _attach_extra_fields(db, booking)
    return booking


@router.post("/quote", response_model=BookingQuoteResponse)
def quote(
    payload: BookingQuoteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):

    if current_user.role not in (UserRole.OWNER, UserRole.ADMIN):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo propietarios y administradores pueden cotizar servicios",
        )

    distance_km: Decimal | None = None
    if payload.service_type == ServiceType.TRANSPORT:
        if (
            payload.origin_latitude is None
            or payload.origin_longitude is None
            or payload.destination_latitude is None
            or payload.destination_longitude is None
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Para cotizar Woofy Traslados debes enviar coordenadas de origen y destino",
            )
        distance_km = get_driving_distance_km(
            payload.origin_latitude,
            payload.origin_longitude,
            payload.destination_latitude,
            payload.destination_longitude,
        )

    price, fee, earnings = calculate_quote(
        payload.service_type,
        payload.duration_minutes,
        payload.num_pets,
        distance_km,
    )

    return BookingQuoteResponse(
        price_total=price,
        platform_fee=fee,
        provider_earnings=earnings,
        currency="ARS",
        distance_km=distance_km,
    )


@router.get("", response_model=list[BookingResponse])
def list_mine(
    status_filter: BookingStatus | None = Query(default=None, alias="status"),
    service_type: ServiceType | None = Query(default=None, alias="type"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = (
        db.query(Booking)
        .options(joinedload(Booking.booking_pets).joinedload(BookingPet.pet))
    )

    if current_user.role == UserRole.OWNER:
        query = query.filter(Booking.owner_id == current_user.id)
    elif current_user.role == UserRole.WALKER:
        query = query.filter(Booking.provider_id == current_user.id)

    if status_filter:
        query = query.filter(Booking.status == status_filter)
    if service_type:
        query = query.filter(Booking.service_type == service_type)

    bookings = query.order_by(Booking.created_at.desc()).all()
    for b in bookings:
        _attach_extra_fields(db, b)

    if current_user.role == UserRole.WALKER:
        from fastapi.responses import JSONResponse

        safe_bookings = [
            BookingResponse.model_validate(b).model_dump(
                mode="json",
                exclude={"platform_fee", "price_total"},
            )
            for b in bookings
        ]
        return JSONResponse(content=safe_bookings)

    if current_user.role == UserRole.OWNER:
        return [
            BookingResponse.model_validate(b).model_copy(
                update={
                    "provider_name": b.provider.full_name if b.provider else None
                }
            )
            for b in bookings
        ]

    return bookings


def _eligible_available_bookings(
    service_type: ServiceType,
    current_user: User,
    db: Session,
    booking_id: int | None = None,
) -> list[Booking]:
    from app.services.profile_service_access import ensure_profile_services_enabled
    from app.services.bookings import is_booking_pet_snapshot_compatible
    ensure_profile_services_enabled(current_user)
    expected_type = (
        ServiceType.WALK if current_user.service_type == "walk"
        else ServiceType.TRANSPORT if current_user.service_type == "transport"
        else None
    )
    if expected_type is None or service_type != expected_type:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tenes acceso a solicitudes de este tipo de servicio.",
        )

    # Verificación de seguridad: solo paseadores online y con KYC aprobado pueden ver servicios disponibles
    profile = db.query(WalkerProfile).filter(WalkerProfile.user_id == current_user.id).first()
    if profile is None or not profile.is_online:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Debes tener tu perfil activo y estar online para ver servicios disponibles",
        )

    verification = (
        db.query(WalkerVerification)
        .filter(WalkerVerification.user_id == current_user.id)
        .order_by(WalkerVerification.id.desc())
        .first()
    )
    from app.services.kyc_eligibility import is_provider_operationally_approved

    if not is_provider_operationally_approved(current_user, verification):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tu cuenta debe estar verificada para ver solicitudes disponibles",
        )

    # No mostrar nuevas solicitudes mientras el prestador
    # mantiene un servicio aceptado o en curso.
    # Preserve the original single-service policy for walks.
    if service_type != ServiceType.TRANSPORT:

        occupied = (
            db.query(Booking.id)
            .filter(
                Booking.provider_id == current_user.id,
                Booking.status.in_(
                    (BookingStatus.ACCEPTED, BookingStatus.IN_PROGRESS)
                ),
            )
            .first()
            is not None
        )

        if occupied:
            return []

    bookings = (
        db.query(Booking)
        .options(joinedload(Booking.booking_pets).joinedload(BookingPet.pet))
        .filter(Booking.status == BookingStatus.REQUESTED)
        .filter(Booking.provider_id.is_(None))
        .filter(Booking.service_type == service_type)
        .filter(
            Booking.id == booking_id
            if booking_id is not None
            else True
        )
        .filter(
            text(
                """
                (
                    :coverage_transport = true
                    OR EXISTS (
                        SELECT 1
                        FROM walker_profiles wp
                        WHERE wp.user_id = :coverage_provider_id
                          AND wp.current_location IS NOT NULL
                          AND wp.search_radius_km > 0
                          AND ST_DWithin(
                              wp.current_location,
                              bookings.pickup_location,
                              LEAST(wp.search_radius_km, :coverage_max_radius_km) * 1000
                          )
                    )
                )
                """
            )
        )
        .params(
            coverage_transport=(service_type == ServiceType.TRANSPORT),
            coverage_provider_id=current_user.id,
            coverage_max_radius_km=WALK_MAX_RADIUS_KM,
        )
        .order_by(Booking.created_at.asc())
        .all()
    )
    compatible_bookings = []
    for booking in bookings:
        if not booking.booking_pets:
            continue
        compatible = True
        for association in booking.booking_pets:
            pet = association.pet
            if pet is None or pet.species not in ("dog", "cat"):
                compatible = False
                break
            if service_type == ServiceType.WALK and pet.species != "dog":
                compatible = False
                break
            if pet.has_special_needs and not profile.accepts_special_needs:
                compatible = False
                break
            if pet.species == "cat" and (pet.is_ppp is True or not profile.accepts_cats):
                compatible = False
                break
            if pet.species == "dog" and (
                pet.is_ppp is None or (pet.is_ppp is True and not profile.accepts_ppp)
            ):
                compatible = False
                break
        if compatible:
            compatible = all(
                is_booking_pet_snapshot_compatible(
                    association, profile, booking.service_type
                )
                for association in booking.booking_pets
            )
        if compatible:
            compatible_bookings.append(booking)
    bookings = compatible_bookings

    if service_type == ServiceType.TRANSPORT:

        from app.services.bookings import (
            transport_schedule_conflict,
        )

        from app.services.transport_schedule import (
            ScheduleConflict,
        )

        bookings = [
            booking
            for booking in bookings
            if transport_schedule_conflict(
                db,
                current_user.id,
                booking,
                verify_road_transfer=False,
            ) == ScheduleConflict.NONE
        ]

    return bookings


class RadarBookingResponse(BookingResponse):
    owner_rating_avg: float | None
    owner_rating_count: int


@router.get("/available", response_model=list[RadarBookingResponse], response_model_exclude={"__all__": {"platform_fee", "price_total"}})
def list_available(
    service_type: ServiceType = Query(default=ServiceType.WALK),
    current_user: User = Depends(require_role(UserRole.WALKER)),
    db: Session = Depends(get_db),
):
    bookings = _eligible_available_bookings(
        service_type, current_user, db
    )

    from app.services.reviews import get_owner_reputations
    reputations = get_owner_reputations(
        db, {booking.owner_id for booking in bookings}
    )

    from app.services.bookings import get_platform_fee_rate
    from decimal import Decimal
    fee_rate = get_platform_fee_rate()
    for b in bookings:
        _attach_extra_fields(db, b)
        b.owner_rating_avg = reputations[b.owner_id]["rating_avg"]
        b.owner_rating_count = reputations[b.owner_id]["rating_count"]
        # Calcular ganancia estimada para mostrar en el radar antes de aceptar
        fee = (b.price_total * fee_rate).quantize(Decimal("0.01"))
        b.provider_earnings = b.price_total - fee
    return bookings




class TransportEtaRequest(BaseModel):
    latitude: float = Field(
        ..., ge=-90, le=90, allow_inf_nan=False
    )
    longitude: float = Field(
        ..., ge=-180, le=180, allow_inf_nan=False
    )


class TransportVoiceInstruction(BaseModel):
    announcement: str
    distance_along_geometry_m: float = Field(
        ge=0, allow_inf_nan=False
    )


class TransportManeuver(BaseModel):
    instruction: str
    type: str
    modifier: str | None = None
    street_name: str | None = None
    location: list[float]
    distance_m: float = Field(
        ge=0, allow_inf_nan=False
    )
    duration_seconds: float = Field(
        ge=0, allow_inf_nan=False
    )
    geometry: list[list[float]] | None = None
    voice_instructions: list[TransportVoiceInstruction] = Field(
        default_factory=list
    )


class TransportEtaResponse(BaseModel):
    pickup_eta_seconds: float | None = None
    transport_eta_seconds: float | None = None
    pickup_distance_km: float | None = None
    transport_distance_km: float | None = None
    transport_maneuvers: list[TransportManeuver] | None = None
    pickup_route_coordinates: list[list[float]] | None = None
    transport_route_coordinates: list[list[float]] | None = None
    calculated_at: datetime


def _valid_eta_coordinates(
    latitude: float | None,
    longitude: float | None,
) -> bool:
    return (
        latitude is not None
        and longitude is not None
        and math.isfinite(latitude)
        and math.isfinite(longitude)
        and -90 <= latitude <= 90
        and -180 <= longitude <= 180
    )


def _transport_eta_details(
    origin_lat: float,
    origin_lon: float,
    dest_lat: float,
    dest_lon: float,
    *,
    include_geometry: bool = False,
) -> tuple[
    float | None,
    list[list[float]] | None,
    float | None,
]:
    try:
        distance_km, duration, coordinates = get_driving_route_details(
            origin_lat,
            origin_lon,
            dest_lat,
            dest_lon,
            include_geometry=include_geometry,
        )
    except HTTPException:
        return None, None, None

    distance = None
    seconds = None

    if distance_km is not None:
        try:
            parsed_distance = float(distance_km)

            if (
                math.isfinite(parsed_distance)
                and parsed_distance >= 0
            ):
                distance = parsed_distance
        except (ArithmeticError, ValueError, TypeError):
            distance = None

    if duration is not None:
        try:
            parsed_seconds = float(duration)

            if (
                math.isfinite(parsed_seconds)
                and parsed_seconds >= 0
            ):
                seconds = parsed_seconds
        except (ArithmeticError, ValueError, TypeError):
            seconds = None

    return seconds, coordinates, distance


def _transport_navigation_eta_details(
    origin_lat: float,
    origin_lon: float,
    dest_lat: float,
    dest_lon: float,
) -> tuple[
    float | None,
    list[list[float]] | None,
    float | None,
    list[TransportManeuver] | None,
]:
    from app.services.routing import (
        get_driving_navigation_details,
    )

    try:
        distance_km, duration, coordinates, maneuvers = (
            get_driving_navigation_details(
                origin_lat,
                origin_lon,
                dest_lat,
                dest_lon,
                include_geometry=True,
            )
        )
    except HTTPException:
        return None, None, None, None

    def valid_number(value):
        if value is None or isinstance(value, bool):
            return None

        try:
            number = float(value)
        except (ArithmeticError, ValueError, TypeError):
            return None

        if not math.isfinite(number) or number < 0:
            return None

        return number

    seconds = valid_number(duration)
    distance = valid_number(distance_km)

    parsed_maneuvers = None

    if (
        isinstance(maneuvers, list)
        and 0 < len(maneuvers) <= 1000
        and seconds is not None
        and distance is not None
        and coordinates
        and len(coordinates) >= 2
    ):
        try:
            parsed_maneuvers = [
                TransportManeuver(**item)
                for item in maneuvers
            ]
        except (ValueError, TypeError):
            parsed_maneuvers = None

    return (
        seconds,
        coordinates,
        distance,
        parsed_maneuvers,
    )


TRANSPORT_ETA_COOLDOWN_SECONDS = 15


def _admit_transport_eta(
    db: Session,
    user_id: int,
) -> None:
    """Control de concurrencia y frecuencia compartido en PostgreSQL."""

    try:
        # El bloqueo permanece durante la transaccion
        # de la solicitud actual y se libera al cerrarla.
        acquired = db.execute(
            text(
                """
                SELECT pg_try_advisory_xact_lock(
                    hashtextextended(:lock_key, 0)
                )
                """
            ),
            {
                "lock_key":
                    f"woffygo:transport-eta:v1:{user_id}"
            },
        ).scalar_one()

        if not acquired:
            raise HTTPException(
                status_code=429,
                detail="Ya hay una consulta ETA en curso.",
                headers={
                    "Retry-After": str(
                        TRANSPORT_ETA_COOLDOWN_SECONDS
                    )
                },
            )

        bind = db.get_bind()

        if not isinstance(bind, Engine):
            raise HTTPException(
                status_code=503,
                detail="Estimacion temporalmente no disponible.",
            )

        # Transaccion independiente para conservar el limite
        # aun cuando Mapbox falle posteriormente.
        # No confirmar cambios de la sesion de la reserva.

        with bind.begin() as quota_db:

            quota_db.execute(
                text("SET LOCAL lock_timeout = '2s'")
            )

            quota_db.execute(
                text("SET LOCAL statement_timeout = '3s'")
            )

            admitted = quota_db.execute(
                text(
                    """
                    INSERT INTO transport_eta_rate_limits (
                        user_id,
                        next_allowed_at
                    )
                    VALUES (
                        :user_id,
                        clock_timestamp()
                        + make_interval(secs => :cooldown)
                    )
                    ON CONFLICT (user_id)
                    DO UPDATE SET
                        next_allowed_at =
                            clock_timestamp()
                            + make_interval(secs => :cooldown)
                    WHERE
                        transport_eta_rate_limits.next_allowed_at
                        <= clock_timestamp()
                    RETURNING user_id
                    """
                ),
                {
                    "user_id": user_id,
                    "cooldown": float(
                        TRANSPORT_ETA_COOLDOWN_SECONDS
                    ),
                },
            ).scalar_one_or_none()

        if admitted is None:
            raise HTTPException(
                status_code=429,
                detail="Espera unos segundos antes de consultar nuevamente.",
                headers={
                    "Retry-After": str(
                        TRANSPORT_ETA_COOLDOWN_SECONDS
                    )
                },
            )

    except SQLAlchemyError:
        # Fallar de forma cerrada: si no se puede acreditar
        # el limite, no se autoriza consumo de Mapbox.

        raise HTTPException(
            status_code=503,
            detail="Estimacion temporalmente no disponible.",
        ) from None


@router.post(
    "/{booking_id}/transport-eta",
    response_model=TransportEtaResponse,
)
def get_transport_eta(
    booking_id: int,
    payload: TransportEtaRequest,
    current_user: User = Depends(
        require_role(UserRole.WALKER)
    ),
    db: Session = Depends(get_db),
):
    # Aplicar exactamente las reglas de acceso del Radar.
    # No utilizar las coordenadas del telefono para
    # autorizar una reserva.

    assigned_booking = (
        db.query(Booking)
        .filter(
            Booking.id == booking_id,
            Booking.provider_id == current_user.id,
            Booking.service_type == ServiceType.TRANSPORT,
            Booking.status.in_(
                (
                    BookingStatus.ACCEPTED,
                    BookingStatus.IN_PROGRESS,
                )
            ),
        )
        .first()
    )

    if assigned_booking is not None:

        from app.services.profile_service_access import (
            ensure_profile_services_enabled,
        )

        ensure_profile_services_enabled(current_user)

        if current_user.service_type != "transport":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Acceso al traslado no autorizado.",
            )

        profile = (
            db.query(WalkerProfile)
            .filter(
                WalkerProfile.user_id == current_user.id
            )
            .first()
        )

        verification = (
            db.query(WalkerVerification)
            .filter(
                WalkerVerification.user_id == current_user.id
            )
            .order_by(WalkerVerification.id.desc())
            .first()
        )

        if (
            profile is None
            or not is_kyc_operationally_approved(
                verification,
                current_user.service_type,
            )
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Tu cuenta no esta habilitada para el traslado.",
            )

        booking = assigned_booking

    else:

        # Conservar las reglas originales del Radar
        # para solicitudes todavia no asignadas.

        bookings = _eligible_available_bookings(
            ServiceType.TRANSPORT,
            current_user,
            db,
            booking_id=booking_id,
        )

        if len(bookings) != 1:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Traslado no disponible.",
            )

        booking = bookings[0]

    is_assigned = assigned_booking is not None

    # Leer las coordenadas oficiales de la reserva.
    # No aceptar destinos arbitrarios desde Android.

    route = db.execute(
        text(
            """
            SELECT
                ST_Y(CAST(pickup_location AS geometry))
                    AS pickup_lat,
                ST_X(CAST(pickup_location AS geometry))
                    AS pickup_lon,
                ST_Y(CAST(dropoff_location AS geometry))
                    AS dropoff_lat,
                ST_X(CAST(dropoff_location AS geometry))
                    AS dropoff_lon
            FROM bookings
            WHERE id = :booking_id
              AND service_type = :transport_type
              AND (
                  (
                      :assigned = false
                      AND provider_id IS NULL
                      AND status = :requested_status
                  )
                  OR
                  (
                      :assigned = true
                      AND provider_id = :provider_id
                      AND status = :assigned_status
                  )
              )
            """
        ),
        {
            "booking_id": booking.id,
            "requested_status": BookingStatus.REQUESTED.name,
            "transport_type": ServiceType.TRANSPORT.name,
            "assigned": is_assigned,
            "provider_id": current_user.id,
            "assigned_status": (
                booking.status.name if is_assigned
                else BookingStatus.REQUESTED.name
            ),
        },
    ).first()

    if route is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Traslado no disponible.",
        )

    pickup_lat = (
        float(route.pickup_lat)
        if route.pickup_lat is not None else None
    )
    pickup_lon = (
        float(route.pickup_lon)
        if route.pickup_lon is not None else None
    )
    dropoff_lat = (
        float(route.dropoff_lat)
        if route.dropoff_lat is not None else None
    )
    dropoff_lon = (
        float(route.dropoff_lon)
        if route.dropoff_lon is not None else None
    )

    pickup_eta = None
    transport_eta = None
    pickup_distance_km = None
    transport_distance_km = None
    pickup_route_coordinates = None
    transport_route_coordinates = None
    transport_maneuvers = None

    if booking.status == BookingStatus.IN_PROGRESS:

        # Durante el traslado, calcular el tiempo restante
        # desde la ubicacion actual hasta el destino.
        # No calcular nuevamente una llegada al retiro.

        if _valid_eta_coordinates(
            dropoff_lat, dropoff_lon
        ):

            _admit_transport_eta(db, current_user.id)

            (
                transport_eta,
                transport_route_coordinates,
                transport_distance_km,
                transport_maneuvers,
            ) = _transport_navigation_eta_details(
                payload.latitude,
                payload.longitude,
                dropoff_lat,
                dropoff_lon,
            )

    elif _valid_eta_coordinates(pickup_lat, pickup_lon):

        # Radar y servicios aceptados:
        # posicion actual -> retiro -> destino.

        _admit_transport_eta(db, current_user.id)

        (pickup_eta, pickup_route_coordinates, pickup_distance_km) = (
            _transport_eta_details(
                payload.latitude,
                payload.longitude,
                pickup_lat,
                pickup_lon,
                include_geometry=is_assigned,
            )
        )

        if _valid_eta_coordinates(
            dropoff_lat, dropoff_lon
        ):
            (transport_eta, transport_route_coordinates, transport_distance_km) = (
                _transport_eta_details(
                    pickup_lat,
                    pickup_lon,
                    dropoff_lat,
                    dropoff_lon,
                    include_geometry=is_assigned,
                )
            )

    return TransportEtaResponse(
        pickup_eta_seconds=pickup_eta,
        transport_eta_seconds=transport_eta,
        pickup_distance_km=pickup_distance_km,
        transport_distance_km=transport_distance_km,
        transport_maneuvers=transport_maneuvers,
        pickup_route_coordinates=pickup_route_coordinates,
        transport_route_coordinates=transport_route_coordinates,
        calculated_at=datetime.now(timezone.utc),
    )


@router.get("/{booking_id}", response_model=BookingResponse)
def get_one(
    booking_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    booking = (
        db.query(Booking)
        .options(joinedload(Booking.booking_pets).joinedload(BookingPet.pet))
        .filter(Booking.id == booking_id)
        .first()
    )
    if booking is None:
        raise HTTPException(status_code=404, detail="Reserva no encontrada")

    is_owner = booking.owner_id == current_user.id
    is_provider = booking.provider_id == current_user.id
    is_admin = current_user.role == UserRole.ADMIN

    # Paseador elegible: solo si tiene rol WALKER, está online, verificado y la reserva está libre
    from app.services.bookings import is_booking_pet_snapshot_compatible
    is_eligible_candidate = False
    if current_user.role == UserRole.WALKER and booking.status == BookingStatus.REQUESTED and booking.provider_id is None:
        from app.services.profile_service_access import ensure_profile_services_enabled
        ensure_profile_services_enabled(current_user)

        profile = db.query(WalkerProfile).filter(WalkerProfile.user_id == current_user.id).first()
        if profile and profile.is_online:
            verification = (
                db.query(WalkerVerification)
                .filter(WalkerVerification.user_id == current_user.id)
                .order_by(WalkerVerification.id.desc())
                .first()
            )
            if is_kyc_operationally_approved(verification, current_user.service_type):
                expected_service = (
                    ServiceType.WALK if current_user.service_type == "walk"
                    else ServiceType.TRANSPORT if current_user.service_type == "transport"
                    else None
                )
                if booking.service_type == expected_service and booking.booking_pets:
                    compatible = True
                    for association in booking.booking_pets:
                        pet = association.pet
                        if pet is None or pet.species not in ("dog", "cat"):
                            compatible = False
                            break
                        if booking.service_type == ServiceType.WALK and pet.species != "dog":
                            compatible = False
                            break
                        if pet.has_special_needs and not profile.accepts_special_needs:
                            compatible = False
                            break
                        if pet.species == "cat" and (pet.is_ppp is True or not profile.accepts_cats):
                            compatible = False
                            break
                        if pet.species == "dog" and (
                            pet.is_ppp is None or (pet.is_ppp is True and not profile.accepts_ppp)
                        ):
                            compatible = False
                            break
                    if compatible:
                        compatible = all(
                            is_booking_pet_snapshot_compatible(
                                association, profile, booking.service_type
                            )
                            for association in booking.booking_pets
                        )
                    if compatible and booking.service_type == ServiceType.WALK:
                        within_coverage = db.execute(
                            text(
                                """
                                SELECT ST_DWithin(
                                    wp.current_location,
                                    b.pickup_location,
                                    LEAST(wp.search_radius_km, :max_radius_km) * 1000
                                )
                                FROM walker_profiles wp
                                JOIN bookings b ON b.id = :booking_id
                                WHERE wp.user_id = :provider_id
                                  AND wp.current_location IS NOT NULL
                                  AND wp.search_radius_km > 0
                                """
                            ),
                            {
                                "booking_id": booking.id,
                                "provider_id": current_user.id,
                                "max_radius_km": WALK_MAX_RADIUS_KM,
                            },
                        ).scalar()
                        compatible = within_coverage is True

                    is_eligible_candidate = compatible

    # Un candidato ocupado no puede acceder a una solicitud
    # que tampoco estaria autorizado a aceptar.
    if is_eligible_candidate:

        if booking.service_type == ServiceType.TRANSPORT:

            from app.services.bookings import (
                transport_schedule_conflict,
            )

            from app.services.transport_schedule import (
                ScheduleConflict,
            )

            is_eligible_candidate = (
                transport_schedule_conflict(
                    db,
                    current_user.id,
                    booking,
                    verify_road_transfer=False,
                ) == ScheduleConflict.NONE
            )

        else:

            occupied = (
                db.query(Booking.id)
                .filter(
                    Booking.provider_id == current_user.id,
                    Booking.status.in_(
                        (BookingStatus.ACCEPTED, BookingStatus.IN_PROGRESS)
                    ),
                )
                .first()
                is not None
            )

            if occupied:
                is_eligible_candidate = False

    if not (is_owner or is_provider or is_admin or is_eligible_candidate):
        raise HTTPException(status_code=403, detail="Sin acceso a esta reserva")

    _attach_extra_fields(db, booking)
    if current_user.role == UserRole.WALKER:
        from fastapi.responses import JSONResponse

        safe_booking = BookingResponse.model_validate(booking).model_copy(
            update={
                "owner_name": booking.owner.full_name
                if is_provider and booking.owner else None,
                "cancelled_by_name": booking.cancelled_by.full_name
                if is_provider
                and booking.status == BookingStatus.CANCELLED
                and booking.cancelled_by else None,
            }
        ).model_dump(
            mode="json",
            exclude={"platform_fee", "price_total"},
        )
        return JSONResponse(content=safe_booking)
    if is_owner:
        return BookingResponse.model_validate(booking).model_copy(
            update={
                "provider_name": booking.provider.full_name
                if booking.provider else None
            }
        )
    return booking


@router.patch("/{booking_id}/status", response_model=BookingResponse)
def update_status(
    booking_id: int,
    payload: BookingStatusUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if (
        payload.status != BookingStatus.COMPLETED
        and (
            payload.walk_early_finish_reason is not None
            or payload.walk_early_finish_note is not None
        )
    ):
        raise HTTPException(
            status_code=422,
            detail="Motivo anticipado fuera de la finalizacion",
        )

    if payload.status == BookingStatus.ACCEPTED:
        b = accept_booking(db, current_user, booking_id)
    elif payload.status == BookingStatus.IN_PROGRESS:
        b = start_booking(db, current_user, booking_id)
    elif payload.status == BookingStatus.COMPLETED:
        b = finish_booking(
            db,
            current_user,
            booking_id,
            delivery_pin=(
                payload.delivery_pin.get_secret_value()
                if payload.delivery_pin is not None
                else None
            ),
            walk_early_finish_reason=(
                payload.walk_early_finish_reason
            ),
            walk_early_finish_note=(
                payload.walk_early_finish_note
            ),
        )
    elif payload.status == BookingStatus.CANCELLED:
        b = cancel_booking(db, current_user, booking_id, payload.reason)
    else:
        raise HTTPException(status_code=400, detail="Acción no soportada para este estado")

    _attach_extra_fields(db, b)
    if current_user.role == UserRole.WALKER:
        from fastapi.responses import JSONResponse

        safe_booking = BookingResponse.model_validate(b).model_dump(
            mode="json",
            exclude={"platform_fee", "price_total"},
        )
        return JSONResponse(content=safe_booking)
    return b


# Historical recovery is exclusive to WALK.
# Never use these samples for TRANSPORT arrival evidence.

class WalkGpsRecoverySample(BaseModel):
    timestamp: int = Field(
        strict=True,
        ge=1,
        le=4102444800000,
    )
    latitude: float
    longitude: float
    accuracyMeters: float | None = None
    speedKmh: float | None = None
    mocked: bool | None = None


class WalkGpsRecoveryRequest(BaseModel):
    samples: list[WalkGpsRecoverySample] = Field(
        min_length=1,
        max_length=100,
    )


@router.post("/{booking_id}/locations/recover")
def recover_walk_locations(
    booking_id: int,
    payload: WalkGpsRecoveryRequest,
    current_user: User = Depends(
        require_role(UserRole.WALKER)
    ),
    db: Session = Depends(get_db),
):
    from datetime import timedelta
    from sqlalchemy import bindparam

    samples = payload.samples

    if not 1 <= len(samples) <= 100:
        raise HTTPException(
            status_code=422,
            detail="GPS_INVALID_BATCH",
        )

    timestamps = [sample.timestamp for sample in samples]

    if len(set(timestamps)) != len(timestamps):
        raise HTTPException(
            status_code=422,
            detail="GPS_DUPLICATE_BATCH_TIMESTAMPS",
        )

    # Serialize all GPS writes for the same booking.
    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )

    if booking is None:
        raise HTTPException(
            status_code=404,
            detail="GPS_BOOKING_NOT_FOUND",
        )

    if booking.provider_id != current_user.id:
        raise HTTPException(
            status_code=403,
            detail="GPS_PROVIDER_NOT_AUTHORIZED",
        )

    if booking.status != BookingStatus.IN_PROGRESS:
        raise HTTPException(
            status_code=400,
            detail="GPS_BOOKING_NOT_ACTIVE",
        )

    if booking.service_type != ServiceType.WALK:
        raise HTTPException(
            status_code=409,
            detail="GPS_RECOVERY_WALK_ONLY",
        )

    started = booking.started_at

    if (
        started is None
        or started.tzinfo is None
        or started.utcoffset() is None
    ):
        raise HTTPException(
            status_code=409,
            detail="GPS_START_NOT_CONFIRMED",
        )

    started = started.astimezone(timezone.utc)
    received = datetime.now(timezone.utc)

    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)

    accepted = []
    rejected = []
    eligible = []

    for sample in samples:
        captured = epoch + timedelta(
            milliseconds=sample.timestamp
        )

        invalid = (
            sample.mocked is True
            or captured < started
            or (received - captured).total_seconds() > 86400
            or (captured - received).total_seconds() > 5
            or not math.isfinite(sample.latitude)
            or not math.isfinite(sample.longitude)
            or not -90 <= sample.latitude <= 90
            or not -180 <= sample.longitude <= 180
            or (
                sample.accuracyMeters is not None
                and (
                    not math.isfinite(sample.accuracyMeters)
                    or sample.accuracyMeters < 0
                )
            )
            or (
                sample.speedKmh is not None
                and (
                    not math.isfinite(sample.speedKmh)
                    or sample.speedKmh < 0
                )
            )
        )

        if invalid:
            rejected.append(sample.timestamp)
            continue

        eligible.append((sample, captured))

    previous = {}

    if eligible:
        statement = text("""
            SELECT
                captured_at,
                ST_X(CAST(location AS geometry)) AS longitude,
                ST_Y(CAST(location AS geometry)) AS latitude
            FROM walk_locations
            WHERE walk_id = :booking_id
              AND captured_at IN :capture_times
            ORDER BY id ASC
        """).bindparams(
            bindparam(
                "capture_times",
                expanding=True,
            )
        )

        rows = db.execute(
            statement,
            {
                "booking_id": booking_id,
                "capture_times": [
                    captured
                    for _, captured in eligible
                ],
            },
        ).mappings().all()

        for row in rows:
            previous.setdefault(
                row["captured_at"],
                row,
            )

    inserts = []

    for sample, captured in eligible:
        existing = previous.get(captured)

        if existing is not None:
            if (
                float(existing["latitude"]) ==
                    float(sample.latitude)
                and float(existing["longitude"]) ==
                    float(sample.longitude)
            ):
                # A previous successful delivery is acknowledged.
                accepted.append(sample.timestamp)
            else:
                # Never overwrite an existing capture.
                rejected.append(sample.timestamp)

            continue

        inserts.append(
            WalkLocation(
                walk_id=booking_id,
                location=WKTElement(
                    f"POINT({sample.longitude} "
                    f"{sample.latitude})",
                    srid=4326,
                ),
                accuracy_meters=sample.accuracyMeters,
                speed_kmh=sample.speedKmh,
                captured_at=captured,
                recorded_at=received,
                is_mocked=sample.mocked,
            )
        )

        accepted.append(sample.timestamp)

    if inserts:
        db.add_all(inserts)

    # Do not acknowledge anything until the transaction succeeds.
    db.commit()

    return {
        "status": "ok",
        "accepted_timestamps": sorted(accepted),
        "rejected_timestamps": sorted(rejected),
    }


@router.post("/{booking_id}/location", status_code=status.HTTP_201_CREATED)
def add_location(
    booking_id: int,
    payload: BookingLocationCreate,
    current_user: User = Depends(require_role(UserRole.WALKER)),
    db: Session = Depends(get_db),
):
    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )

    if booking is None:
        raise HTTPException(
            status_code=404,
            detail="Reserva no encontrada",
        )
    if booking.provider_id != current_user.id:
        raise HTTPException(status_code=403, detail="No asignado a esta reserva")
    if booking.status != BookingStatus.IN_PROGRESS:
        raise HTTPException(status_code=400, detail="Solo se reporta ubicación en servicios en progreso")

    captured_at = payload.captured_at
    received_at = datetime.now(timezone.utc)

    if captured_at is not None:
        if (
            captured_at.tzinfo is None
            or captured_at.utcoffset() is None
        ):
            raise HTTPException(
                status_code=422,
                detail="La fecha de captura GPS requiere zona horaria",
            )

        captured_at = captured_at.astimezone(timezone.utc)

        if (
            captured_at - received_at
        ).total_seconds() > 5:
            raise HTTPException(
                status_code=422,
                detail="Fecha de captura GPS futura no valida",
            )

    if booking.service_type in (
        ServiceType.WALK, ServiceType.TRANSPORT
    ):
        if (
            not math.isfinite(payload.latitude)
            or not math.isfinite(payload.longitude)
            or not -90 <= payload.latitude <= 90
            or not -180 <= payload.longitude <= 180
        ):
            raise HTTPException(
                status_code=422,
                detail="Coordenadas GPS no validas",
            )

        if payload.accuracy_meters is not None:
            if (
                not math.isfinite(payload.accuracy_meters)
                or payload.accuracy_meters < 0
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Precision GPS no valida",
                )

        if payload.speed_kmh is not None:
            if (
                not math.isfinite(payload.speed_kmh)
                or payload.speed_kmh < 0
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Velocidad GPS no valida",
                )


    # WALK: retain real capture time and reject invalid history.
    # TRANSPORT arrival timing remains unchanged.
    if booking.service_type == ServiceType.WALK:
        if captured_at is not None:
            started_at = booking.started_at

            if (
                started_at is None
                or started_at.tzinfo is None
                or started_at.utcoffset() is None
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Inicio del paseo sin confirmar",
                )

            if captured_at < started_at.astimezone(timezone.utc):
                raise HTTPException(
                    status_code=422,
                    detail="Captura anterior al inicio del paseo",
                )

            if (received_at - captured_at).total_seconds() > 86400:
                raise HTTPException(
                    status_code=422,
                    detail="Captura GPS fuera del plazo de recuperacion",
                )

            # The booking row is already locked with FOR UPDATE.
            # Concurrent requests through this endpoint are serialized.
            previous = db.execute(
                text("""
                    SELECT
                        id,
                        ST_X(CAST(location AS geometry)) AS longitude,
                        ST_Y(CAST(location AS geometry)) AS latitude
                    FROM walk_locations
                    WHERE walk_id = :booking_id
                      AND captured_at = :captured_at
                    ORDER BY id ASC
                    LIMIT 1
                """),
                {
                    "booking_id": booking.id,
                    "captured_at": captured_at,
                },
            ).mappings().first()

            if previous is not None:
                if (
                    float(previous["latitude"]) != float(payload.latitude)
                    or float(previous["longitude"]) != float(payload.longitude)
                ):
                    raise HTTPException(
                        status_code=409,
                        detail="Capturas GPS contradictorias",
                    )

                # Idempotent acknowledgement. Keep the original row.
                return {"status": "ok"}

    loc = WalkLocation(
        walk_id=booking.id,
        location=WKTElement(f"POINT({payload.longitude} {payload.latitude})", srid=4326),
        accuracy_meters=payload.accuracy_meters,
        speed_kmh=payload.speed_kmh,
        captured_at=captured_at,
        is_mocked=payload.is_mocked,
    )
    if booking.service_type == ServiceType.TRANSPORT:
        loc.recorded_at = received_at

    db.add(loc)
    db.commit()
    return {"status": "ok"}


@router.get("/{booking_id}/locations")
def get_booking_locations(
    booking_id: int,
    limit: int = Query(default=500, ge=1, le=1000),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    history_after_id: int | None = Query(default=None, ge=0),
):
    booking = get_booking_or_404(db, booking_id)
    if booking.owner_id != current_user.id and booking.provider_id != current_user.id and current_user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="No autorizado a ver este viaje")

    recent_transport_locations = (
        booking.service_type == ServiceType.TRANSPORT
        and booking.status == BookingStatus.IN_PROGRESS
    )

    query = (
        db.query(
            WalkLocation.id,
            WalkLocation.walk_id,
            func.ST_AsGeoJSON(WalkLocation.location).label("geojson"),
            WalkLocation.accuracy_meters,
            WalkLocation.speed_kmh,
            WalkLocation.recorded_at,
            WalkLocation.captured_at,
        )
        .filter(WalkLocation.walk_id == booking_id)
        .order_by(
            WalkLocation.recorded_at.desc(),
            WalkLocation.id.desc(),
        )
        if recent_transport_locations
        else db.query(
            WalkLocation.id,
            WalkLocation.walk_id,
            func.ST_AsGeoJSON(
                WalkLocation.location
            ).label("geojson"),
            WalkLocation.accuracy_meters,
            WalkLocation.speed_kmh,
            WalkLocation.recorded_at,
            WalkLocation.captured_at,
        )
        .filter(WalkLocation.walk_id == booking_id)
        .order_by(WalkLocation.recorded_at.asc())
    )

    history_mode = history_after_id is not None

    # History pages retain insertion IDs as their cursor.
    # WALK route chronology uses the actual capture time.
    if (
        booking.service_type == ServiceType.WALK
        and not history_mode
    ):
        query = query.order_by(None).order_by(
            func.coalesce(
                WalkLocation.captured_at,
                WalkLocation.recorded_at,
            ).asc(),
            WalkLocation.id.asc(),
        )

    if history_mode:
        if booking.service_type != ServiceType.WALK:
            raise HTTPException(
                status_code=400,
                detail="Historial paginado disponible para paseos",
            )

        query = (
            query.order_by(None)
            .filter(WalkLocation.id > history_after_id)
            .order_by(WalkLocation.id.asc())
        )

    from math import isfinite

    results = []
    rows = query.limit(limit).all()

    if recent_transport_locations:
        rows.reverse()

    for r in rows:
        if not r.geojson:
            continue

        try:
            geom = json.loads(r.geojson)
            if geom.get("type") != "Point":
                continue

            coords = geom.get("coordinates")
            if not isinstance(coords, (list, tuple)) or len(coords) < 2:
                continue

            lon = float(coords[0])
            lat = float(coords[1])

            if not (
                isfinite(lon)
                and isfinite(lat)
                and -180 <= lon <= 180
                and -90 <= lat <= 90
            ):
                continue
        except (TypeError, ValueError, IndexError, AttributeError):
            continue

        item = {
            "id": r.id,
            "walk_id": r.walk_id,
            "latitude": lat,
            "longitude": lon,
            "accuracy_meters": str(r.accuracy_meters) if r.accuracy_meters is not None else None,
            "speed_kmh": str(r.speed_kmh) if r.speed_kmh is not None else None,
            "recorded_at": r.recorded_at.isoformat() if r.recorded_at else "",
        }

        if booking.service_type == ServiceType.WALK:
            captured = r.captured_at
            received = r.recorded_at

            if captured is not None:
                if (
                    captured.utcoffset() is None
                    or received is None
                    or received.utcoffset() is None
                    or (captured - received).total_seconds() > 5
                ):
                    # Invalid capture time must not become fresh GPS.
                    continue

                started = booking.started_at

                if (
                    started is not None
                    and started.utcoffset() is not None
                    and captured < started
                ):
                    continue

            item["captured_at"] = (
                captured.isoformat()
                if captured is not None
                else None
            )

            item["received_at"] = item["recorded_at"]

            # Compatibility with existing route and metrics consumers.
            if captured is not None:
                item["recorded_at"] = captured.isoformat()

        results.append(item)

    if history_mode:
        next_after_id = (
            rows[-1].id
            if rows
            else history_after_id
        )

        return {
            "items": results,
            "next_after_id": next_after_id,
            "has_more": len(rows) == limit,
        }

    return results

class OwnerTransportTrackingResponse(BaseModel):
    booking_id: int
    position: list[float] | None = None
    recorded_at: str | None = None
    accuracy_meters: float | None = None
    position_age_seconds: float | None = None
    gps_fresh: bool = False
    transport_eta_seconds: float | None = None
    transport_distance_km: float | None = None
    transport_route_coordinates: list[list[float]] | None = None
    calculated_at: str | None = None


@router.get(
    "/{booking_id}/transport-tracking",
    response_model=OwnerTransportTrackingResponse,
)
def get_owner_transport_tracking(
    booking_id: int,
    current_user: User = Depends(
        require_role(UserRole.OWNER)
    ),
    db: Session = Depends(get_db),
):
    from datetime import datetime, timezone
    from math import isfinite

    booking = (
        db.query(Booking)
        .filter(
            Booking.id == booking_id,
            Booking.owner_id == current_user.id,
            Booking.service_type == ServiceType.TRANSPORT,
            Booking.status == BookingStatus.IN_PROGRESS,
        )
        .first()
    )

    if booking is None:
        raise HTTPException(
            status_code=404,
            detail="Traslado activo no disponible.",
        )

    response = OwnerTransportTrackingResponse(
        booking_id=booking.id,
    )

    if (
        booking.provider_id is None
        or booking.started_at is None
    ):
        return response

    # Utilizar exclusivamente coordenadas
    # registradas para esta reserva desde su inicio.
    #
    # El propietario no proporciona coordenadas.

    rows = (
        db.query(
            WalkLocation.id,
            WalkLocation.recorded_at,
            WalkLocation.accuracy_meters,
            func.ST_AsGeoJSON(
                WalkLocation.location
            ).label("geojson"),
        )
        .filter(
            WalkLocation.walk_id == booking.id,
            WalkLocation.recorded_at >= booking.started_at,
            WalkLocation.accuracy_meters.isnot(None),
            WalkLocation.accuracy_meters >= 0,
            WalkLocation.accuracy_meters <= 50,
        )
        .order_by(
            WalkLocation.recorded_at.desc(),
            WalkLocation.id.desc(),
        )
        .limit(20)
        .all()
    )

    now = datetime.now(timezone.utc)

    for row in rows:
        try:
            geometry = json.loads(row.geojson)

            if geometry.get("type") != "Point":
                continue

            coords = geometry.get("coordinates")

            if (
                not isinstance(coords, (list, tuple))
                or len(coords) < 2
            ):
                continue

            lon = float(coords[0])
            lat = float(coords[1])
            accuracy = float(row.accuracy_meters)

            if not (
                isfinite(lon)
                and isfinite(lat)
                and isfinite(accuracy)
                and -180 <= lon <= 180
                and -90 <= lat <= 90
                and 0 <= accuracy <= 50
            ):
                continue

            recorded = row.recorded_at

            if (
                recorded is None
                or recorded.tzinfo is None
                or recorded.utcoffset() is None
            ):
                continue

            recorded = recorded.astimezone(timezone.utc)

            age = (now - recorded).total_seconds()

            if not isfinite(age) or age < 0:
                continue

        except (
            TypeError,
            ValueError,
            AttributeError,
            ArithmeticError,
        ):
            continue

        response.position = [lon, lat]
        response.recorded_at = recorded.isoformat()
        response.accuracy_meters = accuracy
        response.position_age_seconds = age
        response.gps_fresh = age <= 60

        break

    # Una posicion antigua puede visualizarse como
    # ultima ubicacion conocida, pero no como GPS activo.
    # No solicitar una estimacion vial con ese dato.

    if (
        response.position is None
        or not response.gps_fresh
    ):
        return response

    destination_lat = booking.dropoff_latitude
    destination_lon = booking.dropoff_longitude

    if (
        destination_lat is None
        or destination_lon is None
    ):
        return response

    try:
        destination_lat = float(destination_lat)
        destination_lon = float(destination_lon)
    except (TypeError, ValueError, ArithmeticError):
        return response

    if not (
        isfinite(destination_lat)
        and isfinite(destination_lon)
        and -90 <= destination_lat <= 90
        and -180 <= destination_lon <= 180
    ):
        return response

    # Conservar el control de frecuencia backend.
    # No crear una via alternativa sin limite.

    _admit_transport_eta(db, current_user.id)

    seconds, coordinates, distance = (
        _transport_eta_details(
            response.position[1],
            response.position[0],
            destination_lat,
            destination_lon,
            include_geometry=True,
        )
    )

    if (
        seconds is not None
        and isfinite(seconds)
        and seconds >= 0
        and distance is not None
        and isfinite(distance)
        and distance >= 0
        and coordinates
        and len(coordinates) >= 2
    ):
        response.transport_eta_seconds = seconds
        response.transport_distance_km = distance
        response.transport_route_coordinates = coordinates
        response.calculated_at = (
            datetime.now(timezone.utc).isoformat()
        )

    return response

@router.post("/{booking_id}/delivery-pin")
def get_owner_transport_delivery_pin(
    booking_id: int,
    current_user: User = Depends(
        require_role(UserRole.OWNER)
    ),
    db: Session = Depends(get_db),
):
    """
    Generate or retrieve the private delivery PIN.

    Only the owner of an active transport may obtain it.
    """

    from fastapi.responses import JSONResponse

    from app.services.transport_delivery import (
        get_or_create_owner_delivery_pin,
    )

    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )

    if (
        booking is None
        or booking.owner_id != current_user.id
    ):
        raise HTTPException(
            status_code=404,
            detail="Reserva no encontrada",
        )

    if (
        booking.service_type not in (ServiceType.TRANSPORT, ServiceType.WALK)
        or booking.status != BookingStatus.IN_PROGRESS
    ):
        raise HTTPException(
            status_code=409,
            detail="PIN de entrega no disponible",
        )

    pin = get_or_create_owner_delivery_pin(
        db,
        booking,
        current_user.id,
    )

    booking_identifier = booking.id

    # Credential creation must be persisted before
    # exposing the PIN to the authorized owner.

    db.commit()

    return JSONResponse(
        content={
            "booking_id": booking_identifier,
            "delivery_pin": pin,
        },
        headers={
            "Cache-Control": (
                "no-store, no-cache, private, "
                "max-age=0, must-revalidate"
            ),
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@router.post("/{booking_id}/delivery-pin/renew")
def renew_owner_transport_delivery_pin(
    booking_id: int,
    current_user: User = Depends(
        require_role(UserRole.OWNER)
    ),
    db: Session = Depends(get_db),
):
    """
    Rotate the private delivery PIN without returning it.

    Only the owner of an active transport may obtain it.
    """

    from fastapi.responses import JSONResponse

    from app.services.transport_delivery import (
        renew_owner_delivery_pin,
    )

    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )

    if (
        booking is None
        or booking.owner_id != current_user.id
    ):
        raise HTTPException(
            status_code=404,
            detail="Reserva no encontrada",
        )

    if (
        booking.service_type not in (ServiceType.TRANSPORT, ServiceType.WALK)
        or booking.status != BookingStatus.IN_PROGRESS
    ):
        raise HTTPException(
            status_code=409,
            detail="PIN de entrega no disponible",
        )

    renew_owner_delivery_pin(
        db,
        booking,
        current_user.id,
    )

    booking_identifier = booking.id

    # Persist credential rotation before confirming success.
    # Never include the replacement PIN in this response.

    db.commit()

    return JSONResponse(
        content={
            "booking_id": booking_identifier,
            "renewed": True,
        },
        headers={
            "Cache-Control": (
                "no-store, no-cache, private, "
                "max-age=0, must-revalidate"
            ),
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@router.get("/{booking_id}/transport-arrival")
def get_provider_transport_arrival(
    booking_id: int,
    current_user: User = Depends(
        require_role(UserRole.WALKER)
    ),
    db: Session = Depends(get_db),
):
    """
    Read-only arrival and delivery readiness.

    This endpoint never exposes the PIN and cannot
    complete a transport.
    """

    from fastapi.responses import JSONResponse

    from app.services.transport_arrival import (
        evaluate_transport_arrival,
    )

    from app.models.transport_delivery_credential import (
        TransportDeliveryCredential,
    )

    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_id)
        .one_or_none()
    )

    if (
        booking is None
        or booking.provider_id != current_user.id
    ):
        raise HTTPException(
            status_code=404,
            detail="Reserva no encontrada",
        )

    if (
        booking.service_type != ServiceType.TRANSPORT
        or booking.status != BookingStatus.IN_PROGRESS
    ):
        raise HTTPException(
            status_code=409,
            detail="Traslado no disponible para entrega",
        )

    evidence = evaluate_transport_arrival(
        db,
        booking,
    )

    credential = (
        db.query(TransportDeliveryCredential)
        .filter(
            TransportDeliveryCredential.booking_id
            == booking.id
        )
        .one_or_none()
    )

    pin_ready = (
        credential is not None
        and credential.used_at is None
        and credential.invalidated_at is None
    )

    now = datetime.now(timezone.utc)

    pin_locked = bool(
        pin_ready
        and credential.locked_until is not None
        and credential.locked_until > now
    )

    return JSONResponse(
        content={
            "booking_id": booking.id,
            "arrival_eligible": evidence.eligible,
            "arrival_reason": evidence.reason,
            "distance_meters": evidence.distance_meters,
            "valid_samples": evidence.valid_samples,
            "dwell_seconds": evidence.dwell_seconds,
            "pin_ready": bool(pin_ready),
            "pin_locked": pin_locked,
            "can_submit_delivery": bool(
                evidence.eligible
                and pin_ready
                and not pin_locked
            ),
            "checked_at": now.isoformat(),
        },
        headers={
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
        },
    )

@router.post("/{booking_id}/delivery-receipt")
def confirm_transport_receipt(
    booking_id: int,
    current_user: User = Depends(
        require_role(UserRole.OWNER)
    ),
    db: Session = Depends(get_db),
):
    """
    Confirm physical receipt of the animal.

    Physical receipt is persisted before protected financial confirmation.
    """

    from fastapi.responses import JSONResponse

    from app.models.transport_delivery_credential import (
        TransportDeliveryCredential,
    )

    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )

    if (
        booking is None
        or booking.owner_id != current_user.id
    ):
        raise HTTPException(
            status_code=404,
            detail="Reserva no encontrada",
        )

    if (
        booking.service_type != ServiceType.TRANSPORT
        or booking.status != BookingStatus.COMPLETED
        or booking.finished_at is None
    ):
        raise HTTPException(
            status_code=409,
            detail="El traslado no figura como completado",
        )

    credential = (
        db.query(TransportDeliveryCredential)
        .filter(
            TransportDeliveryCredential.booking_id
            == booking.id
        )
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )

    if (
        credential is None
        or credential.used_at is None
        or credential.invalidated_at is not None
        or credential.used_at > booking.finished_at
    ):
        raise HTTPException(
            status_code=409,
            detail="La entrega no esta acreditada",
        )

    if credential.owner_received_at is None:
        credential.owner_received_at = (
            datetime.now(timezone.utc)
        )

    result = {
        "booking_id": booking.id,
        "receipt_confirmed": True,
        "owner_received_at": (
            credential.owner_received_at.isoformat()
        ),
    }

    db.commit()

    # The physical receipt is already durable.
    # Financial errors must not erase it.

    result["financial_result"] = (
        _transport_receipt_financial_result(
            db,
            booking_id,
            current_user,
            process=True,
        )
    )

    return JSONResponse(
        content=result,
        headers={"Cache-Control": "no-store, private"},
    )


@router.get("/{booking_id}/delivery-receipt")
def get_transport_receipt(
    booking_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from fastapi.responses import JSONResponse

    from app.models.transport_delivery_credential import (
        TransportDeliveryCredential,
    )

    booking = db.get(Booking, booking_id)

    if booking is None:
        raise HTTPException(
            status_code=404,
            detail="Reserva no encontrada",
        )

    authorized = (
        (
            current_user.role == UserRole.OWNER
            and booking.owner_id == current_user.id
        )
        or
        (
            current_user.role == UserRole.WALKER
            and booking.provider_id == current_user.id
        )
    )

    if not authorized:
        raise HTTPException(
            status_code=404,
            detail="Reserva no encontrada",
        )

    if booking.service_type != ServiceType.TRANSPORT:
        raise HTTPException(
            status_code=409,
            detail="Recepcion no disponible",
        )

    credential = (
        db.query(TransportDeliveryCredential)
        .filter(
            TransportDeliveryCredential.booking_id
            == booking.id
        )
        .one_or_none()
    )

    received_at = None

    if (
        booking.status == BookingStatus.COMPLETED
        and credential is not None
        and credential.used_at is not None
        and credential.invalidated_at is None
    ):
        received_at = credential.owner_received_at

    financial_result = "NOT_CONFIRMED"

    if received_at is not None:
        if current_user.role == UserRole.OWNER:
            financial_result = (
                _transport_receipt_financial_result(
                    db,
                    booking.id,
                    current_user,
                    process=False,
                )
            )
        else:
            financial_result = "NOT_APPLICABLE"

    return JSONResponse(
        content={
            "booking_id": booking.id,
            "financial_result": financial_result,
            "receipt_confirmed": received_at is not None,
            "owner_received_at": (
                received_at.isoformat()
                if received_at is not None
                else None
            ),
        },
        headers={"Cache-Control": "no-store, private"},
    )

def _transport_receipt_financial_result(
    db: Session,
    booking_id: int,
    owner,
    *,
    process: bool = False,
) -> str:
    from app.models.payment import Payment, PaymentStatus
    from app.services.escrow import confirm_delivery

    payment = (
        db.query(Payment)
        .filter(Payment.booking_id == booking_id)
        .populate_existing()
        .one_or_none()
    )

    if payment is None:
        return "NO_PAYMENT"

    if payment.payer_id != owner.id:
        return "FINANCIAL_REVIEW_REQUIRED"

    if payment.financial_origin == "TEST":
        return "TEST_NO_RELEASE"

    if payment.financial_origin != "REAL":
        return "FINANCIAL_REVIEW_REQUIRED"

    if payment.status == PaymentStatus.RELEASED:
        return "RELEASED"

    if (
        payment.status != PaymentStatus.APPROVED
        or payment.dispute_opened_at is not None
    ):
        return "FINANCIAL_REVIEW_REQUIRED"

    if not process:
        return "PENDING_FINANCIAL_CONFIRMATION"

    payment_id = payment.id

    try:
        confirmed = confirm_delivery(
            db,
            payment_id,
            owner,
        )

        if (
            confirmed.financial_origin == "REAL"
            and confirmed.status == PaymentStatus.RELEASED
        ):
            return "RELEASED"

        return "FINANCIAL_REVIEW_REQUIRED"

    except HTTPException:
        db.rollback()

        # Another legitimate transaction may have
        # completed financial confirmation already.

        current = db.get(
            Payment,
            payment_id,
            populate_existing=True,
        )

        if (
            current is not None
            and current.payer_id == owner.id
            and current.financial_origin == "REAL"
            and current.status == PaymentStatus.RELEASED
        ):
            return "RELEASED"

        return "FINANCIAL_REVIEW_REQUIRED"


def _walk_receipt_result(
    db: Session,
    booking_id: int,
    owner,
    *,
    process: bool = False,
) -> str:
    """
    Reuse the protected financial evaluator without
    changing the existing release policy.
    """
    try:
        return _transport_receipt_financial_result(
            db,
            booking_id,
            owner,
            process=process,
        )
    except Exception as exc:
        db.rollback()
        print(
            "[walk_receipt] Financial evaluation:",
            type(exc).__name__,
        )
        return "FINANCIAL_REVIEW_REQUIRED"


@router.post("/{booking_id}/walk-receipt")
def confirm_walk_receipt(
    booking_id: int,
    current_user: User = Depends(
        require_role(UserRole.OWNER)
    ),
    db: Session = Depends(get_db),
):
    from fastapi.responses import JSONResponse

    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )

    if (
        booking is None
        or booking.owner_id != current_user.id
    ):
        raise HTTPException(
            status_code=404,
            detail="Reserva no encontrada",
        )

    now = datetime.now(timezone.utc)

    if (
        booking.service_type != ServiceType.WALK
        or booking.status != BookingStatus.COMPLETED
        or booking.provider_id is None
        or booking.started_at is None
        or booking.finished_at is None
        or booking.finished_at < booking.started_at
        or booking.finished_at > now
    ):
        raise HTTPException(
            status_code=409,
            detail="El paseo no figura como completado",
        )

    newly_confirmed = (
        booking.walk_owner_received_at is None
    )

    if newly_confirmed:
        booking.walk_owner_received_at = now

    result = {
        "booking_id": booking.id,
        "receipt_confirmed": True,
        "owner_received_at": (
            booking.walk_owner_received_at.isoformat()
        ),
    }

    # Persist physical receipt independently from
    # any subsequent financial operation.
    db.commit()

    result["financial_result"] = _walk_receipt_result(
        db,
        booking_id,
        current_user,
        process=newly_confirmed,
    )

    return JSONResponse(
        content=result,
        headers={"Cache-Control": "no-store, private"},
    )


@router.get("/{booking_id}/walk-receipt")
def get_walk_receipt(
    booking_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from fastapi.responses import JSONResponse

    booking = db.get(Booking, booking_id)

    if booking is None:
        raise HTTPException(
            status_code=404,
            detail="Reserva no encontrada",
        )

    is_owner = (
        current_user.role == UserRole.OWNER
        and booking.owner_id == current_user.id
    )

    is_provider = (
        current_user.role == UserRole.WALKER
        and booking.provider_id == current_user.id
    )

    if not (is_owner or is_provider):
        raise HTTPException(
            status_code=404,
            detail="Reserva no encontrada",
        )

    if booking.service_type != ServiceType.WALK:
        raise HTTPException(
            status_code=409,
            detail="Recepcion no disponible",
        )

    received_at = (
        booking.walk_owner_received_at
        if booking.status == BookingStatus.COMPLETED
        else None
    )

    result = {
        "booking_id": booking.id,
        "receipt_confirmed": received_at is not None,
        "owner_received_at": (
            received_at.isoformat()
            if received_at is not None
            else None
        ),
        "financial_result": "NOT_APPLICABLE",
    }

    if is_owner and received_at is not None:
        result["financial_result"] = _walk_receipt_result(
            db,
            booking_id,
            current_user,
            process=False,
        )

    return JSONResponse(
        content=result,
        headers={"Cache-Control": "no-store, private"},
    )



from pydantic import BaseModel as _WalkReviewBaseModel
from pydantic import Field as _WalkReviewField
from typing import Literal as _WalkReviewLiteral


class WalkEarlyReviewRequest(_WalkReviewBaseModel):
    resolution: _WalkReviewLiteral[
        "RELEASE_AUTHORIZED",
        "RELEASE_DENIED",
        "REFUND_CONFIRMED",
    ]
    note: str = _WalkReviewField(
        min_length=10,
        max_length=500,
    )


def _walk_early_review_payload(booking):
    return {
        "booking_id": booking.id,
        "receipt_confirmed": (
            booking.walk_owner_received_at is not None
        ),
        "owner_received_at": (
            booking.walk_owner_received_at.astimezone(timezone.utc).isoformat()
            if booking.walk_owner_received_at is not None
            else None
        ),
        "owner_id": booking.owner_id,
        "provider_id": booking.provider_id,
        "duration_minutes": booking.duration_minutes,
        "started_at": (
            booking.started_at.astimezone(timezone.utc).isoformat()
            if booking.started_at is not None
            else None
        ),
        "finished_at": (
            booking.finished_at.astimezone(timezone.utc).isoformat()
            if booking.finished_at is not None
            else None
        ),
        "elapsed_seconds": (
            (
                booking.finished_at - booking.started_at
            ).total_seconds()
            if booking.started_at is not None
            and booking.finished_at is not None
            else None
        ),
        "early_finish_reason": (
            booking.walk_early_finish_reason
        ),
        "early_finish_note": (
            booking.walk_early_finish_note
        ),
        "review_pending": (
            booking.walk_early_finish_reason is not None
            and booking.walk_early_review_resolved_at is None
        ),
        "resolution": (
            booking.walk_early_review_resolution
        ),
        "resolution_note": (
            booking.walk_early_review_resolution_note
        ),
        "resolved_by_id": (
            booking.walk_early_review_resolved_by_id
        ),
        "resolved_at": (
            booking.walk_early_review_resolved_at.astimezone(timezone.utc).isoformat()
            if booking.walk_early_review_resolved_at is not None
            else None
        ),
    }


@router.get("/{booking_id}/walk-early-review")
def get_walk_early_review(
    booking_id: int,
    current_user: User = Depends(
        require_role(UserRole.ADMIN)
    ),
    db: Session = Depends(get_db),
):
    from fastapi.responses import JSONResponse

    if current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=403,
            detail="Acceso administrativo requerido",
        )

    booking = db.get(Booking, booking_id)

    if (
        booking is None
        or booking.service_type != ServiceType.WALK
        or booking.walk_early_finish_reason is None
    ):
        raise HTTPException(
            status_code=404,
            detail="Revision anticipada no encontrada",
        )

    result = _walk_early_review_payload(booking)
    result["history"] = _walk_early_review_history(
        db, booking.id
    )

    return JSONResponse(
        content=result,
        headers={"Cache-Control": "no-store, private"},
    )


def _assert_walk_refund_evidence(
    db,
    booking,
    payment,
    now,
):
    from app.models.payment import PaymentStatus
    from app.models.payment_attempt import PaymentAttempt
    from app.models.payment_attempt_charge import PaymentAttemptCharge
    from app.models.payment_status_event import PaymentStatusEvent

    def reject():
        raise HTTPException(
            status_code=409,
            detail={
                "code": "WALK_REFUND_EVIDENCE_REQUIRED",
                "message": (
                    "No existe evidencia suficiente de "
                    "un reembolso total conciliado"
                ),
            },
        )

    # Require the original payment and the conservative
    # terminal transition already implemented in MP sync.

    if (
        payment is None
        or payment.booking_id != booking.id
        or payment.payer_id != booking.owner_id
        or payment.financial_origin not in ("TEST", "REAL")
        or payment.status != PaymentStatus.REFUNDED
        or payment.mp_status_detail not in (
            "refunded",
            "by_admin",
        )
        or not isinstance(payment.mp_payment_id, str)
        or not payment.mp_payment_id.isascii()
        or not payment.mp_payment_id.isdecimal()
        or len(payment.mp_payment_id) > 120
        or not payment.mp_payment_id.strip("0")
        or payment.amount is None
        or not payment.amount.is_finite()
        or payment.amount <= 0
        or payment.amount != booking.price_total
        or payment.approved_at is None
        or payment.approved_at > now
        or payment.released_at is not None
        or payment.confirmed_by_owner_at is not None
        or payment.dispute_opened_at is not None
        or payment.dispute_resolved_at is not None
    ):
        reject()

    # The caller holds the booking and payment row locks.
    # Read the linked reconciliation records afresh.

    attempts = (
        db.query(PaymentAttempt)
        .filter(
            PaymentAttempt.payment_id == payment.id
        )
        .populate_existing()
        .limit(2)
        .all()
    )

    if len(attempts) != 1:
        reject()

    attempt = attempts[0]

    if (
        attempt.payment_id != payment.id
        or attempt.mp_payment_id != payment.mp_payment_id
        or attempt.status not in ("approved", "refunded")
        or attempt.amount != payment.amount
        or attempt.currency != "ARS"
        or not attempt.mp_preference_id
        or attempt.mp_preference_id
            != payment.mp_preference_id
    ):
        reject()

    charges = (
        db.query(PaymentAttemptCharge)
        .filter(
            PaymentAttemptCharge.attempt_id == attempt.id
        )
        .populate_existing()
        .limit(2)
        .all()
    )

    if len(charges) != 1:
        reject()

    charge = charges[0]

    if (
        charge.attempt_id != attempt.id
        or charge.mp_payment_id != payment.mp_payment_id
        or charge.status != PaymentStatus.REFUNDED.value
        or charge.amount != payment.amount
        or charge.currency != "ARS"
    ):
        reject()

    approval_events = (
        db.query(PaymentStatusEvent)
        .filter(
            PaymentStatusEvent.payment_id == payment.id,
            PaymentStatusEvent.event_source
                == "mercadopago",
            PaymentStatusEvent.event_key
                == "mp-approved:" + payment.mp_payment_id,
            PaymentStatusEvent.previous_status
                == PaymentStatus.PENDING.value,
            PaymentStatusEvent.new_status
                == PaymentStatus.APPROVED.value,
            PaymentStatusEvent.mp_payment_id
                == payment.mp_payment_id,
        )
        .populate_existing()
        .limit(2)
        .all()
    )

    if len(approval_events) != 1:
        reject()

    refund_events = (
        db.query(PaymentStatusEvent)
        .filter(
            PaymentStatusEvent.payment_id == payment.id,
            PaymentStatusEvent.event_source
                == "mercadopago",
            PaymentStatusEvent.event_key
                == "mp-terminal-refund:" + payment.mp_payment_id,
            PaymentStatusEvent.previous_status
                == PaymentStatus.APPROVED.value,
            PaymentStatusEvent.new_status
                == PaymentStatus.REFUNDED.value,
            PaymentStatusEvent.mp_payment_id
                == payment.mp_payment_id,
        )
        .populate_existing()
        .limit(2)
        .all()
    )

    if len(refund_events) != 1:
        reject()

    approval_event = approval_events[0]
    refund_event = refund_events[0]

    if (
        approval_event.created_at is None
        or refund_event.created_at is None
        or refund_event.id <= approval_event.id
        or refund_event.created_at
            < approval_event.created_at
        or refund_event.created_at > now
    ):
        reject()

    # Reject inconsistent histories, including
    # releases, chargebacks or unresolved disputes.

    contradictory_event = (
        db.query(PaymentStatusEvent.id)
        .filter(
            PaymentStatusEvent.payment_id == payment.id,
            PaymentStatusEvent.new_status.in_(
                (
                    PaymentStatus.RELEASED.value,
                    PaymentStatus.DISPUTED.value,
                    PaymentStatus.CHARGED_BACK.value,
                )
            ),
        )
        .first()
    )

    if contradictory_event is not None:
        reject()


@router.post("/{booking_id}/walk-early-review")
def resolve_walk_early_review(
    booking_id: int,
    payload: WalkEarlyReviewRequest,
    current_user: User = Depends(
        require_role(UserRole.ADMIN)
    ),
    db: Session = Depends(get_db),
):
    from fastapi.responses import JSONResponse
    from app.models.payment import Payment, PaymentStatus

    if current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=403,
            detail="Acceso administrativo requerido",
        )

    if payload.resolution not in (
        "RELEASE_AUTHORIZED",
        "RELEASE_DENIED",
        "REFUND_CONFIRMED",
    ):
        raise HTTPException(
            status_code=422,
            detail="Resolucion no habilitada",
        )

    note = payload.note.strip()

    if len(note) < 10 or len(note) > 500:
        raise HTTPException(
            status_code=422,
            detail="Se requiere una justificacion administrativa",
        )

    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )

    if (
        booking is None
        or booking.service_type != ServiceType.WALK
        or booking.walk_early_finish_reason is None
    ):
        raise HTTPException(
            status_code=404,
            detail="Revision anticipada no encontrada",
        )

    previous_resolution = (
        booking.walk_early_review_resolution
    )

    if (
        booking.walk_early_review_resolved_at is not None
        and not (
            previous_resolution == "RELEASE_DENIED"
            and payload.resolution == "REFUND_CONFIRMED"
        )
    ):
        raise HTTPException(
            status_code=409,
            detail="La revision ya fue resuelta",
        )

    now = datetime.now(timezone.utc)

    if (
        booking.status != BookingStatus.COMPLETED
        or booking.provider_id is None
        or booking.started_at is None
        or booking.finished_at is None
        or booking.finished_at < booking.started_at
        or booking.finished_at > now
        or booking.duration_minutes <= 0
        or (
            booking.finished_at - booking.started_at
        ).total_seconds() >= booking.duration_minutes * 60
    ):
        raise HTTPException(
            status_code=409,
            detail="Evidencia de finalizacion no valida",
        )

    payment = (
        db.query(Payment)
        .filter(Payment.booking_id == booking.id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )

    if payload.resolution == "REFUND_CONFIRMED":
        _assert_walk_refund_evidence(
            db,
            booking,
            payment,
            now,
        )

    elif payload.resolution == "RELEASE_DENIED":
        if (
            payment is None
            or payment.payer_id != booking.owner_id
            or payment.financial_origin not in ("TEST", "REAL")
            or payment.status not in (
                PaymentStatus.APPROVED,
                PaymentStatus.DISPUTED,
            )
            or payment.released_at is not None
        ):
            raise HTTPException(
                status_code=409,
                detail="El pago requiere una revision independiente",
            )

    elif (
        payment is None
        or payment.financial_origin not in ("TEST", "REAL")
        or payment.payer_id != booking.owner_id
        or payment.status not in (
            PaymentStatus.APPROVED,
            PaymentStatus.DISPUTED,
        )
        or payment.released_at is not None
    ):
        raise HTTPException(
            status_code=409,
            detail="El pago requiere una revision independiente",
        )

    # This decision resolves only the early completion review.
    # It does not change payment origin, status, deadlines,
    # disputes, charges, refunds or payment events.

    booking.walk_early_review_resolved_at = now
    booking.walk_early_review_resolved_by_id = current_user.id
    booking.walk_early_review_resolution = payload.resolution
    booking.walk_early_review_resolution_note = note

    _append_walk_early_review_event(
        db,
        booking,
        previous_resolution,
        current_user,
        now,
    )

    result = _walk_early_review_payload(booking)
    result["history"] = _walk_early_review_history(
        db, booking.id
    )

    db.commit()

    return JSONResponse(
        content=result,
        headers={"Cache-Control": "no-store, private"},
    )



def _walk_early_review_history(db, booking_id):
    from sqlalchemy import text

    rows = db.execute(
        text(
            """
            SELECT
                id,
                previous_resolution,
                resolution,
                note,
                admin_id,
                decided_at,
                historical_import
            FROM walk_early_review_events
            WHERE booking_id = :booking_id
            ORDER BY id ASC
            """
        ),
        {"booking_id": booking_id},
    ).mappings().all()

    return [
        {
            "id": row["id"],
            "previous_resolution": row["previous_resolution"],
            "resolution": row["resolution"],
            "note": row["note"],
            "admin_id": row["admin_id"],
            "decided_at": row["decided_at"].astimezone(timezone.utc).isoformat(),
            "historical_import": row["historical_import"],
        }
        for row in rows
    ]


def _append_walk_early_review_event(
    db,
    booking,
    previous_resolution,
    admin,
    decided_at,
):
    from sqlalchemy import text
    from app.models.admin_action import AdminAction

    # Use the same database transaction as the
    # booking resolution. No independent commit.

    db.execute(
        text(
            """
            INSERT INTO walk_early_review_events (
                booking_id,
                previous_resolution,
                resolution,
                note,
                admin_id,
                decided_at,
                historical_import
            )
            VALUES (
                :booking_id,
                :previous_resolution,
                :resolution,
                :note,
                :admin_id,
                :decided_at,
                FALSE
            )
            """
        ),
        {
            "booking_id": booking.id,
            "previous_resolution": previous_resolution,
            "resolution": booking.walk_early_review_resolution,
            "note": booking.walk_early_review_resolution_note,
            "admin_id": admin.id,
            "decided_at": decided_at,
        },
    )

    # General administrative audit stores a short
    # reference, never a truncated copy of the note.

    db.add(
        AdminAction(
            admin_id=admin.id,
            admin_email=admin.email,
            action="walk_early_review",
            target_type="booking",
            target_id=booking.id,
            description=(
                "Decision: "
                + booking.walk_early_review_resolution
                + ". Consulte el historial estructurado de la reserva."
            ),
            created_at=decided_at,
        )
    )




# Independent care records for pedestrian WALK services.
from typing import Literal as WalkCareLiteral

from pydantic import (
    AwareDatetime as WalkCareAwareDatetime,
    UUID4 as WalkCareUUID4,
    ConfigDict as WalkCareConfigDict,
    field_validator as walk_care_field_validator,
)

from app.core.deps import get_current_user as get_walk_care_current_user
from app.services.walk_care import (
    WalkCareError,
    list_care_events,
    record_care_event,
)


class WalkCareEventInput(BaseModel):
    model_config = WalkCareConfigDict(extra="forbid")

    event_id: WalkCareUUID4
    kind: WalkCareLiteral["WATER", "PEE", "POOP", "REST"]
    occurred_at: WalkCareAwareDatetime

    @walk_care_field_validator("occurred_at", mode="before")
    @classmethod
    def parse_timestamp(cls, value):
        if (
            type(value) is not str
            or len(value) > 40
            or "T" not in value
        ):
            raise ValueError("Fecha ISO 8601 requerida")

        parsed = datetime.fromisoformat(value)

        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("Zona horaria requerida")

        return parsed


class WalkCareEventOutput(BaseModel):
    event_id: WalkCareUUID4
    kind: WalkCareLiteral["WATER", "PEE", "POOP", "REST"]
    occurred_at: WalkCareAwareDatetime
    received_at: WalkCareAwareDatetime


class WalkCareSummaryResponse(BaseModel):
    booking_id: int
    events: list[WalkCareEventOutput]


@router.get(
    "/{booking_id}/walk-summary",
    response_model=WalkCareSummaryResponse,
)
def get_walk_care_summary(
    booking_id: int,
    current_user: User = Depends(get_walk_care_current_user),
    db: Session = Depends(get_db),
):
    if current_user.role == UserRole.OWNER:
        participant = Booking.owner_id
    elif current_user.role == UserRole.WALKER:
        participant = Booking.provider_id
    else:
        raise HTTPException(
            status_code=404,
            detail="Paseo no disponible",
        )

    booking = (
        db.query(Booking)
        .filter(
            Booking.id == booking_id,
            Booking.service_type == ServiceType.WALK,
            participant == current_user.id,
        )
        .one_or_none()
    )

    try:
        rows = list_care_events(
            db, booking, current_user.id, current_user.role
        )
    except WalkCareError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.detail,
        ) from exc

    return {
        "booking_id": booking_id,
        "events": rows,
    }


@router.post(
    "/{booking_id}/walk-summary/events",
    response_model=WalkCareEventOutput,
)
def create_walk_care_event(
    booking_id: int,
    payload: WalkCareEventInput,
    current_user: User = Depends(require_role(UserRole.WALKER)),
    db: Session = Depends(get_db),
):
    try:
        booking = (
            db.query(Booking)
            .filter(
                Booking.id == booking_id,
                Booking.service_type == ServiceType.WALK,
                Booking.provider_id == current_user.id,
            )
            .with_for_update()
            .one_or_none()
        )

        result = record_care_event(
            db,
            booking,
            current_user.id,
            current_user.role,
            payload.event_id,
            payload.kind,
            payload.occurred_at,
        )

        db.commit()
        return result

    except WalkCareError as exc:
        db.rollback()

        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.detail,
        ) from exc

    except Exception:
        db.rollback()
        raise



# Private WALK photographic records.
from datetime import datetime as _PhotoDatetime
from re import fullmatch as _photo_fullmatch

from fastapi import Request as _PhotoRequest
from fastapi import Response as _PhotoResponse
from starlette.datastructures import UploadFile as _PhotoUploadFile
from starlette.concurrency import run_in_threadpool as _photo_threadpool

from pydantic import (
    BaseModel as _PhotoModel,
    ConfigDict as _PhotoConfig,
    UUID4 as _PhotoUUID4,
    AwareDatetime as _PhotoAwareDatetime,
)

from app.services import walk_photos as _private_walk_photos
from app.services.walk_care import WalkCareError as _PhotoCareError


class PrivateWalkPhotoReceipt(_PhotoModel):
    model_config = _PhotoConfig(extra="forbid")
    photo_id: _PhotoUUID4
    captured_at: _PhotoAwareDatetime
    received_at: _PhotoAwareDatetime


class PrivateWalkPhotoList(_PhotoModel):
    model_config = _PhotoConfig(extra="forbid")
    booking_id: int
    photos: list[PrivateWalkPhotoReceipt]


class PrivateWalkPhotoAccess(_PhotoModel):
    model_config = _PhotoConfig(extra="forbid")
    url: str
    expires_in: int


_PHOTO_ERROR_HEADERS = {"Cache-Control": "private, no-store"}


def _photo_http_error(code, detail):
    return HTTPException(
        status_code=code,
        detail=detail,
        headers=_PHOTO_ERROR_HEADERS,
    )


def _photo_no_cache(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"


def _photo_role(user):
    return str(getattr(user.role, "value", user.role)).lower()


def _photo_booking(db, booking_id, actor_id, role, lock=False):
    if role == "owner" and not lock:
        scope = Booking.owner_id == actor_id
    elif role == "walker":
        scope = Booking.provider_id == actor_id
    else:
        raise _photo_http_error(403, "Acceso no autorizado.")

    query = db.query(Booking).filter(
        Booking.id == booking_id,
        scope,
    )

    if lock:
        query = query.with_for_update()

    booking = query.first()

    if booking is None:
        raise _photo_http_error(404, "Paseo no disponible.")

    return booking


async def _parse_private_walk_photo(request):
    content_type = request.headers.get("content-type", "")

    if content_type.split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise _photo_http_error(415, "Formato de solicitud no admitido.")

    max_body = _private_walk_photos.MAX_BYTES + 65536
    declared = request.headers.get("content-length")

    if declared is not None:
        try:
            declared_size = int(declared)
        except (ValueError, TypeError):
            raise _photo_http_error(400, "Tamano de solicitud invalido.")

        if declared_size < 0:
            raise _photo_http_error(400, "Tamano de solicitud invalido.")

        if declared_size > max_body:
            raise _photo_http_error(413, "Solicitud demasiado grande.")

    body = bytearray()

    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > max_body:
                raise _photo_http_error(413, "Solicitud demasiado grande.")
            body.extend(chunk)
    except HTTPException:
        raise
    except Exception:
        raise _photo_http_error(400, "Carga incompleta.") from None

    if declared is not None and len(body) != declared_size:
        raise _photo_http_error(400, "Carga incompleta.")

    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}

        sent = True
        return {
            "type": "http.request",
            "body": bytes(body),
            "more_body": False,
        }

    bounded_request = _PhotoRequest(request.scope, receive=receive)

    try:
        async with bounded_request.form(max_files=1, max_fields=2) as form:
            entries = list(form.multi_items())

            if (
                len(entries) != 3
                or {name for name, _ in entries}
                != {"photo", "photo_id", "captured_at"}
            ):
                raise _photo_http_error(422, "Campos fotograficos invalidos.")

            values = dict(entries)

            photo = values["photo"]
            photo_id = values["photo_id"]
            captured_raw = values["captured_at"]

            if not isinstance(photo, _PhotoUploadFile):
                raise _photo_http_error(422, "Archivo requerido.")

            if (
                not isinstance(photo_id, str)
                or len(photo_id) != 36
                or not isinstance(captured_raw, str)
                or len(captured_raw) > 40
                or not _photo_fullmatch(
                    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
                    r"(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})",
                    captured_raw,
                )
            ):
                raise _photo_http_error(422, "Identidad u hora invalida.")

            try:
                identifier = _private_walk_photos.normalize_photo_id(photo_id)
                captured = _PhotoDatetime.fromisoformat(
                    captured_raw.replace("Z", "+00:00")
                )
                captured = _private_walk_photos.utc(captured)
            except (
                ValueError,
                _private_walk_photos.WalkPhotoError,
            ):
                raise _photo_http_error(422, "Identidad u hora invalida.") from None

            mime = (photo.content_type or "").split(";", 1)[0].strip().lower()

            if mime not in _private_walk_photos.ALLOWED_MIME:
                raise _photo_http_error(415, "Formato fotografico no admitido.")

            data = await photo.read(_private_walk_photos.MAX_BYTES + 1)

            if not data or len(data) > _private_walk_photos.MAX_BYTES:
                raise _photo_http_error(413, "Tamano fotografico invalido.")

            return identifier, captured, data, mime

    except HTTPException:
        raise
    except Exception:
        raise _photo_http_error(400, "Carga fotografica invalida.") from None


def _write_private_walk_photo(
    db, booking_id, actor_id, role, identifier, captured, data, mime
):
    try:
        booking = _photo_booking(
            db, booking_id, actor_id, role, lock=True
        )

        result = _private_walk_photos.record_photo(
            db, booking, actor_id, role,
            identifier, captured, data, mime,
        )

        db.commit()
        return result

    except (_private_walk_photos.WalkPhotoError, _PhotoCareError) as exc:
        db.rollback()
        raise _photo_http_error(exc.status_code, exc.detail) from None

    except HTTPException:
        db.rollback()
        raise

    except Exception:
        db.rollback()
        raise _photo_http_error(
            503, "No se pudo registrar la fotografia."
        ) from None


@router.post(
    "/{booking_id}/walk-summary/photos",
    response_model=PrivateWalkPhotoReceipt,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["photo_id", "captured_at", "photo"],
                        "properties": {
                            "photo_id": {"type": "string", "format": "uuid"},
                            "captured_at": {"type": "string", "format": "date-time"},
                            "photo": {"type": "string", "format": "binary"},
                        },
                    }
                }
            },
        }
    },
)
async def upload_private_walk_photo(
    booking_id: int,
    request: _PhotoRequest,
    response: _PhotoResponse,
    user=Depends(require_role(UserRole.WALKER)),
    db=Depends(get_db),
):
    _photo_no_cache(response)
    role = _photo_role(user)

    if role != "walker":
        raise _photo_http_error(403, "Acceso no autorizado.")

    actor_id = user.id

    identifier, captured, data, mime = await _parse_private_walk_photo(
        request
    )

    return await _photo_threadpool(
        _write_private_walk_photo,
        db, booking_id, actor_id, role,
        identifier, captured, data, mime,
    )


@router.get(
    "/{booking_id}/walk-summary/photos",
    response_model=PrivateWalkPhotoList,
)
def list_private_walk_photos(
    booking_id: int,
    response: _PhotoResponse,
    user=Depends(get_walk_care_current_user),
    db=Depends(get_db),
):
    _photo_no_cache(response)
    role = _photo_role(user)

    try:
        booking = _photo_booking(db, booking_id, user.id, role)

        return {
            "booking_id": booking_id,
            "photos": _private_walk_photos.list_photos(
                db, booking, user.id, role
            ),
        }

    except (_private_walk_photos.WalkPhotoError, _PhotoCareError) as exc:
        raise _photo_http_error(exc.status_code, exc.detail) from None


@router.get(
    "/{booking_id}/walk-summary/photos/{photo_id}/temporary-url",
    response_model=PrivateWalkPhotoAccess,
)
def get_private_walk_photo_access(
    booking_id: int,
    photo_id: _PhotoUUID4,
    response: _PhotoResponse,
    user=Depends(get_walk_care_current_user),
    db=Depends(get_db),
):
    _photo_no_cache(response)
    role = _photo_role(user)

    try:
        booking = _photo_booking(db, booking_id, user.id, role)

        return _private_walk_photos.temporary_photo_url(
            db, booking, user.id, role, photo_id
        )

    except (_private_walk_photos.WalkPhotoError, _PhotoCareError) as exc:
        raise _photo_http_error(exc.status_code, exc.detail) from None