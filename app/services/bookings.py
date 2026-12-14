from datetime import datetime, timezone
from decimal import Decimal
from fastapi import HTTPException, status
from geoalchemy2.elements import WKTElement
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.booking import Booking, BookingPet, BookingStatus, ServiceType
from app.models.payment import Payment, PaymentStatus
from app.models.pet import Pet
from app.models.user import User, UserRole
from app.models.walker_profile import WalkerProfile
from app.models.walker_verification import WalkerVerification, WalkerVerificationStatus
from app.services.kyc_eligibility import is_kyc_operationally_approved
from app.schemas.booking import BookingCreate
from app.services import push
from app.services.escrow import start_escrow_window
from app.services.pricing import walk_price, transport_price
from app.services.routing import (
    get_driving_distance_km,
    get_driving_route_metrics,
)

ALLOWED_TRANSITIONS: dict[BookingStatus, set[BookingStatus]] = {
    BookingStatus.REQUESTED: {BookingStatus.ACCEPTED, BookingStatus.REJECTED, BookingStatus.CANCELLED},
    BookingStatus.ACCEPTED: {BookingStatus.IN_PROGRESS, BookingStatus.CANCELLED},
    BookingStatus.IN_PROGRESS: {BookingStatus.COMPLETED, BookingStatus.CANCELLED},
    BookingStatus.COMPLETED: set(),
    BookingStatus.CANCELLED: set(),
    BookingStatus.REJECTED: set(),
}

MAX_PETS = 3


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _make_point(latitude: float, longitude: float) -> WKTElement:
    return WKTElement(f"POINT({longitude} {latitude})", srid=4326)


def get_platform_fee_rate() -> Decimal:
    # Comision plana del 15% por decision comercial (23/10/2026)
    return Decimal("0.15")


def validate_status_transition(current: BookingStatus, target: BookingStatus) -> None:
    if target not in ALLOWED_TRANSITIONS.get(current, set()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Transición de estado no permitida de {current.value} a {target.value}",
        )


def get_booking_or_404(db: Session, booking_id: int) -> Booking:
    booking = db.get(Booking, booking_id)
    if booking is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reserva no encontrada",
        )
    return booking


def calculate_quote(
    service_type: ServiceType,
    duration_minutes: int,
    num_pets: int,
    distance_km: Decimal | None = None,
) -> tuple[Decimal, Decimal, Decimal]:
    """Calcula precio total, comision y ganancia segun reglas oficiales del servidor."""
    if service_type == ServiceType.WALK:
        price_total = walk_price(duration_minutes, num_pets)
    elif service_type == ServiceType.TRANSPORT:
        if distance_km is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Se requiere la distancia calculada para cotizar Woofy Traslados",
            )
        price_total = transport_price(distance_km, num_pets)
    else:
        price_total = walk_price(duration_minutes, num_pets)

    fee_rate = get_platform_fee_rate()
    fee = (price_total * fee_rate).quantize(Decimal("0.01"))
    earnings = price_total - fee
    return price_total, fee, earnings


def _validate_requested_pickup(payload: BookingCreate):
    scheduled = payload.scheduled_pickup_at

    if payload.service_type != ServiceType.TRANSPORT:
        if scheduled is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="El horario programado corresponde a Woofy Traslados.",
            )
        return None

    if scheduled is None:
        # Un valor nulo explicito significa traslado inmediato.
        # Un cliente que omite el campo no elige una modalidad.
        if "scheduled_pickup_at" not in payload.model_fields_set:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Selecciona traslado inmediato o programado.",
            )
        return None

    if scheduled.utcoffset() is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El horario de retiro debe incluir zona horaria.",
        )

    scheduled = scheduled.astimezone(timezone.utc)

    if scheduled <= _now():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El horario de retiro debe ser futuro.",
        )

    return scheduled


