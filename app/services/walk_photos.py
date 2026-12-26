"""Private photographic records for completed or active WALK bookings."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from time import time
from urllib.parse import urlsplit
from uuid import UUID, RFC_4122

from sqlalchemy import (
    Column, DateTime, Integer, MetaData, String, Table,
    func, insert, select,
)

from app.services.walk_care import validate_access


MAX_PHOTOS = 10
MAX_BYTES = 5 * 1024 * 1024
OFFLINE_WINDOW = timedelta(days=7)
URL_TTL = 60

ALLOWED_MIME = {
    "image/jpeg",
    "image/png",
    "image/webp",
}

photos = Table(
    "walk_private_photos",
    MetaData(),
    Column("booking_id", Integer, primary_key=True),
    Column("photo_id", String(36), primary_key=True),
    Column("provider_id", Integer, nullable=True),
    Column("captured_at", DateTime(timezone=True), nullable=False),
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column("source_sha256", String(64), nullable=False),
    Column("source_mime", String(32), nullable=False),
    Column("prepared_sha256", String(64), nullable=False),
    Column("size_bytes", Integer, nullable=False),
    Column("public_id", String(255), nullable=False),
)


class WalkPhotoError(ValueError):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def utc(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise WalkPhotoError(422, "Fecha sin zona horaria valida.")
    return value.astimezone(timezone.utc)


def stored_utc(value):
    if not isinstance(value, datetime):
        raise WalkPhotoError(503, "Registro fotografico invalido.")
    if value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def normalize_photo_id(value):
    try:
        identifier = UUID(str(value))
        if identifier.version != 4 or identifier.variant != RFC_4122:
            raise ValueError()
        return str(identifier)
    except (ValueError, TypeError, AttributeError):
        raise WalkPhotoError(422, "Identificador fotografico invalido.") from None


def status_name(booking):
    value = booking.status
    return str(getattr(value, "name", getattr(value, "value", value))).upper()


def expected_public_id(booking_id, photo_id, digest):
    return f"woffygo/walk-private/{booking_id}/{photo_id}/{digest}"


def prepare_photo(data, mime):
    from app.services.veterinary_media import (
        prepare_image,
        VeterinaryMediaError,
    )
    try:
        prepared, extension = prepare_image(data, mime, "image")
    except VeterinaryMediaError:
        raise WalkPhotoError(422, "Imagen no admitida o danada.") from None

    if extension != "jpg":
        raise WalkPhotoError(503, "Preparacion fotografica invalida.")

    return prepared


def default_uploader(data, **kwargs):
    from app.services import cloudinary_service
    return cloudinary_service.cloudinary.uploader.upload(data, **kwargs)


def default_signer(public_id, extension, **kwargs):
    from app.services import cloudinary_service
    from cloudinary.utils import private_download_url
    return private_download_url(public_id, extension, **kwargs)


def receipt(row):
    return {
        "photo_id": row["photo_id"],
        "captured_at": stored_utc(row["captured_at"]),
        "received_at": stored_utc(row["received_at"]),
    }


def record_photo(
    db,
    booking,
    actor_id,
    role,
    photo_id,
    captured_at,
    data,
    mime,
    *,
    now=None,
    uploader=None,
    preparer=None,
):
    """Caller must lock the booking row and commit or roll back."""
    validate_access(booking, actor_id, role, write=True)

    current = utc(now or datetime.now(timezone.utc))
    captured = utc(captured_at)
    identifier = normalize_photo_id(photo_id)

    if mime not in ALLOWED_MIME:
        raise WalkPhotoError(415, "Formato fotografico no admitido.")

    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
        raise WalkPhotoError(413, "Tamano fotografico invalido.")

    source_digest = sha256(data).hexdigest()

    existing = db.execute(
        select(photos).where(
            photos.c.booking_id == booking.id,
            photos.c.photo_id == identifier,
        )
    ).mappings().first()

    if existing is not None:
        if (
            existing["provider_id"] != actor_id
            or existing["source_sha256"] != source_digest
            or existing["source_mime"] != mime
            or stored_utc(existing["captured_at"]) != captured
        ):
            raise WalkPhotoError(409, "Identificador fotografico en conflicto.")
        return receipt(existing)

    if booking.started_at is None:
        raise WalkPhotoError(409, "El paseo no tiene inicio acreditado.")

    started = utc(booking.started_at)

    if captured < started or captured > current:
        raise WalkPhotoError(422, "Hora de fotografia fuera del paseo.")

    state = status_name(booking)

    if state == "COMPLETED":
        if booking.finished_at is None:
            raise WalkPhotoError(409, "Finalizacion no acreditada.")

        finished = utc(booking.finished_at)

        if finished < started or finished > current or captured > finished:
            raise WalkPhotoError(422, "Hora de fotografia fuera del paseo.")

        if current > finished + OFFLINE_WINDOW:
            raise WalkPhotoError(410, "Plazo de sincronizacion vencido.")

    elif state != "IN_PROGRESS":
        raise WalkPhotoError(409, "Paseo no habilitado.")

    count = db.execute(
        select(func.count()).select_from(photos).where(
            photos.c.booking_id == booking.id
        )
    ).scalar_one()

    if count >= MAX_PHOTOS:
        raise WalkPhotoError(409, "Limite de fotografias alcanzado.")

    prepared = (preparer or prepare_photo)(data, mime)

    if not isinstance(prepared, bytes) or not 0 < len(prepared) <= MAX_BYTES:
        raise WalkPhotoError(422, "Imagen preparada invalida.")

    prepared_digest = sha256(prepared).hexdigest()
    public_id = expected_public_id(
        booking.id, identifier, prepared_digest
    )

    try:
        result = (uploader or default_uploader)(
            prepared,
            public_id=public_id,
            resource_type="image",
            type="authenticated",
            overwrite=False,
            timeout=20,
        )
    except Exception:
        raise WalkPhotoError(503, "Almacenamiento temporalmente no disponible.") from None

    if (
        not isinstance(result, dict)
        or result.get("public_id") != public_id
        or result.get("resource_type") != "image"
        or result.get("type") != "authenticated"
        or result.get("format") != "jpg"
        or result.get("bytes") != len(prepared)
    ):
        raise WalkPhotoError(503, "Almacenamiento privado no acreditado.")

    values = {
        "booking_id": booking.id,
        "photo_id": identifier,
        "provider_id": actor_id,
        "captured_at": captured,
        "received_at": current,
        "source_sha256": source_digest,
        "source_mime": mime,
        "prepared_sha256": prepared_digest,
        "size_bytes": len(prepared),
        "public_id": public_id,
    }

    db.execute(insert(photos).values(**values))
    return receipt(values)


def list_photos(db, booking, actor_id, role):
    validate_access(booking, actor_id, role, write=False)

    rows = db.execute(
        select(photos)
        .where(photos.c.booking_id == booking.id)
        .order_by(photos.c.captured_at, photos.c.photo_id)
    ).mappings().all()

    return [receipt(row) for row in rows]


def temporary_photo_url(
    db, booking, actor_id, role, photo_id, *, signer=None
):
    validate_access(booking, actor_id, role, write=False)

    identifier = normalize_photo_id(photo_id)

    row = db.execute(
        select(photos).where(
            photos.c.booking_id == booking.id,
            photos.c.photo_id == identifier,
        )
    ).mappings().first()

    if row is None:
        raise WalkPhotoError(404, "Fotografia no disponible.")

    expected = expected_public_id(
        booking.id, identifier, row["prepared_sha256"]
    )

    if row["public_id"] != expected:
        raise WalkPhotoError(503, "Identidad fotografica invalida.")

    try:
        url = (signer or default_signer)(
            expected,
            "jpg",
            type="authenticated",
            expires_at=int(time()) + URL_TTL,
        )
        parsed = urlsplit(url)

        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError()
    except Exception:
        raise WalkPhotoError(503, "Acceso temporal no disponible.") from None

    return {"url": url, "expires_in": URL_TTL}