import math
import re

from datetime import datetime
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_role
from app.models.user import User, UserRole


router = APIRouter(
    prefix="/veterinary-partners",
    tags=["veterinary-partners"],
)

admin_dependency = require_role(UserRole.ADMIN)
owner_dependency = require_role(UserRole.OWNER)


class PartnerInput(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    description: str | None = Field(default=None, max_length=2000)
    address: str = Field(min_length=5, max_length=350)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    whatsapp_number: str | None = Field(default=None, max_length=40)
    logo_url: str | None = Field(default=None, max_length=1000)
    image_url: str | None = Field(default=None, max_length=1000)
    location_verified: bool = False
    whatsapp_verified: bool = False
    advertising_authorized: bool = False
    enabled: bool = False


class CampaignInput(BaseModel):
    partner_id: int = Field(gt=0)
    title: str = Field(min_length=2, max_length=160)
    promotional_text: str | None = Field(default=None, max_length=500)
    starts_at: datetime
    ends_at: datetime
    radius_km: int = Field(default=60, ge=1, le=200)
    enabled: bool = False


class AdvertisementRequest(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    query: str = Field(default="", max_length=100)
    limit: int = Field(default=5, ge=1, le=12)


def ensure_role(user, role):
    if user.role != role:
        raise HTTPException(403, "Acceso no autorizado")


def as_dict(payload):
    if hasattr(payload, "model_dump"):
        return payload.model_dump()
    return payload.dict()


def valid_location(lat, lon):
    return (
        math.isfinite(lat)
        and math.isfinite(lon)
        and not (lat == 0 and lon == 0)
    )


def clean_media(value):
    if not value:
        return None

    try:
        value = value.strip()
        url = urlsplit(value)

        if (
            url.scheme != "https"
            or url.hostname != "res.cloudinary.com"
            or url.port not in (None, 443)
            or url.username
            or url.password
            or url.fragment
            or url.query
            or "/image/upload/" not in url.path
        ):
            raise ValueError

        return value

    except ValueError:
        raise HTTPException(422, "Imagen comercial no valida") from None


def partner_values(payload):
    values = as_dict(payload)

    values["name"] = payload.name.strip()
    values["address"] = payload.address.strip()

    if not values["name"] or not values["address"]:
        raise HTTPException(422, "Nombre y domicilio requeridos")

    if not valid_location(payload.latitude, payload.longitude):
        raise HTTPException(422, "Ubicacion no valida")

    number = payload.whatsapp_number

    if number:
        number = re.sub(r"[\s()-]", "", number)

        if not re.fullmatch(r"\+54(?:9)?[0-9]{10}", number):
            raise HTTPException(422, "WhatsApp argentino no valido")

    values["whatsapp_number"] = number
    values["logo_url"] = clean_media(payload.logo_url)
    values["image_url"] = clean_media(payload.image_url)

    if payload.whatsapp_verified and not number:
        raise HTTPException(422, "WhatsApp requerido")

    if payload.enabled and not (
        payload.location_verified
        and payload.whatsapp_verified
        and payload.advertising_authorized
        and number
    ):
        raise HTTPException(
            422,
            "La veterinaria requiere todas las verificaciones",
        )

    return values


def campaign_values(payload):
    if (
        payload.starts_at.utcoffset() is None
        or payload.ends_at.utcoffset() is None
        or payload.ends_at <= payload.starts_at
    ):
        raise HTTPException(422, "Vigencia de campana no valida")

    values = as_dict(payload)
    values["title"] = payload.title.strip()

    if not values["title"]:
        raise HTTPException(422, "Titulo requerido")

    return values


def save_record(db, table, values, actor, record_id=None):
    if table not in ("veterinary_partners", "veterinary_campaigns"):
        raise RuntimeError("Invalid table")

    values = dict(values)
    values["updated_by"] = actor
    fields = list(values.keys())

    if record_id is None:
        fields.append("created_by")
        values["created_by"] = actor

        columns = ", ".join(fields)
        bindings = ", ".join(":" + key for key in fields)

        sql = (
            f"INSERT INTO {table} ({columns}) "
            f"VALUES ({bindings}) RETURNING *"
        )

    else:
        assignments = ", ".join(
            f"{key} = :{key}" for key in fields
        )

        values["record_id"] = record_id

        condition = "id = :record_id"

        if table == "veterinary_campaigns":
            condition += " AND partner_id = :partner_id"

        sql = (
            f"UPDATE {table} SET {assignments}, "
            f"updated_at = CURRENT_TIMESTAMP "
            f"WHERE {condition} RETURNING *"
        )

    try:
        row = db.execute(text(sql), values).mappings().one_or_none()

        if row is None:
            db.rollback()
            raise HTTPException(404, "Registro no encontrado")

        result = dict(row)
        db.commit()
        return result

    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Operacion no disponible") from None


def ensure_campaign_partner(db, payload):
    try:
        partner = db.execute(
            text("""
                SELECT enabled
                FROM veterinary_partners
                WHERE id = :id
                FOR SHARE
            """),
            {"id": payload.partner_id},
        ).first()

        if partner is None:
            raise HTTPException(404, "Veterinaria no encontrada")

        if payload.enabled and not partner.enabled:
            raise HTTPException(
                409,
                "La veterinaria debe estar habilitada",
            )

    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Operacion no disponible") from None


@router.get("/admin/partners")
def admin_partners(
    after_id: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    user: User = Depends(admin_dependency),
    db: Session = Depends(get_db),
):
    ensure_role(user, UserRole.ADMIN)

    try:
        rows = db.execute(
            text("""
                SELECT *
                FROM veterinary_partners
                WHERE id > :after_id
                ORDER BY id
                LIMIT :limit
            """),
            {"after_id": after_id, "limit": limit},
        ).mappings().all()

        return [review_projection(row) for row in rows]

    except SQLAlchemyError:
        raise HTTPException(503, "Consulta no disponible") from None


@router.post("/admin/partners")
def create_partner(
    payload: PartnerInput,
    user: User = Depends(admin_dependency),
    db: Session = Depends(get_db),
):
    ensure_role(user, UserRole.ADMIN)
    raise HTTPException(403, "El contenido debe ser gestionado por la veterinaria")


@router.put("/admin/partners/{partner_id}")
def update_partner(
    partner_id: int,
    payload: PartnerInput,
    user: User = Depends(admin_dependency),
    db: Session = Depends(get_db),
):
    ensure_role(user, UserRole.ADMIN)
    raise HTTPException(403, "El contenido debe ser gestionado por la veterinaria")


@router.get("/admin/campaigns")
def admin_campaigns(
    after_id: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    user: User = Depends(admin_dependency),
    db: Session = Depends(get_db),
):
    ensure_role(user, UserRole.ADMIN)

    try:
        rows = db.execute(
            text("""
                SELECT *
                FROM veterinary_campaigns
                WHERE id > :after_id
                ORDER BY id
                LIMIT :limit
            """),
            {"after_id": after_id, "limit": limit},
        ).mappings().all()

        return [review_projection(row) for row in rows]

    except SQLAlchemyError:
        raise HTTPException(503, "Consulta no disponible") from None


@router.post("/admin/campaigns")
def create_campaign(
    payload: CampaignInput,
    user: User = Depends(admin_dependency),
    db: Session = Depends(get_db),
):
    ensure_role(user, UserRole.ADMIN)
    raise HTTPException(403, "El contenido debe ser gestionado por la veterinaria")


@router.put("/admin/campaigns/{campaign_id}")
def update_campaign(
    campaign_id: int,
    payload: CampaignInput,
    user: User = Depends(admin_dependency),
    db: Session = Depends(get_db),
):
    ensure_role(user, UserRole.ADMIN)
    raise HTTPException(403, "El contenido debe ser gestionado por la veterinaria")


@router.post("/advertisements")
def advertisements(
    payload: AdvertisementRequest,
    response: Response,
    user: User = Depends(owner_dependency),
    db: Session = Depends(get_db),
):
    ensure_role(user, UserRole.OWNER)

    response.headers["Cache-Control"] = "no-store, private"

    if not valid_location(payload.latitude, payload.longitude):
        raise HTTPException(422, "Ubicacion no valida")

    try:
        rows = db.execute(
            text("""
                WITH center_point AS (
                    SELECT
                        ST_SetSRID(
                            ST_MakePoint(:lon, :lat), 4326
                        )::geography AS location
                ),
                candidates AS (
                    SELECT
                        p.id,
                        p.name,
                        p.description,
                        p.address,
                        p.latitude,
                        p.longitude,
                        p.whatsapp_number,
                        p.logo_url,
                        p.image_url,
                        c.id AS campaign_id,
                        c.title,
                        c.promotional_text,
                        TRUE AS advertising,
                        'woffygo_partner' AS source,
                        ST_Distance(
                            ST_SetSRID(
                                ST_MakePoint(
                                    p.longitude,
                                    p.latitude
                                ), 4326
                            )::geography,
                            center_point.location
                        ) / 1000 AS distance_km,
                        ROW_NUMBER() OVER (
                            PARTITION BY p.id
                            ORDER BY c.starts_at DESC, c.id DESC
                        ) AS position
                    FROM veterinary_partners p
                    JOIN veterinary_campaigns c
                        ON c.partner_id = p.id
                    CROSS JOIN center_point
                    WHERE
                        p.enabled
                        AND p.location_verified
                        AND p.whatsapp_verified
                        AND p.advertising_authorized
                        AND p.whatsapp_number IS NOT NULL
                        AND c.enabled
                        AND c.starts_at <= CURRENT_TIMESTAMP
                        AND c.ends_at > CURRENT_TIMESTAMP
                        AND (
                            :query = ''
                            OR strpos(
                                lower(p.name),
                                lower(:query)
                            ) > 0
                        )
                        AND ST_DWithin(
                            ST_SetSRID(
                                ST_MakePoint(
                                    p.longitude,
                                    p.latitude
                                ), 4326
                            )::geography,
                            center_point.location,
                            LEAST(c.radius_km, 15) * 1000
                        )
                )
                SELECT *
                FROM candidates
                WHERE position = 1
                    AND distance_km <= 15
                    AND (
                        distance_km <= 10
                        OR (
                            SELECT COUNT(*)
                            FROM candidates nearby
                            WHERE nearby.position = 1
                                AND nearby.distance_km <= 10
                        ) < 2
                    )
                ORDER BY distance_km, id
                LIMIT :limit
            """),
            {
                "lat": round(payload.latitude, 2),
                "lon": round(payload.longitude, 2),
                "query": payload.query.strip(),
                "limit": payload.limit,
            },
        ).mappings().all()

        result = [dict(row) for row in rows]
        record_deliveries(db, user.id, result)
        return {"advertisements": result}

    except SQLAlchemyError:
        raise HTTPException(
            503,
            "Publicidad temporalmente no disponible",
        ) from None


from typing import Literal


def record_deliveries(db: Session, user_id: int, advertisements):
    if not advertisements:
        return

    try:
        db.execute(
            text("""
                INSERT INTO veterinary_ad_events
                    (campaign_id, user_id, event_day, event_type)
                VALUES
                    (:campaign_id, :user_id,
                     (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date,
                     'delivery')
                ON CONFLICT DO NOTHING
            """),
            [
                {
                    "campaign_id": ad["campaign_id"],
                    "user_id": user_id,
                }
                for ad in advertisements
            ],
        )

        db.commit()

    except SQLAlchemyError:
        db.rollback()


class VeterinaryInteraction(BaseModel):
    campaign_id: int = Field(gt=0)
    event_type: Literal["whatsapp_click", "transport_click"]


@router.post("/events")
def register_interaction(
    payload: VeterinaryInteraction,
    user: User = Depends(owner_dependency),
    db: Session = Depends(get_db),
):
    ensure_role(user, UserRole.OWNER)

    try:
        recorded = db.execute(
            text("""
                INSERT INTO veterinary_ad_events
                    (campaign_id, user_id, event_day, event_type)
                SELECT
                    c.id,
                    :user_id,
                    (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date,
                    :event_type
                FROM veterinary_campaigns c
                JOIN veterinary_partners p ON p.id = c.partner_id
                WHERE
                    c.id = :campaign_id
                    AND c.enabled
                    AND c.starts_at <= CURRENT_TIMESTAMP
                    AND c.ends_at > CURRENT_TIMESTAMP
                    AND p.enabled
                    AND p.location_verified
                    AND p.whatsapp_verified
                    AND p.advertising_authorized
                    AND EXISTS (
                        SELECT 1
                        FROM veterinary_ad_events delivered
                        WHERE delivered.campaign_id = c.id
                        AND delivered.user_id = :user_id
                        AND delivered.event_type = 'delivery'
                        AND delivered.created_at >=
                            CURRENT_TIMESTAMP - INTERVAL '24 hours'
                    )
                ON CONFLICT DO NOTHING
                RETURNING campaign_id
            """),
            {
                "campaign_id": payload.campaign_id,
                "user_id": user.id,
                "event_type": payload.event_type,
            },
        ).scalar_one_or_none()

        db.commit()

        return {"recorded": recorded is not None}

    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Estadistica no disponible") from None


@router.get("/admin/statistics")
def admin_statistics(
    days: int = Query(30, ge=1, le=90),
    after_id: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=100),
    user: User = Depends(admin_dependency),
    db: Session = Depends(get_db),
):
    ensure_role(user, UserRole.ADMIN)

    try:
        rows = db.execute(
            text("""
                SELECT
                    c.id AS campaign_id,
                    p.name AS veterinary_name,
                    c.title,
                    COUNT(e.event_type) FILTER (
                        WHERE e.event_type = 'delivery'
                    ) AS deliveries,
                    COUNT(e.event_type) FILTER (
                        WHERE e.event_type = 'whatsapp_click'
                    ) AS whatsapp_clicks,
                    COUNT(e.event_type) FILTER (
                        WHERE e.event_type = 'transport_click'
                    ) AS transport_clicks
                FROM veterinary_campaigns c
                JOIN veterinary_partners p ON p.id = c.partner_id
                LEFT JOIN veterinary_ad_events e
                    ON e.campaign_id = c.id
                    AND e.event_day >=
                        (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date
                        - (:days - 1)
                WHERE c.id > :after_id
                GROUP BY c.id, p.name, c.title
                ORDER BY c.id
                LIMIT :limit
            """),
            {
                "days": days,
                "after_id": after_id,
                "limit": limit,
            },
        ).mappings().all()

        return {
            "days": days,
            "metrics": [dict(row) for row in rows],
        }

    except SQLAlchemyError:
        raise HTTPException(503, "Estadisticas no disponibles") from None



from fastapi import File, UploadFile
from app.services.veterinary_media import (
    MAX_BYTES,
    VeterinaryMediaError,
    upload_image as upload_veterinary_image,
)


@router.post("/admin/media/{kind}")
def admin_upload_veterinary_media(
    kind: Literal["logo", "image"],
    photo: UploadFile = File(...),
    user: User = Depends(admin_dependency),
):
    try:
        ensure_role(user, UserRole.ADMIN)
        raise HTTPException(403, "La imagen debe ser gestionada por la veterinaria")
    finally:
        photo.file.close()


# CL145: moderacion exclusiva, sin escritura de contenido comercial.
from hashlib import sha256 as _review_sha256
from json import dumps as _review_json
from datetime import timezone as _review_timezone
from pydantic import ConfigDict, StrictBool


class PartnerReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: str = Field(
        min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$"
    )
    location_verified: StrictBool
    whatsapp_verified: StrictBool
    advertising_authorized: StrictBool
    enabled: StrictBool


class CampaignReviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: str = Field(
        min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$"
    )
    expected_partner_revision: str = Field(
        min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$"
    )
    enabled: StrictBool


def review_revision(row):
    encoded = _review_json(
        dict(row),
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")

    return _review_sha256(encoded).hexdigest()


def review_projection(row):
    result = dict(row)
    result["review_revision"] = review_revision(row)
    return result


def review_row(db, table, record_id, lock=False):
    if table not in ("veterinary_partners", "veterinary_campaigns"):
        raise RuntimeError("Invalid review table")

    suffix = " FOR UPDATE" if lock else ""

    row = db.execute(
        text("SELECT * FROM " + table + " WHERE id = :id" + suffix),
        {"id": record_id},
    ).mappings().one_or_none()

    if row is None:
        raise HTTPException(404, "Registro no encontrado")

    return dict(row)


def require_revision(row, expected_revision):
    if review_revision(row) != expected_revision:
        raise HTTPException(
            409,
            "El contenido cambio. Actualiza la revision antes de confirmar.",
        )


@router.patch("/admin/partners/{partner_id}/review")
def admin_review_partner(
    partner_id: int,
    payload: PartnerReviewInput,
    user: User = Depends(admin_dependency),
    db: Session = Depends(get_db),
):
    ensure_role(user, UserRole.ADMIN)

    try:
        row = review_row(
            db, "veterinary_partners", partner_id, lock=True
        )

        require_revision(row, payload.expected_revision)

        flags = {
            "location_verified": payload.location_verified,
            "whatsapp_verified": payload.whatsapp_verified,
            "advertising_authorized": payload.advertising_authorized,
            "enabled": payload.enabled,
        }

        # Al habilitar o acreditar una verificacion nueva, se reutilizan
        # los validadores comerciales existentes.
        # Una suspension no depende de validar nuevamente contenido viejo.
        new_verification = any(
            flags[key] and not row[key]
            for key in (
                "location_verified",
                "whatsapp_verified",
                "advertising_authorized",
            )
        )

        if payload.enabled or new_verification:
            partner_values(
                PartnerInput(
                    name=row["name"],
                    description=row["description"],
                    address=row["address"],
                    latitude=row["latitude"],
                    longitude=row["longitude"],
                    whatsapp_number=row["whatsapp_number"],
                    logo_url=row["logo_url"],
                    image_url=row["image_url"],
                    **flags,
                )
            )

        if all(row[key] == value for key, value in flags.items()):
            result = review_projection(row)
            db.commit()
            return result

        updated = db.execute(
            text("""
                UPDATE veterinary_partners
                SET location_verified = :location_verified,
                    whatsapp_verified = :whatsapp_verified,
                    advertising_authorized = :advertising_authorized,
                    enabled = :enabled,
                    updated_by = :actor,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = :id
                RETURNING *
            """),
            {**flags, "actor": user.id, "id": partner_id},
        ).mappings().one_or_none()

        if updated is None:
            raise HTTPException(404, "Veterinaria no encontrada")

        result = review_projection(updated)
        db.commit()
        return result

    except HTTPException:
        db.rollback()
        raise

    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Revision no disponible") from None

    except Exception:
        db.rollback()
        raise


@router.get("/admin/campaigns/{campaign_id}/review")
def admin_campaign_review_detail(
    campaign_id: int,
    user: User = Depends(admin_dependency),
    db: Session = Depends(get_db),
):
    ensure_role(user, UserRole.ADMIN)

    try:
        campaign = review_row(
            db, "veterinary_campaigns", campaign_id
        )
        partner = review_row(
            db, "veterinary_partners", campaign["partner_id"]
        )

        return {
            "campaign": review_projection(campaign),
            "partner": review_projection(partner),
        }

    except HTTPException:
        db.rollback()
        raise

    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Revision no disponible") from None


@router.patch("/admin/campaigns/{campaign_id}/review")
def admin_review_campaign(
    campaign_id: int,
    payload: CampaignReviewInput,
    user: User = Depends(admin_dependency),
    db: Session = Depends(get_db),
):
    ensure_role(user, UserRole.ADMIN)

    try:
        reference = review_row(
            db, "veterinary_campaigns", campaign_id
        )

        partner_id = reference["partner_id"]

        # Orden de bloqueo: veterinaria, luego campana.
        partner = review_row(
            db, "veterinary_partners", partner_id, lock=True
        )

        campaign = review_row(
            db, "veterinary_campaigns", campaign_id, lock=True
        )

        if campaign["partner_id"] != partner_id:
            raise HTTPException(409, "La vinculacion de la campana cambio")

        require_revision(partner, payload.expected_partner_revision)
        require_revision(campaign, payload.expected_revision)

        if payload.enabled:
            if not (
                partner["enabled"]
                and partner["location_verified"]
                and partner["whatsapp_verified"]
                and partner["advertising_authorized"]
                and partner["whatsapp_number"]
            ):
                raise HTTPException(409, "La veterinaria debe estar habilitada")

            campaign_values(
                CampaignInput(
                    partner_id=partner_id,
                    title=campaign["title"],
                    promotional_text=campaign["promotional_text"],
                    starts_at=campaign["starts_at"],
                    ends_at=campaign["ends_at"],
                    radius_km=campaign["radius_km"],
                    enabled=True,
                )
            )

            if not 1 <= campaign["radius_km"] <= 15:
                raise HTTPException(422, "Radio comercial no permitido")

            if campaign["ends_at"] <= datetime.now(_review_timezone.utc):
                raise HTTPException(409, "La campana ya vencio")

        if campaign["enabled"] == payload.enabled:
            result = review_projection(campaign)
            db.commit()
            return result

        updated = db.execute(
            text("""
                UPDATE veterinary_campaigns
                SET enabled = :enabled,
                    updated_by = :actor,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = :id
                  AND partner_id = :partner_id
                RETURNING *
            """),
            {
                "enabled": payload.enabled,
                "actor": user.id,
                "id": campaign_id,
                "partner_id": partner_id,
            },
        ).mappings().one_or_none()

        if updated is None:
            raise HTTPException(404, "Campana no encontrada")

        result = review_projection(updated)
        db.commit()
        return result

    except HTTPException:
        db.rollback()
        raise

    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Revision no disponible") from None

    except Exception:
        db.rollback()
        raise