def create_booking(db: Session, owner: User, payload: BookingCreate) -> Booking:
    from app.services.owner_verification import ensure_owner_can_contract
    owner = ensure_owner_can_contract(db, owner)
    from app.services.profile_service_access import ensure_profile_services_enabled
    ensure_profile_services_enabled(owner)
    scheduled_pickup = _validate_requested_pickup(payload)
    estimated_transport_seconds = None

    if len(payload.pet_ids) == 0 or len(payload.pet_ids) > MAX_PETS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Debes seleccionar entre 1 y {MAX_PETS} mascotas",
        )

    # Bloquear mascotas en orden estable hasta confirmar la reserva.
    # Coordina con update_pet y evita validar condiciones obsoletas.
    pets = (
        db.query(Pet)
        .filter(Pet.id.in_(payload.pet_ids))
        .order_by(Pet.id.asc())
        .with_for_update()
        .populate_existing()
        .all()
    )
    if len(pets) != len(payload.pet_ids):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Alguna de las mascotas no existe",
        )
    for pet in pets:
        if pet.owner_id != owner.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"La mascota '{pet.name}' no te pertenece",
            )

    if payload.service_type not in (ServiceType.WALK, ServiceType.TRANSPORT):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Solo se permiten reservas de paseo o Woofy Traslados.",
        )

    for pet in pets:
        if pet.species not in ("dog", "cat"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"La especie de {pet.name} no esta permitida.",
            )
        if payload.service_type == ServiceType.WALK and pet.species != "dog":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Los paseos son exclusivamente para perros.",
            )
        if pet.species == "cat" and pet.is_ppp is True:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Revisa la declaracion PPP de {pet.name}.",
            )
        if pet.species == "dog" and pet.is_ppp is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Completa la declaracion PPP de {pet.name} antes de reservar.",
            )
        if pet.has_special_needs and not (pet.notes or "").strip():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Completá las necesidades especiales y los cuidados "
                    f"requeridos de {pet.name} en Mis Mascotas antes de reservar."
                ),
            )

    num_pets = len(pets)
    distance_meters: Decimal | None = None
    destination_address: str | None = None

    if payload.service_type == ServiceType.TRANSPORT:
        if (
            payload.dropoff_latitude is None
            or payload.dropoff_longitude is None
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Woofy Traslados requiere coordenadas de destino validas",
            )
        destination_address = (payload.dropoff_address or "").strip()
        if not destination_address or len(destination_address) > 255:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Woofy Traslados requiere una direccion de destino valida de hasta 255 caracteres",
            )

        dist_km, route_duration = get_driving_route_metrics(
            payload.pickup_latitude,
            payload.pickup_longitude,
            payload.dropoff_latitude,
            payload.dropoff_longitude,
        )

        if (
            route_duration is None
            or not route_duration.is_finite()
            or route_duration < 0
            or route_duration > Decimal("2147483647")
            or (dist_km > 0 and route_duration == 0)
        ):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "No se pudo acreditar la duracion vial del traslado. "
                    "Intenta nuevamente."
                ),
            )

        from decimal import ROUND_CEILING

        estimated_transport_seconds = int(
            route_duration.to_integral_value(
                rounding=ROUND_CEILING
            )
        )
        distance_meters = (dist_km * Decimal("1000")).quantize(Decimal("0.01"))
        price_total = transport_price(dist_km, num_pets)
    else:
        price_total = walk_price(payload.duration_minutes, num_pets)

    # El telefono informa el importe que el dueno vio y confirmo.
    # El servidor calcula siempre el precio oficial y exige coincidencia.
    if payload.service_type == ServiceType.TRANSPORT:
        if payload.estimated_price is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Necesitas confirmar una cotizacion vigente antes de solicitar el traslado.",
            )
        if (
            not payload.estimated_price.is_finite()
            or payload.estimated_price <= Decimal("0.00")
            or payload.estimated_price != price_total
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="El precio del traslado cambio. Actualiza la cotizacion y confirma nuevamente.",
            )

    booking_notes = (
        f"Destino: {destination_address}" + (f" | {payload.notes}" if payload.notes else "")
        if payload.service_type == ServiceType.TRANSPORT and destination_address
        else payload.notes
    )
    if booking_notes is not None and len(booking_notes) > 500:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Las observaciones superan el limite de 500 caracteres.",
        )

    from app.services.pet_health_policy import (
        ensure_pet_health_for_service,
    )

    ensure_pet_health_for_service(
        db,
        [pet.id for pet in pets],
        owner.id,
        scheduled_pickup,
    )

    now = _now()
    booking = Booking(
        owner_id=owner.id,
        provider_id=None,
        service_type=payload.service_type,
        status=BookingStatus.REQUESTED,
        pickup_location=_make_point(payload.pickup_latitude, payload.pickup_longitude),
        pickup_address=payload.pickup_address,
        dropoff_location=(
            _make_point(payload.dropoff_latitude, payload.dropoff_longitude)
            if payload.service_type == ServiceType.TRANSPORT
            else None
        ),
        dropoff_address=destination_address,
        duration_minutes=payload.duration_minutes,
        estimated_transport_seconds=estimated_transport_seconds,
        notes=booking_notes,
        price_total=price_total,
        platform_fee=Decimal("0.00"),
        provider_earnings=Decimal("0.00"),
        distance_meters=distance_meters,
        requested_at=now,
        scheduled_pickup_at=scheduled_pickup,
        flagged_for_review=False,
    )
    db.add(booking)
    db.flush()

    for pet in pets:
        db.add(
            BookingPet(
                booking_id=booking.id,
                pet_id=pet.id,
                conditions_snapshot={
                    "name": pet.name,
                    "species": pet.species,
                    "is_ppp": pet.is_ppp,
                    "has_special_needs": pet.has_special_needs,
                    "notes": pet.notes,
                    "aggressive_with_dogs": pet.aggressive_with_dogs,
                    "aggressive_with_people": pet.aggressive_with_people,
                },
            )
        )

    db.commit()
    db.refresh(booking)

    try:
        notify_nearby_providers_new_booking(db, booking, pets)
    except Exception as e:
        print("[push] Error notificando proveedores:", type(e).__name__)

    return booking


def is_booking_pet_snapshot_compatible(
    association: BookingPet,
    profile: WalkerProfile,
    service_type: ServiceType,
) -> bool:
    """Conserva restricciones declaradas al reservar.

    Las verificaciones de condiciones actuales se mantienen
    en los puntos de acceso y aceptacion existentes.
    """
    snapshot = association.conditions_snapshot

    # Reserva anterior a CL145: no inventar condiciones historicas.
    # Los controles actuales siguen siendo obligatorios.
    if snapshot is None:
        return True

    if not isinstance(snapshot, dict):
        return False

    pet = association.pet
    species = snapshot.get("species")

    if (
        pet is None
        or species not in ("dog", "cat")
        or pet.species != species
        or service_type not in (ServiceType.WALK, ServiceType.TRANSPORT)
    ):
        return False

    if service_type == ServiceType.WALK and species != "dog":
        return False

    special = snapshot.get("has_special_needs")
    if not isinstance(special, bool):
        return False
    if special and not profile.accepts_special_needs:
        return False

    ppp = snapshot.get("is_ppp")

    if species == "cat":
        return (
            (ppp is False or ppp is None)
            and bool(profile.accepts_cats)
        )

    if not isinstance(ppp, bool):
        return False

    if ppp and not profile.accepts_ppp:
        return False

    return True

# Margenes operativos iniciales de planificacion.
# No representan una duracion vial medida.
# Mantener los mismos valores para todos los consumidores.
TRANSPORT_PICKUP_HANDLING_SECONDS = 600
TRANSPORT_DELIVERY_HANDLING_SECONDS = 600


