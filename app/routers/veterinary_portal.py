from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_veterinary_user
from app.models.user import User, UserRole
from app.routers.veterinary_partners import (
    PartnerInput,
    CampaignInput,
    partner_values,
    campaign_values,
    clean_media,
)
from app.services.veterinary_media import (
    MAX_BYTES,
    VeterinaryMediaError,
    upload_image,
)


router = APIRouter(
    prefix="/veterinary-portal",
    tags=["veterinary-portal"],
)


class PartnerDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=2, max_length=160)
    description: str | None = Field(default=None, max_length=2000)
    address: str = Field(min_length=5, max_length=350)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    whatsapp_number: str | None = Field(default=None, max_length=40)


class CampaignDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=2, max_length=160)
    promotional_text: str | None = Field(default=None, max_length=500)
    starts_at: datetime
    ends_at: datetime
    radius_km: int = Field(default=10, ge=1, le=15)


PARTNER_FIELDS = (
    "name",
    "description",
    "address",
    "latitude",
    "longitude",
    "whatsapp_number",
)

PARTNER_COLUMNS = (
    "id, name, description, address, latitude, longitude, "
    "whatsapp_number, logo_url, image_url, location_verified, "
    "whatsapp_verified, advertising_authorized, enabled"
)

CAMPAIGN_FIELDS = (
    "title",
    "promotional_text",
    "starts_at",
    "ends_at",
    "radius_km",
)

CAMPAIGN_COLUMNS = (
    "id, partner_id, title, promotional_text, starts_at, "
    "ends_at, radius_km, enabled"
)


@contextmanager
def transaction(db, write=False):
    try:
        yield
        if write:
            db.commit()

    except HTTPException:
        db.rollback()
        raise

    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Operacion no disponible") from None

    except Exception:
        db.rollback()
        raise


def owned_partner_id(db, user, lock=False, required=True):
    if user.role != UserRole.VETERINARY:
        raise HTTPException(403, "Acceso no autorizado")

    suffix = " FOR UPDATE" if lock else ""

    account = db.execute(
        text(
            "SELECT partner_id FROM veterinary_portal_accounts "
            "WHERE user_id = :user_id" + suffix
        ),
        {"user_id": user.id},
    ).mappings().one_or_none()

    if account is None:
        raise HTTPException(403, "Cuenta veterinaria no habilitada")

    partner_id = account["partner_id"]

    if required and partner_id is None:
        raise HTTPException(409, "Completa primero tu veterinaria")

    return partner_id


def get_partner_row(db, partner_id, lock=False):
    suffix = " FOR UPDATE" if lock else ""

    row = db.execute(
        text(
            "SELECT " + PARTNER_COLUMNS +
            " FROM veterinary_partners WHERE id = :partner_id" +
            suffix
        ),
        {"partner_id": partner_id},
    ).mappings().one_or_none()

    if row is None:
        raise HTTPException(404, "Veterinaria no encontrada")

    return dict(row)


def draft_partner_values(payload):
    validated = partner_values(
        PartnerInput(**payload.model_dump())
    )

    return {
        key: validated[key]
        for key in PARTNER_FIELDS
    }


def draft_campaign_values(payload, partner_id):
    validated = campaign_values(
        CampaignInput(
            partner_id=partner_id,
            enabled=False,
            **payload.model_dump(),
        )
    )

    return {
        key: validated[key]
        for key in CAMPAIGN_FIELDS
    }


def profile_review_flags(previous, candidate):
    identity_changed = previous["name"] != candidate["name"]

    location_changed = identity_changed or any(
        previous[key] != candidate[key]
        for key in ("address", "latitude", "longitude")
    )

    whatsapp_changed = (
        identity_changed
        or previous["whatsapp_number"] != candidate["whatsapp_number"]
    )

    return {
        "location_verified": (
            bool(previous["location_verified"])
            and not location_changed
        ),
        "whatsapp_verified": (
            bool(previous["whatsapp_verified"])
            and not whatsapp_changed
        ),
        "advertising_authorized": (
            bool(previous["advertising_authorized"])
            and not identity_changed
        ),
        "enabled": False,
    }


@router.get("/me")
def my_portal(
    user: User = Depends(get_veterinary_user),
    db: Session = Depends(get_db),
):
    with transaction(db):
        partner_id = owned_partner_id(db, user, required=False)

        return {
            "partner": (
                get_partner_row(db, partner_id)
                if partner_id is not None
                else None
            ),
        }


