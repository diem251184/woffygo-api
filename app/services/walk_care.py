from datetime import datetime, timedelta, timezone
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Session


EVENT_KINDS = frozenset({"WATER", "PEE", "POOP", "REST"})
MAX_CARE_EVENTS = 512
OFFLINE_SYNC_DAYS = 7

metadata = sa.MetaData()

events = sa.Table(
    "walk_care_events",
    metadata,
    sa.Column("booking_id", sa.Integer(), primary_key=True),
    sa.Column("event_id", sa.String(36), primary_key=True),
    sa.Column("provider_id", sa.Integer(), nullable=True),
    sa.Column("kind", sa.String(16), nullable=False),
    sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint(
        "kind IN ('WATER','PEE','POOP','REST')",
        name="ck_walk_care_kind",
    ),
    sa.CheckConstraint(
        "received_at >= occurred_at",
        name="ck_walk_care_chronology",
    ),
)

sa.Index(
    "ix_walk_care_booking_occurred",
    events.c.booking_id,
    events.c.occurred_at,
)


class WalkCareError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def enum_value(value):
    return getattr(value, "value", value)


def require_aware(value):
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise WalkCareError(422, "Fecha sin zona horaria valida")

    return value.astimezone(timezone.utc)


def stored_utc(value):
    # SQLite isolated tests return naive stored UTC timestamps.
    # The deployed PostgreSQL columns are timestamp with time zone.
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)

    return value.astimezone(timezone.utc)


def validate_access(booking, actor_id, role, *, write=False):
    if booking is None or enum_value(booking.service_type) != "WALK":
        raise WalkCareError(404, "Paseo no disponible")

    role = enum_value(role)

    provider = role == "walker" and booking.provider_id == actor_id
    owner = role == "owner" and booking.owner_id == actor_id

    if not provider and not owner:
        raise WalkCareError(404, "Paseo no disponible")

    if write and not provider:
        raise WalkCareError(403, "Solo el paseador asignado puede registrar")

    status = enum_value(booking.status)

    if status not in ("IN_PROGRESS", "COMPLETED"):
        raise WalkCareError(409, "Estado del paseo no habilitado")

    if owner and status != "COMPLETED":
        raise WalkCareError(409, "Resumen disponible al finalizar el paseo")

    return status


def normalize_event_id(value):
    try:
        parsed = UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise WalkCareError(422, "Identificador de registro invalido")

    if parsed.version != 4:
        raise WalkCareError(422, "Identificador de registro invalido")

    return str(parsed)


def public_event(row):
    return {
        "event_id": row["event_id"],
        "kind": row["kind"],
        "occurred_at": stored_utc(row["occurred_at"]),
        "received_at": stored_utc(row["received_at"]),
    }


def list_care_events(db: Session, booking, actor_id, role):
    validate_access(booking, actor_id, role)

    rows = db.execute(
        sa.select(events)
        .where(events.c.booking_id == booking.id)
        .order_by(events.c.occurred_at, events.c.event_id)
    ).mappings().all()

    return [public_event(row) for row in rows]


def record_care_event(
    db: Session,
    booking,
    actor_id,
    role,
    event_id,
    kind,
    occurred_at,
    *,
    now=None,
):
    """Caller must lock the authoritative booking row before writing.

    No commit here: the application endpoint owns the transaction.
    """

    status = validate_access(
        booking, actor_id, role, write=True
    )

    key = normalize_event_id(event_id)

    if type(kind) is not str or kind not in EVENT_KINDS:
        raise WalkCareError(422, "Tipo de registro invalido")

    occurred = require_aware(occurred_at)
    received = require_aware(now or datetime.now(timezone.utc))

    started = require_aware(booking.started_at)

    if started > received:
        raise WalkCareError(409, "Inicio del paseo inconsistente")

    if occurred < started or occurred > received:
        raise WalkCareError(422, "Registro fuera del periodo del paseo")

    finished = None

    if status == "COMPLETED":
        finished = require_aware(booking.finished_at)

        if finished < started or finished > received:
            raise WalkCareError(409, "Finalizacion inconsistente")

        if occurred > finished:
            raise WalkCareError(422, "Registro posterior al paseo")

    prior = db.execute(
        sa.select(events).where(
            events.c.booking_id == booking.id,
            events.c.event_id == key,
        )
    ).mappings().one_or_none()

    if prior is not None:
        if (
            prior["provider_id"] != actor_id
            or prior["kind"] != kind
            or stored_utc(prior["occurred_at"]) != occurred
        ):
            raise WalkCareError(409, "Identificador de registro en conflicto")

        return public_event(prior)

    if (
        finished is not None
        and received > finished + timedelta(days=OFFLINE_SYNC_DAYS)
    ):
        raise WalkCareError(409, "Plazo de sincronizacion finalizado")

    count = db.execute(
        sa.select(sa.func.count()).select_from(events)
        .where(events.c.booking_id == booking.id)
    ).scalar_one()

    if count >= MAX_CARE_EVENTS:
        raise WalkCareError(409, "Limite de registros del paseo alcanzado")

    db.execute(
        sa.insert(events).values(
            booking_id=booking.id,
            event_id=key,
            provider_id=actor_id,
            kind=kind,
            occurred_at=occurred,
            received_at=received,
        )
    )

    return {
        "event_id": key,
        "kind": kind,
        "occurred_at": occurred,
        "received_at": received,
    }