def transport_schedule_conflict(
    db: Session,
    provider_id: int,
    booking: Booking,
    *,
    verify_road_transfer: bool = True,
    actual_start_at: datetime | None = None,
):
    """Read-only schedule evaluation.

    Acceptance must hold the provider row lock before
    calling this function. Advisory consumers do not
    reserve capacity and must not authorize acceptance.
    """

    from app.services.transport_schedule import (
        ScheduleConflict,
        TransportWindow,
        evaluate_transport_candidate,
        evaluate_transport_pair,
        transport_window_bounds,
    )

    from app.services.transport_schedule_routes import (
        RoadPoint,
        ScheduledTransport,
        evaluate_road_compatibility,
        valid_road_point,
    )

    from geoalchemy2.shape import to_shape

    def as_scheduled(item, pickup_override=None):

        if item.service_type != ServiceType.TRANSPORT:
            return None

        window = TransportWindow(
            pickup_at=(
                item.scheduled_pickup_at
                if pickup_override is None
                else pickup_override
            ),
            road_seconds=item.estimated_transport_seconds,
            pickup_handling_seconds=(
                TRANSPORT_PICKUP_HANDLING_SECONDS
                + (30 if pickup_override is not None else 0)
            ),
            delivery_handling_seconds=(
                TRANSPORT_DELIVERY_HANDLING_SECONDS
            ),
        )

        if transport_window_bounds(window) is None:
            return None

        try:

            pickup_shape = to_shape(item.pickup_location)
            dropoff_shape = to_shape(item.dropoff_location)

            pickup = RoadPoint(
                latitude=float(pickup_shape.y),
                longitude=float(pickup_shape.x),
            )

            dropoff = RoadPoint(
                latitude=float(dropoff_shape.y),
                longitude=float(dropoff_shape.x),
            )

        except (
            AttributeError,
            TypeError,
            ValueError,
            ArithmeticError,
        ):
            return None

        if (
            not valid_road_point(pickup)
            or not valid_road_point(dropoff)
        ):
            return None

        return ScheduledTransport(
            window=window,
            pickup=pickup,
            dropoff=dropoff,
        )

    if type(verify_road_transfer) is not bool:
        return ScheduleConflict.INVALID_DATA

    if actual_start_at is not None:

        # Only a definitively assigned transport may
        # be evaluated for actual commencement.
        if (
            not verify_road_transfer
            or booking.status != BookingStatus.ACCEPTED
            or booking.provider_id != provider_id
            or not isinstance(actual_start_at, datetime)
            or actual_start_at.utcoffset() is None
            or (
                booking.scheduled_pickup_at is not None
                and (
                    booking.scheduled_pickup_at.utcoffset() is None
                    or actual_start_at < booking.scheduled_pickup_at
                )
            )
        ):
            return ScheduleConflict.INVALID_DATA

    current = _now()

    immediate = (
        booking.service_type == ServiceType.TRANSPORT
        and booking.scheduled_pickup_at is None
    )

    # Instante interno de evaluacion, nunca un horario
    # programado atribuido al propietario.
    candidate = as_scheduled(
        booking,
        pickup_override=(
            actual_start_at
            if actual_start_at is not None
            else current if immediate else None
        ),
    )

    if candidate is None:
        return ScheduleConflict.INVALID_DATA

    active = (
        db.query(Booking)
        .filter(
            Booking.provider_id == provider_id,
            Booking.id != booking.id,
            Booking.status.in_(
                (
                    BookingStatus.ACCEPTED,
                    BookingStatus.IN_PROGRESS,
                )
            ),
        )
        .populate_existing()
        .all()
    )

    has_service_in_progress = any(
        item.status == BookingStatus.IN_PROGRESS
        for item in active
    )

    # Un inmediato pendiente de inicio tiene duracion
    # operativa incierta por aceptacion, pago y aproximacion.
    # No comprometer otros servicios durante esa ventana.
    if immediate:
        if active:
            return ScheduleConflict.ACTIVE_SERVICE

        if actual_start_at is not None and actual_start_at > current:
            return ScheduleConflict.INVALID_DATA

        return ScheduleConflict.NONE

    if any(
        item.service_type == ServiceType.TRANSPORT
        and item.scheduled_pickup_at is None
        for item in active
    ):
        return ScheduleConflict.ACTIVE_SERVICE

    if actual_start_at is None:

        result = evaluate_transport_candidate(
            candidate.window,
            now=current,
            has_service_in_progress=has_service_in_progress,
        )

        if result != ScheduleConflict.NONE:
            return result

    else:

        # A real start is not a future pickup request.
        # Its time is generated exclusively by the server.
        if has_service_in_progress:
            return ScheduleConflict.ACTIVE_SERVICE

        if actual_start_at > current:
            return ScheduleConflict.INVALID_DATA

    existing = []

    for item in active:

        scheduled = as_scheduled(item)

        # Unknown historical duration or coordinates
        # cannot be treated as a free interval.
        if scheduled is None:
            return ScheduleConflict.INVALID_DATA

        bounds = transport_window_bounds(
            scheduled.window
        )

        # An overdue accepted service remains unresolved.
        if bounds is None or bounds[0] <= current:
            return ScheduleConflict.ACTIVE_SERVICE

        preliminary = evaluate_transport_pair(
            candidate.window,
            scheduled.window,
            transfer_seconds=0,
        )

        if preliminary != ScheduleConflict.NONE:
            return preliminary

        existing.append(scheduled)

    # Advisory consumers filter known scheduling conflicts
    # without generating external route requests.
    # This is not authorization to accept a booking.
    if not verify_road_transfer:
        return ScheduleConflict.NONE

    candidate_start = transport_window_bounds(
        candidate.window
    )[0]

    previous = None
    following = None

    for scheduled in existing:

        start = transport_window_bounds(
            scheduled.window
        )[0]

        if start < candidate_start:

            if (
                previous is None
                or start > transport_window_bounds(
                    previous.window
                )[0]
            ):
                previous = scheduled

        else:

            if (
                following is None
                or start < transport_window_bounds(
                    following.window
                )[0]
            ):
                following = scheduled

    # Only adjacent appointments require new
    # inter-service routes when inserting a booking.
    if previous is not None:

        result = evaluate_road_compatibility(
            previous,
            candidate,
        )

        if result != ScheduleConflict.NONE:
            return result

    if following is not None:

        result = evaluate_road_compatibility(
            candidate,
            following,
        )

        if result != ScheduleConflict.NONE:
            return result

    # Recheck expiration after external route calls.
    if actual_start_at is None:

        return evaluate_transport_candidate(
            candidate.window,
            now=_now(),
            has_service_in_progress=False,
        )

    # The definitive start path performs its final
    # evaluation again if time advanced materially.
    return ScheduleConflict.NONE