@router.put("/partner")
def save_my_partner(
    payload: PartnerDraft,
    user: User = Depends(get_veterinary_user),
    db: Session = Depends(get_db),
):
    values = draft_partner_values(payload)

    with transaction(db, write=True):
        partner_id = owned_partner_id(
            db, user, lock=True, required=False
        )

        if partner_id is None:
            params = {**values, "actor": user.id}

            row = db.execute(
                text(
                    """
                    INSERT INTO veterinary_partners
                    (
                        name, description, address, latitude, longitude,
                        whatsapp_number, location_verified,
                        whatsapp_verified, advertising_authorized,
                        enabled, created_by, updated_by
                    )
                    VALUES
                    (
                        :name, :description, :address, :latitude,
                        :longitude, :whatsapp_number, FALSE,
                        FALSE, FALSE, FALSE, :actor, :actor
                    )
                    RETURNING
                    """ + PARTNER_COLUMNS
                ),
                params,
            ).mappings().one_or_none()

            if row is None:
                raise HTTPException(503, "No se pudo crear la veterinaria")

            linked = db.execute(
                text("""
                    UPDATE veterinary_portal_accounts
                    SET partner_id = :partner_id
                    WHERE user_id = :user_id
                      AND partner_id IS NULL
                    RETURNING user_id
                """),
                {
                    "partner_id": row["id"],
                    "user_id": user.id,
                },
            ).mappings().one_or_none()

            if linked is None:
                raise HTTPException(409, "Vinculacion no disponible")

            return {"partner": dict(row)}

        previous = get_partner_row(db, partner_id, lock=True)

        if all(previous[key] == values[key] for key in PARTNER_FIELDS):
            return {"partner": previous}

        flags = profile_review_flags(previous, values)

        row = db.execute(
            text(
                """
                UPDATE veterinary_partners
                SET name = :name,
                    description = :description,
                    address = :address,
                    latitude = :latitude,
                    longitude = :longitude,
                    whatsapp_number = :whatsapp_number,
                    location_verified = :location_verified,
                    whatsapp_verified = :whatsapp_verified,
                    advertising_authorized = :advertising_authorized,
                    enabled = FALSE,
                    updated_by = :actor,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = :partner_id
                RETURNING
                """ + PARTNER_COLUMNS
            ),
            {
                **values,
                **flags,
                "partner_id": partner_id,
                "actor": user.id,
            },
        ).mappings().one_or_none()

        if row is None:
            raise HTTPException(404, "Veterinaria no encontrada")

        return {"partner": dict(row)}


@router.get("/campaigns")
def my_campaigns(
    after_id: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    user: User = Depends(get_veterinary_user),
    db: Session = Depends(get_db),
):
    with transaction(db):
        partner_id = owned_partner_id(db, user)

        rows = db.execute(
            text(
                "SELECT " + CAMPAIGN_COLUMNS +
                """
                FROM veterinary_campaigns
                WHERE partner_id = :partner_id
                  AND id > :after_id
                ORDER BY id
                LIMIT :limit
                """
            ),
            {
                "partner_id": partner_id,
                "after_id": after_id,
                "limit": limit,
            },
        ).mappings().all()

        return [dict(row) for row in rows]


@router.post("/campaigns")
def create_my_campaign(
    payload: CampaignDraft,
    user: User = Depends(get_veterinary_user),
    db: Session = Depends(get_db),
):
    with transaction(db, write=True):
        partner_id = owned_partner_id(db, user, lock=True)

        values = draft_campaign_values(payload, partner_id)

        row = db.execute(
            text(
                """
                INSERT INTO veterinary_campaigns
                (
                    partner_id, title, promotional_text,
                    starts_at, ends_at, radius_km, enabled,
                    created_by, updated_by
                )
                VALUES
                (
                    :partner_id, :title, :promotional_text,
                    :starts_at, :ends_at, :radius_km, FALSE,
                    :actor, :actor
                )
                RETURNING
                """ + CAMPAIGN_COLUMNS
            ),
            {
                **values,
                "partner_id": partner_id,
                "actor": user.id,
            },
        ).mappings().one_or_none()

        if row is None:
            raise HTTPException(503, "No se pudo guardar la campana")

        return dict(row)


