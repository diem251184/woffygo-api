import os

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_role
from app.models.user import User, UserRole
from app.services.transport_veterinary import (
    build_params,
    search_veterinaries,
    VeterinarySearchUnavailable,
)


router = APIRouter(
    prefix="/transport-veterinary",
    tags=["transport-veterinary"],
)

DAILY_GLOBAL_LIMIT = 1200
DAILY_USER_LIMIT = 40
COOLDOWN_SECONDS = 8


class VeterinaryRequest(BaseModel):
    query: str = Field(default="", max_length=100)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


def admit_search(db: Session, user_id: int):
    try:
        bind = db.get_bind()

        if not isinstance(bind, Engine):
            raise HTTPException(503, "Buscador temporalmente no disponible")

        with bind.begin() as quota_db:
            quota_db.execute(text("SET LOCAL lock_timeout = '2s'"))
            quota_db.execute(text("SET LOCAL statement_timeout = '3s'"))

            day = quota_db.execute(
                text(
                    "SELECT (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')::date"
                )
            ).scalar_one()

            admitted = quota_db.execute(
                text("""
                    INSERT INTO veterinary_user_quota
                        (user_id, quota_day, used, next_allowed_at)
                    VALUES
                        (:uid, :day, 1,
                         clock_timestamp() + make_interval(secs => :cooldown))
                    ON CONFLICT (user_id)
                    DO UPDATE SET
                        quota_day = EXCLUDED.quota_day,
                        used = CASE
                            WHEN veterinary_user_quota.quota_day = EXCLUDED.quota_day
                            THEN veterinary_user_quota.used + 1
                            ELSE 1
                        END,
                        next_allowed_at = EXCLUDED.next_allowed_at
                    WHERE
                        veterinary_user_quota.next_allowed_at <= clock_timestamp()
                        AND (
                            veterinary_user_quota.quota_day <> EXCLUDED.quota_day
                            OR veterinary_user_quota.used < :user_limit
                        )
                    RETURNING user_id
                """),
                {
                    "uid": user_id,
                    "day": day,
                    "cooldown": float(COOLDOWN_SECONDS),
                    "user_limit": DAILY_USER_LIMIT,
                },
            ).scalar_one_or_none()

            if admitted is None:
                raise HTTPException(
                    429,
                    "Limite temporal de consultas alcanzado",
                )

            global_admitted = quota_db.execute(
                text("""
                    INSERT INTO veterinary_daily_quota
                        (quota_day, used)
                    VALUES (:day, 1)
                    ON CONFLICT (quota_day)
                    DO UPDATE SET
                        used = veterinary_daily_quota.used + 1
                    WHERE veterinary_daily_quota.used < :global_limit
                    RETURNING used
                """),
                {
                    "day": day,
                    "global_limit": DAILY_GLOBAL_LIMIT,
                },
            ).scalar_one_or_none()

            if global_admitted is None:
                raise HTTPException(
                    429,
                    "Cupo diario de veterinarias alcanzado",
                )

    except SQLAlchemyError:
        raise HTTPException(
            503,
            "Buscador temporalmente no disponible",
        ) from None


@router.post("/search")
def search(
    payload: VeterinaryRequest,
    response: Response,
    current_user: User = Depends(require_role(UserRole.OWNER)),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store, private"

    if current_user.role != UserRole.OWNER:
        raise HTTPException(403, "Acceso no autorizado")

    try:
        build_params(
            payload.query,
            payload.latitude,
            payload.longitude,
        )
    except (ValueError, TypeError):
        raise HTTPException(422, "Busqueda no valida") from None

    if not os.getenv("GEOAPIFY_API_KEY", "").strip():
        raise HTTPException(
            503,
            "Buscador temporalmente no disponible",
        )

    admit_search(db, current_user.id)

    try:
        results = search_veterinaries(
            payload.query,
            payload.latitude,
            payload.longitude,
        )
    except VeterinarySearchUnavailable:
        raise HTTPException(
            503,
            "No se pudo consultar veterinarias. Usa direcciones o el mapa.",
        ) from None

    return {
        "results": results,
        "attribution": "Geoapify | OpenStreetMap contributors",
    }