def accept_booking(db: Session, provider: User, booking_id: int) -> Booking:
    from app.services.profile_service_access import ensure_profile_services_enabled
    ensure_profile_services_enabled(provider)
    # 1. Bloqueo pesimista de fila en BD para evitar asignaciones concurrentes
    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if booking is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reserva no encontrada",
        )

    # 2. Validar que la reserva siga disponible
    if booking.status != BookingStatus.REQUESTED or booking.provider_id is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Esta solicitud ya fue aceptada por otro paseador o ya no está disponible",
        )

    validate_status_transition(booking.status, BookingStatus.ACCEPTED)

    # Serializar aceptaciones del mismo prestador en la transaccion.
    # Bloquear solo la reserva no impide aceptar dos reservas distintas.
    locked_provider = (
        db.query(User)
        .filter(User.id == provider.id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if (
        locked_provider is None
        or not locked_provider.is_active
        or locked_provider.role != UserRole.WALKER
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="El prestador no esta disponible.",
        )

    provider = locked_provider
    ensure_profile_services_enabled(provider)

    # 3. Validar estado y verificacion del paseador
    profile = (
        db.query(WalkerProfile)
        .filter(WalkerProfile.user_id == provider.id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if profile is None or not profile.is_online:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Debes tener tu perfil activo y estar online para aceptar solicitudes",
        )

    verification = (
        db.query(WalkerVerification)
        .filter(WalkerVerification.user_id == provider.id)
        .order_by(WalkerVerification.id.desc())
        .populate_existing()
        .first()
    )
    from app.services.kyc_eligibility import is_provider_operationally_approved

    if not is_provider_operationally_approved(provider, verification):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tu cuenta debe estar verificada por un administrador para aceptar solicitudes",
        )

    # Preserve the original single-service policy
    # for walks. Transport uses the scheduling engine.
    if booking.service_type != ServiceType.TRANSPORT:
        active_booking = db.query(Booking).filter(
            Booking.provider_id == provider.id,
            Booking.status.in_([
                BookingStatus.ACCEPTED,
                BookingStatus.IN_PROGRESS,
            ]),
        ).first()

        if active_booking:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Ya tienes un servicio activo. Debes finalizarlo antes de tomar otro.",
            )

    # Compatibilidad obligatoria entre servicio y prestador.
    expected_provider_type = (
        "walk" if booking.service_type == ServiceType.WALK
        else "transport" if booking.service_type == ServiceType.TRANSPORT
        else None
    )
    if expected_provider_type is None or provider.service_type != expected_provider_type:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="El prestador no esta habilitado para este tipo de servicio.",
        )

    if not booking.booking_pets:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="La reserva no contiene mascotas.",
        )

    # Serialize compatibility checks with sensitive pet updates.
    # Keep the same ascending pet lock order as booking creation
    # and the existing health policy.
    compatibility_pet_ids = [
        association.pet_id
        for association in booking.booking_pets
    ]

    if (
        not compatibility_pet_ids
        or len(compatibility_pet_ids)
        != len(set(compatibility_pet_ids))
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No se pudieron acreditar las mascotas del servicio.",
        )

    locked_compatibility_pets = (
        db.query(Pet)
        .filter(
            Pet.id.in_(compatibility_pet_ids),
            Pet.owner_id == booking.owner_id,
        )
        .order_by(Pet.id.asc())
        .with_for_update()
        .populate_existing()
        .all()
    )

    if len(locked_compatibility_pets) != len(compatibility_pet_ids):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No se pudieron acreditar las mascotas del servicio.",
        )

    for association in booking.booking_pets:
        pet = association.pet
        if pet is None or pet.species not in ("dog", "cat"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="La reserva contiene una especie no admitida.",
            )
        if booking.service_type == ServiceType.WALK and pet.species != "dog":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Los paseos son exclusivamente para perros.",
            )
        if pet.has_special_needs and not profile.accepts_special_needs:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="El prestador no acepta mascotas con necesidades especiales.",
            )
        if pet.species == "cat":
            if pet.is_ppp is True:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="La declaracion PPP de la mascota es incompatible.",
                )
            if not profile.accepts_cats:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="El prestador no acepta traslados de gatos.",
                )
        if pet.species == "dog":
            if pet.is_ppp is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="La mascota requiere una declaracion PPP.",
                )
            if pet.is_ppp is True and not profile.accepts_ppp:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="El prestador no acepta perros declarados PPP.",
                )

    # Verificar tambien las condiciones originales de la reserva.
    # No permitir que una edicion posterior elimine restricciones.
    for association in booking.booking_pets:
        if not is_booking_pet_snapshot_compatible(
            association, profile, booking.service_type
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Las condiciones originales de la reserva no son compatibles con este prestador.",
            )

    # Cobertura obligatoria antes de aceptar un paseo.
    if booking.service_type == ServiceType.WALK:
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
                "provider_id": provider.id,
                "max_radius_km": WALK_MAX_RADIUS_KM,
            },
        ).scalar()
        if within_coverage is not True:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="La solicitud esta fuera de tu cobertura o no tenes ubicacion disponible.",
            )

    # El precio aceptado debe ser el registrado al solicitar la reserva.
    # Recalcularlo aqui podria modificar el importe informado al propietario.
    price_total = booking.price_total
    if (
        price_total is None
        or not price_total.is_finite()
        or price_total <= Decimal("0.00")
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="La reserva no tiene un precio valido. Requiere revision.",
        )

    fee_rate = get_platform_fee_rate()
    fee = (price_total * fee_rate).quantize(Decimal("0.01"))
    earnings = price_total - fee

    if booking.service_type == ServiceType.TRANSPORT:

        from app.services.transport_schedule import (
            ScheduleConflict,
        )

        conflict = transport_schedule_conflict(
            db,
            provider.id,
            booking,
        )

        if conflict != ScheduleConflict.NONE:

            messages = {
                ScheduleConflict.INVALID_DATA:
                    "No se pudo acreditar la duracion o el horario de tu agenda.",
                ScheduleConflict.EXPIRED_PICKUP:
                    "El horario de retiro de esta solicitud ya paso.",
                ScheduleConflict.OVERLAPPING:
                    "Este traslado se superpone con otro servicio reservado.",
                ScheduleConflict.TRANSFER_UNKNOWN:
                    "No se pudo calcular el desplazamiento entre servicios.",
                ScheduleConflict.INSUFFICIENT_TRANSFER:
                    "No hay tiempo suficiente para llegar al siguiente retiro.",
                ScheduleConflict.ACTIVE_SERVICE:
                    "Tenes un servicio en curso o una reserva vencida sin resolver.",
            }

            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=messages.get(
                    conflict,
                    "No se pudo verificar la compatibilidad horaria.",
                ),
            )

    from app.services.pet_health_policy import (
        ensure_booking_pet_health,
    )

    ensure_booking_pet_health(db, booking)

    booking.provider_id = provider.id
    booking.status = BookingStatus.ACCEPTED
    booking.accepted_at = _now()
    booking.price_total = price_total
    booking.platform_fee = fee
    booking.provider_earnings = earnings
    db.commit()
    db.refresh(booking)

    try:
        push.send_to_user(
            db,
            booking.owner_id,
            "¡Servicio confirmado!",
            f"{provider.full_name} aceptó tu solicitud. Total: ${price_total}",
            {"type": "booking_accepted", "booking_id": booking.id},
        )
    except Exception as e:
        print(f"[push] Error notificando al dueño: {e}")

    return booking