@router.put("/campaigns/{campaign_id}")
def update_my_campaign(
    campaign_id: int,
    payload: CampaignDraft,
    user: User = Depends(get_veterinary_user),
    db: Session = Depends(get_db),
):
    with transaction(db, write=True):
        partner_id = owned_partner_id(db, user, lock=True)

        values = draft_campaign_values(payload, partner_id)

        previous = db.execute(
            text(
                "SELECT " + CAMPAIGN_COLUMNS +
                """
                FROM veterinary_campaigns
                WHERE id = :campaign_id
                  AND partner_id = :partner_id
                FOR UPDATE
                """
            ),
            {
                "campaign_id": campaign_id,
                "partner_id": partner_id,
            },
        ).mappings().one_or_none()

        if previous is None:
            raise HTTPException(404, "Campana no encontrada")

        if all(previous[key] == values[key] for key in CAMPAIGN_FIELDS):
            return dict(previous)

        row = db.execute(
            text(
                """
                UPDATE veterinary_campaigns
                SET title = :title,
                    promotional_text = :promotional_text,
                    starts_at = :starts_at,
                    ends_at = :ends_at,
                    radius_km = :radius_km,
                    enabled = FALSE,
                    updated_by = :actor,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = :campaign_id
                  AND partner_id = :partner_id
                RETURNING
                """ + CAMPAIGN_COLUMNS
            ),
            {
                **values,
                "campaign_id": campaign_id,
                "partner_id": partner_id,
                "actor": user.id,
            },
        ).mappings().one_or_none()

        if row is None:
            raise HTTPException(404, "Campana no encontrada")

        return dict(row)


@router.get("/statistics")
def my_statistics(
    days: int = Query(30, ge=1, le=90),
    after_id: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=100),
    user: User = Depends(get_veterinary_user),
    db: Session = Depends(get_db),
):
    with transaction(db):
        partner_id = owned_partner_id(db, user)

        rows = db.execute(
            text("""
                SELECT
                    c.id AS campaign_id,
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
                LEFT JOIN veterinary_ad_events e
                    ON e.campaign_id = c.id
                    AND e.event_day >=
                        (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date
                        - (:days - 1)
                WHERE c.partner_id = :partner_id
                  AND c.id > :after_id
                GROUP BY c.id, c.title
                ORDER BY c.id
                LIMIT :limit
            """),
            {
                "partner_id": partner_id,
                "days": days,
                "after_id": after_id,
                "limit": limit,
            },
        ).mappings().all()

        return {
            "days": days,
            "metrics": [dict(row) for row in rows],
        }


@router.post("/media/{kind}")
def upload_my_media(
    kind: Literal["logo", "image"],
    photo: UploadFile = File(...),
    user: User = Depends(get_veterinary_user),
    db: Session = Depends(get_db),
):
    try:
        columns = {"logo": "logo_url", "image": "image_url"}

        if kind not in columns:
            raise HTTPException(422, "Tipo de imagen no valido")

        content_type = (
            photo.content_type or ""
        ).lower().split(";")[0].strip()

        if content_type not in (
            "image/jpeg", "image/png", "image/webp"
        ):
            raise HTTPException(415, "Formato no admitido")

        with transaction(db, write=True):
            partner_id = owned_partner_id(db, user, lock=True)
            get_partner_row(db, partner_id, lock=True)

            data = photo.file.read(MAX_BYTES + 1)

            if len(data) > MAX_BYTES:
                raise HTTPException(413, "La imagen supera los 5 MB")

            try:
                url = clean_media(
                    upload_image(data, content_type, kind)
                )

                if not url:
                    raise HTTPException(502, "Imagen no disponible")

            except HTTPException:
                raise

            except VeterinaryMediaError:
                raise HTTPException(
                    422, "La imagen no cumple los requisitos"
                ) from None

            except Exception:
                raise HTTPException(
                    502, "No se pudo almacenar la imagen"
                ) from None

            column = columns[kind]

            row = db.execute(
                text(
                    "UPDATE veterinary_partners "
                    f"SET {column} = :url, "
                    "enabled = FALSE, updated_by = :actor, "
                    "updated_at = CURRENT_TIMESTAMP "
                    "WHERE id = :partner_id RETURNING " +
                    PARTNER_COLUMNS
                ),
                {
                    "url": url,
                    "partner_id": partner_id,
                    "actor": user.id,
                },
            ).mappings().one_or_none()

            if row is None:
                raise HTTPException(404, "Veterinaria no encontrada")

            return {"url": url, "partner": dict(row)}

    finally:
        photo.file.close()