def start_booking(db: Session, provider: User, booking_id: int) -> Booking:
    if provider.role != UserRole.WALKER:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo el prestador puede iniciar el servicio.",
        )

    # Mismo orden de bloqueos que accept_booking:
    # primero reserva y luego prestador.
    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_id)
        .with_for_update()
        .populate_existing()
        .first()
    )

    if booking is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reserva no encontrada",
        )

    if booking.provider_id != provider.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No estás asignado a esta reserva",
        )
    locked_provider = (
        db.query(User)
        .filter(User.id == provider.id)
        .with_for_update()
        .populate_existing()
        .first()
    )

    if (
        locked_provider is None
        or locked_provider.role != UserRole.WALKER
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="El prestador no esta disponible.",
        )

    provider = locked_provider

    validate_status_transition(
        booking.status,
        BookingStatus.IN_PROGRESS,
    )

    # La fila del prestador permanece bloqueada hasta
    # finalizar la transaccion. Dos inicios del mismo
    # prestador no pueden superar este control a la vez.
    other_in_progress = (
        db.query(Booking.id)
        .filter(
            Booking.provider_id == provider.id,
            Booking.id != booking.id,
            Booking.status == BookingStatus.IN_PROGRESS,
        )
        .first()
    )

    if other_in_progress is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Ya tenes un servicio en curso. "
                "Debes finalizarlo antes de iniciar otro."
            ),
        )

    expected_provider_type = (
        "walk" if booking.service_type == ServiceType.WALK
        else "transport" if booking.service_type == ServiceType.TRANSPORT
        else None
    )

    if (
        expected_provider_type is None
        or provider.service_type != expected_provider_type
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No estas habilitado para este tipo de servicio.",
        )

    # Revalidar habilitacion y KYC en el momento real de inicio.
    # La aprobacion al aceptar no sustituye este control.
    from app.services.profile_service_access import ensure_profile_services_enabled
    ensure_profile_services_enabled(provider)

    verification = (
        db.query(WalkerVerification)
        .filter(WalkerVerification.user_id == provider.id)
        .order_by(WalkerVerification.id.desc())
        .first()
    )
    if not is_kyc_operationally_approved(verification, provider.service_type):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tu cuenta debe estar verificada por un administrador para iniciar el servicio.",
        )

    payment = db.query(Payment).filter(Payment.booking_id == booking.id).first()
    if payment is None or payment.status != PaymentStatus.APPROVED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El servicio no puede iniciarse sin pago aprobado",
        )

    # Un pago aprobado no autoriza un traslado anticipado.
    started_now = _now()

    if booking.service_type == ServiceType.TRANSPORT:
        scheduled = booking.scheduled_pickup_at

        if scheduled is not None and scheduled.utcoffset() is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="El traslado no tiene un horario de retiro valido.",
            )

        if (
            scheduled is not None
            and started_now < scheduled.astimezone(timezone.utc)
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Todavia no llego el horario programado de retiro.",
            )

    if booking.service_type == ServiceType.TRANSPORT:

        from datetime import timedelta

        from app.services.transport_schedule import (
            ScheduleConflict,
        )

        # Keep a short planning allowance for the time
        # spent checking the road routes.
        # This is not added to the persisted start time.
        validation_allowance = timedelta(seconds=30)

        # The actual-start evaluation must use a time
        # obtained from the server, not the client.
        started_now = _now()

        conflict = transport_schedule_conflict(
            db,
            provider.id,
            booking,
            actual_start_at=started_now,
        )

        if conflict != ScheduleConflict.NONE:

            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "No se pudo confirmar que este traslado "
                    "sea compatible con tu agenda actual. "
                    "Revisa tus servicios reservados."
                ),
            )

        checked_at = _now()

        # Avoid using a stale schedule evaluation.
        if (
            checked_at < started_now
            or checked_at - started_now > validation_allowance
        ):

            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "La comprobacion de agenda demoro demasiado. "
                    "Intenta iniciar nuevamente."
                ),
            )

        # Persist the time used by the schedule check.
        # All existing start prerequisites remain intact.

    from app.services.pet_health_policy import (
        ensure_booking_pet_health,
    )

    ensure_booking_pet_health(
        db,
        booking,
        check_schedule=False,
    )

    booking.status = BookingStatus.IN_PROGRESS
    booking.started_at = started_now
    db.commit()
    db.refresh(booking)
    return booking


def _validate_walk_completion(
    booking,
    finished_at,
    reason=None,
    note=None,
):
    allowed_reasons = {
        "VETERINARY_EMERGENCY",
        "PET_HEALTH",
        "SAFETY_RISK",
        "UNSAFE_WEATHER",
        "OWNER_REQUEST",
        "PROVIDER_EMERGENCY",
        "OTHER",
    }

    if (
        booking.started_at is None
        or booking.started_at.tzinfo is None
        or finished_at.tzinfo is None
        or finished_at < booking.started_at
        or type(booking.duration_minutes) is not int
        or booking.duration_minutes <= 0
    ):
        raise HTTPException(
            status_code=409,
            detail="No se pudo acreditar la duracion del paseo",
        )

    elapsed = (
        finished_at - booking.started_at
    ).total_seconds()

    required = booking.duration_minutes * 60

    if reason is not None:
        if (
            not isinstance(reason, str)
            or reason not in allowed_reasons
        ):
            raise HTTPException(
                status_code=422,
                detail="Motivo de finalizacion no valido",
            )

    if note is not None:
        if not isinstance(note, str):
            raise HTTPException(
                status_code=422,
                detail="Explicacion no valida",
            )

        note = note.strip() or None

        if note is not None and len(note) > 500:
            raise HTTPException(
                status_code=422,
                detail="La explicacion supera el limite permitido",
            )

    if elapsed >= required:
        # Time may have expired while the provider
        # was selecting an early completion reason.
        return None, None

    if reason is None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "WALK_EARLY_FINISH_REASON_REQUIRED",
                "message": (
                    "El paseo aun no cumplio la duracion contratada. "
                    "Indica un motivo de finalizacion anticipada."
                ),
                "elapsed_seconds": int(elapsed),
                "remaining_seconds": max(
                    1,
                    int(required - elapsed + 0.999999)
                ),
            },
        )

    if reason == "OTHER" and not note:
        raise HTTPException(
            status_code=422,
            detail="Debes explicar el motivo de finalizacion",
        )

    return reason, note


def finish_booking(
    db: Session,
    provider: User,
    booking_id: int,
    delivery_pin: str | None = None,
    walk_early_finish_reason: str | None = None,
    walk_early_finish_note: str | None = None,
) -> Booking:
    from app.services.transport_arrival import (
        evaluate_transport_arrival,
    )

    from app.services.transport_delivery import (
        verify_delivery_pin,
        consume_delivery_pin,
    )

    # Serialize completion with GPS ingestion
    # and other delivery operations.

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

    if (
        provider.role != UserRole.WALKER
        or booking.provider_id != provider.id
    ):
        raise HTTPException(
            status_code=403,
            detail="No estas asignado a esta reserva",
        )

    validate_status_transition(
        booking.status,
        BookingStatus.COMPLETED,
    )

    credential = None

    is_transport = (
        booking.service_type == ServiceType.TRANSPORT
    )

    if booking.service_type == ServiceType.WALK:
        if booking.status != BookingStatus.IN_PROGRESS:
            raise HTTPException(
                status_code=409,
                detail="El paseo no esta en curso",
            )

    elif not is_transport:
        raise HTTPException(
            status_code=409,
            detail="Tipo de servicio no compatible",
        )

    if is_transport:
        if (
            walk_early_finish_reason is not None
            or walk_early_finish_note is not None
        ):
            raise HTTPException(
                status_code=422,
                detail="Motivo anticipado no aplicable al traslado",
            )

        if booking.status != BookingStatus.IN_PROGRESS:
            raise HTTPException(
                status_code=409,
                detail="El traslado no esta en curso",
            )

        if delivery_pin is None:
            raise HTTPException(
                status_code=409,
                detail="Se requiere el PIN de entrega",
            )

        arrival = evaluate_transport_arrival(
            db,
            booking,
        )

        if not arrival.eligible:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "TRANSPORT_ARRIVAL_REQUIRED",
                    "reason": arrival.reason,
                    "message": (
                        "La llegada al destino todavia "
                        "no esta acreditada"
                    ),
                },
            )

        credential = verify_delivery_pin(
            db,
            booking,
            provider.id,
            delivery_pin,
        )

        if credential is None:
            # Persist failed attempts before returning
            # the HTTP rejection. No booking completion
            # or payment modification has occurred.

            db.commit()

            raise HTTPException(
                status_code=403,
                detail="PIN de entrega incorrecto",
            )

        # Recheck arrival immediately before consumption.
        # Both the booking and credential remain locked.

        arrival = evaluate_transport_arrival(
            db,
            booking,
        )

        if not arrival.eligible:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "TRANSPORT_ARRIVAL_REQUIRED",
                    "reason": arrival.reason,
                    "message": (
                        "La evidencia GPS debe actualizarse"
                    ),
                },
            )

    # Booking completion and PIN consumption are atomic.

    if credential is not None:
        consume_delivery_pin(
            db,
            credential,
        )

    finished_at = _now()

    if not is_transport:
        early_reason, early_note = _validate_walk_completion(
            booking,
            finished_at,
            walk_early_finish_reason,
            walk_early_finish_note,
        )


        if delivery_pin is None:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "WALK_DELIVERY_PIN_REQUIRED",
                    "message": "Se requiere el PIN de entrega",
                },
            )

        walk_credential = verify_delivery_pin(
            db,
            booking,
            provider.id,
            delivery_pin,
        )

        if walk_credential is None:
            # Persist failed attempts only. No completion.
            db.commit()
            raise HTTPException(
                status_code=403,
                detail="PIN de entrega incorrecto",
            )

        # Atomic with the booking completion.
        consume_delivery_pin(db, walk_credential)

        booking.walk_early_finish_reason = early_reason
        booking.walk_early_finish_note = early_note

    booking.status = BookingStatus.COMPLETED
    booking.finished_at = finished_at

    profile = (
        db.query(WalkerProfile)
        .filter(
            WalkerProfile.user_id == provider.id
        )
        .with_for_update()
        .first()
    )

    if profile:
        profile.total_walks += 1

    # Stage the existing escrow deadline inside the
    # same transaction as booking completion and PIN use.
    # No payment release is performed here.

    start_escrow_window(
        db,
        booking.id,
        commit=False,
    )

    db.commit()
    db.refresh(booking)

    try:
        # Informational only: payment origin never authorizes release.
        notification_payment = (
            db.query(Payment)
            .filter(Payment.booking_id == booking.id)
            .limit(2)
            .all()
        )

        payment_for_notice = (
            notification_payment[0]
            if len(notification_payment) == 1
            else None
        )

        payment_origin = getattr(
            payment_for_notice, "financial_origin", None
        )

        payment_origin = getattr(
            payment_origin, "value", payment_origin
        )

        payment_approved = (
            payment_for_notice is not None
            and payment_for_notice.status == PaymentStatus.APPROVED
        )

        notification_title = (
            "Traslado completado"
            if is_transport
            else "Servicio completado"
        )

        notification_body = (
            "El prestador informo la entrega de tu mascota "
            "en el destino. Confirma la recepcion."
            if is_transport
            else "El prestador informo que el paseo ha finalizado."
        )

        if payment_origin == "TEST":
            notification_title = (
                "Traslado de prueba completado"
                if is_transport
                else "Paseo de prueba completado"
            )
            notification_body += (
                " No se liberaran fondos reales."
            )

        elif payment_origin == "UNVERIFIED":
            notification_body += (
                " El pago requiere revision antes de "
                "cualquier liberacion de fondos."
            )

        elif payment_origin == "REAL" and payment_approved:
            if not is_transport:
                notification_body += (
                    " Confirma la recepcion."
                )

            notification_body += (
                " La liberacion del pago esta sujeta "
                "a las condiciones de seguridad."
            )

        else:
            notification_body += (
                " Consulta los detalles de la reserva."
            )

        if (
            not is_transport
            and booking.walk_early_finish_reason is not None
        ):
            notification_title = "Paseo finalizado anticipadamente"

            notification_body = (
                "El prestador informo una finalizacion anticipada. "
                "Consulta el motivo y confirma la recepcion "
                "de tu mascota cuando corresponda. "
                "El resultado financiero requiere revision."
            )

            if payment_origin == "TEST":
                notification_title = (
                    "Paseo de prueba finalizado anticipadamente"
                )
                notification_body += (
                    " No se liberaran fondos reales."
                )

        push.send_to_user(
            db,
            booking.owner_id,
            notification_title,
            notification_body,
            {
                "type": "booking_finished",
                "booking_id": booking.id,
            },
        )

    except Exception as e:
        print(
            "[push] Error notificando finalizacion:",
            type(e).__name__,
        )

    return booking


def cancel_booking(
    db: Session,
    user: User,
    booking_id: int,
    reason: str | None,
) -> Booking:
    from app.services.transport_delivery import (
        invalidate_delivery_pin,
    )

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

    is_owner = booking.owner_id == user.id
    is_provider = booking.provider_id == user.id

    if not (
        is_owner
        or is_provider
        or user.role == UserRole.ADMIN
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permiso para cancelar esta reserva",
        )

    validate_status_transition(
        booking.status,
        BookingStatus.CANCELLED,
    )

    if booking.service_type in (ServiceType.TRANSPORT, ServiceType.WALK):
        invalidate_delivery_pin(
            db,
            booking.id,
        )

    booking.status = BookingStatus.CANCELLED
    booking.cancelled_at = _now()
    booking.cancel_reason = reason
    booking.cancelled_by_id = user.id

    db.commit()
    db.refresh(booking)

    return booking


WALK_MAX_RADIUS_KM = 6


def notify_nearby_providers_new_booking(db: Session, booking: Booking, pets: list) -> None:
    from sqlalchemy import bindparam
    from sqlalchemy.orm import joinedload

    # Refresh persisted booking and pet conditions after creation.
    booking = (
        db.query(Booking)
        .options(
            joinedload(Booking.booking_pets)
            .joinedload(BookingPet.pet)
        )
        .filter(Booking.id == booking.id)
        .populate_existing()
        .one_or_none()
    )

    if booking is None or booking.service_type not in (
        ServiceType.WALK, ServiceType.TRANSPORT
    ):
        return

    is_transport = booking.service_type == ServiceType.TRANSPORT
    associations = list(booking.booking_pets)

    if (
        not associations
        or len({a.pet_id for a in associations}) != len(associations)
    ):
        return

    pets = [a.pet for a in associations]

    for pet in pets:
        if (
            pet is None
            or pet.owner_id != booking.owner_id
            or pet.species not in ("dog", "cat")
            or type(pet.has_special_needs) is not bool
        ):
            return

        if pet.has_special_needs and not (pet.notes or "").strip():
            return

        if pet.species == "dog" and type(pet.is_ppp) is not bool:
            return

        if pet.species == "cat" and (
            not is_transport
            or (pet.is_ppp is not None and pet.is_ppp is not False)
        ):
            return

    sql = text(
        """
        SELECT wp.user_id
        FROM walker_profiles wp
        JOIN users u ON u.id = wp.user_id
        WHERE wp.is_online = true
          AND u.is_active = true
          AND u.role = :provider_role
          AND EXISTS (
              SELECT 1 FROM bookings requested_b
              WHERE requested_b.id = :booking_id
                AND requested_b.status = :requested_status
                AND requested_b.provider_id IS NULL
          )
          AND u.profile_review_status = 'clear'
          AND u.service_type = :provider_service_type
          AND NOT EXISTS (
              SELECT 1
              FROM bookings active_b
              WHERE active_b.provider_id = wp.user_id
                AND (
                    active_b.status = :in_progress_status
                    OR (
                        :is_transport = false
                        AND active_b.status = :accepted_status
                    )
                )
          )
          AND (:has_cats = false OR wp.accepts_cats = true)
          AND (:has_ppp = false OR wp.accepts_ppp = true)
          AND (:has_special_needs = false OR wp.accepts_special_needs = true)
          AND (
              :is_transport = true
              OR (
                  wp.current_location IS NOT NULL
                  AND wp.search_radius_km > 0
                  AND ST_DWithin(
                      wp.current_location,
                      (SELECT pickup_location FROM bookings WHERE id = :booking_id),
                      LEAST(wp.search_radius_km, :walk_max_radius_km) * 1000
                  )
              )
          )
        """
    ).bindparams(
        bindparam("provider_role", type_=User.__table__.c.role.type),
        bindparam("requested_status", type_=Booking.__table__.c.status.type),
        bindparam("accepted_status", type_=Booking.__table__.c.status.type),
        bindparam("in_progress_status", type_=Booking.__table__.c.status.type),
    )
    # Conservar las restricciones declaradas al crear la reserva.
    # Los datos actuales de las mascotas siguen siendo obligatorios.
    snapshots = tuple(
        association.conditions_snapshot
        for association in booking.booking_pets
        if isinstance(association.conditions_snapshot, dict)
    )

    rows = db.execute(
        sql,
        {
            "booking_id": booking.id,
            "is_transport": is_transport,
            "provider_service_type": "transport" if is_transport else "walk",
            "provider_role": UserRole.WALKER,
            "requested_status": BookingStatus.REQUESTED,
            "accepted_status": BookingStatus.ACCEPTED,
            "in_progress_status": BookingStatus.IN_PROGRESS,
            "has_cats": (
                any(p.species == "cat" for p in pets)
                or any(s.get("species") == "cat" for s in snapshots)
            ),
            "has_ppp": (
                any(p.species == "dog" and p.is_ppp is True for p in pets)
                or any(
                    s.get("species") == "dog" and s.get("is_ppp") is True
                    for s in snapshots
                )
            ),
            "has_special_needs": (
                any(p.has_special_needs is True for p in pets)
                or any(s.get("has_special_needs") is True for s in snapshots)
            ),
            "walk_max_radius_km": WALK_MAX_RADIUS_KM,
        },
    ).all()
    candidate_ids = sorted({r.user_id for r in rows})

    if candidate_ids:
        profiles = (
            db.query(WalkerProfile)
            .join(User, User.id == WalkerProfile.user_id)
            .filter(
                WalkerProfile.user_id.in_(candidate_ids),
                WalkerProfile.is_online.is_(True),
                User.role == UserRole.WALKER,
                User.is_active.is_(True),
                User.profile_review_status == "clear",
                User.service_type == ("transport" if is_transport else "walk"),
            )
            .populate_existing()
            .all()
        )

        candidate_ids = [
            profile.user_id
            for profile in profiles
            if all(
                (
                    not pet.has_special_needs
                    or profile.accepts_special_needs is True
                )
                and (
                    pet.species != "dog"
                    or pet.is_ppp is False
                    or profile.accepts_ppp is True
                )
                and (
                    pet.species != "cat"
                    or profile.accepts_cats is True
                )
                for pet in pets
            )
            and all(
                is_booking_pet_snapshot_compatible(
                    association, profile, booking.service_type
                )
                for association in associations
            )
        ]

    # Solo notificar a prestadores con KYC operativo aprobado.
    # Reutilizar la misma validacion aplicada al aceptar.
    user_ids = []
    if candidate_ids:
        verifications = (
            db.query(WalkerVerification)
            .filter(WalkerVerification.user_id.in_(candidate_ids))
            .order_by(
                WalkerVerification.user_id.asc(),
                WalkerVerification.id.desc(),
            )
            .populate_existing()
            .all()
        )
        verification_by_user = {}

        for verification in verifications:

            # Rows are ordered newest first for each user.
            verification_by_user.setdefault(
                verification.user_id,
                verification,
            )
        required_service = "transport" if is_transport else "walk"

        from app.services.kyc_eligibility import (
            is_provider_operationally_approved,
        )

        eligible_users = (
            db.query(User)
            .filter(
                User.id.in_(candidate_ids),
                User.service_type == required_service,
            )
            .populate_existing()
            .all()
        )

        eligible_by_id = {u.id: u for u in eligible_users}

        user_ids = [
            user_id
            for user_id in candidate_ids
            if is_provider_operationally_approved(
                eligible_by_id.get(user_id),
                verification_by_user.get(user_id),
            )
        ]

    if is_transport and user_ids:

        from app.services.transport_schedule import (
            ScheduleConflict,
        )

        # Use the same advisory schedule criteria as Radar
        # and booking detail. No external routing requests.
        # Acceptance still requires the definitive checks.
        user_ids = [
            user_id
            for user_id in user_ids
            if transport_schedule_conflict(
                db,
                user_id,
                booking,
                verify_road_transfer=False,
            ) == ScheduleConflict.NONE
        ]

    if user_ids:
        title = (
            "Nueva solicitud de traslado"
            if is_transport
            else "Nueva solicitud de paseo"
        )
        body = "Abrí Woffy Go para consultar los detalles."

        push.send_to_users(
            db,
            user_ids,
            title,
            body,
            {"type": "new_booking", "booking_id": booking.id},
        )
