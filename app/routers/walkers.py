from decimal import Decimal
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_user, require_role
from app.models.user import User, UserRole
from app.models.walker_profile import WalkerProfile
from app.models.walker_verification import WalkerVerification, WalkerVerificationStatus
from app.services.kyc_eligibility import is_kyc_operationally_approved
from app.schemas.walker import (
    WalkerLocationUpdate,
    WalkerNearbyResult,
    WalkerOnlineToggle,
    WalkerProfileCreate,
    WalkerProfileResponse,
    WalkerProfileUpdate,
)
from app.services.geo import (
    find_nearby_walkers,
    set_walker_online,
    update_walker_location,
)
from app.services.pricing import WALK_HOURLY_RATE


router = APIRouter(prefix="/walkers", tags=["walkers"])


def _get_or_404_profile(db: Session, user: User) -> WalkerProfile:
    profile = db.query(WalkerProfile).filter(WalkerProfile.user_id == user.id).first()
    if profile is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No tenes perfil de paseador. Crealo primero con POST /walkers/profile",
        )
    return profile


@router.post(
    "/profile",
    response_model=WalkerProfileResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_profile(
    payload: WalkerProfileCreate,
    current_user: User = Depends(require_role(UserRole.WALKER)),
    db: Session = Depends(get_db),
) -> WalkerProfile:
    if current_user.service_type == "walk" and payload.search_radius_km > 6:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El radio de cobertura para paseos no puede superar 6 km.",
        )

    if payload.accepts_cats and current_user.service_type != "transport":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Solo los prestadores de Woofy Traslados pueden aceptar gatos.",
        )

    existing = (
        db.query(WalkerProfile).filter(WalkerProfile.user_id == current_user.id).first()
    )
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Ya tenes un perfil de paseador",
        )
    profile = WalkerProfile(
        user_id=current_user.id,
        bio=payload.bio,
        hourly_rate=WALK_HOURLY_RATE,
        accepts_ppp=payload.accepts_ppp,
        accepts_special_needs=payload.accepts_special_needs,
        accepts_cats=payload.accepts_cats,
        search_radius_km=payload.search_radius_km,
    )
    db.add(profile)
    db.commit()
    db.refresh(profile)
    return profile


@router.get("/profile/me", response_model=WalkerProfileResponse)
def get_my_profile(
    current_user: User = Depends(require_role(UserRole.WALKER)),
    db: Session = Depends(get_db),
) -> WalkerProfile:
    return _get_or_404_profile(db, current_user)


@router.patch("/profile/me", response_model=WalkerProfileResponse)
def update_my_profile(
    payload: WalkerProfileUpdate,
    current_user: User = Depends(require_role(UserRole.WALKER)),
    db: Session = Depends(get_db),
) -> WalkerProfile:
    # Serialize preference updates with booking acceptance.
    locked_user = (
        db.query(User)
        .filter(User.id == current_user.id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )

    if (
        locked_user is None
        or not locked_user.is_active
        or locked_user.role != UserRole.WALKER
    ):
        raise HTTPException(
            status_code=403,
            detail="Prestador no habilitado.",
        )

    current_user = locked_user

    for field in ("accepts_ppp", "accepts_cats", "accepts_special_needs"):
        if field in payload.model_fields_set and getattr(payload, field) is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"La preferencia {field} debe ser true o false.",
            )

    if (
        current_user.service_type == "walk"
        and payload.search_radius_km is not None
        and payload.search_radius_km > 6
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="El radio de cobertura para paseos no puede superar 6 km.",
        )

    if payload.accepts_cats is True and current_user.service_type != "transport":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Solo los prestadores de Woofy Traslados pueden aceptar gatos.",
        )

    profile = (
        db.query(WalkerProfile)
        .filter(WalkerProfile.user_id == current_user.id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )

    if profile is None:
        return _get_or_404_profile(db, current_user)
    if payload.bio is not None:
        profile.bio = payload.bio
    if payload.search_radius_km is not None:
        profile.search_radius_km = payload.search_radius_km
    if "accepts_ppp" in payload.model_fields_set:
        profile.accepts_ppp = payload.accepts_ppp
    if "accepts_cats" in payload.model_fields_set:
        profile.accepts_cats = payload.accepts_cats
    if "accepts_special_needs" in payload.model_fields_set:
        profile.accepts_special_needs = payload.accepts_special_needs
    db.commit()
    db.refresh(profile)
    return profile


@router.post("/location", response_model=WalkerProfileResponse)
def update_location(
    payload: WalkerLocationUpdate,
    current_user: User = Depends(require_role(UserRole.WALKER)),
    db: Session = Depends(get_db),
) -> WalkerProfile:
    profile = _get_or_404_profile(db, current_user)
    return update_walker_location(db, profile, payload.latitude, payload.longitude)


@router.post("/online", response_model=WalkerProfileResponse)
def toggle_online(
    payload: WalkerOnlineToggle,
    current_user: User = Depends(require_role(UserRole.WALKER)),
    db: Session = Depends(get_db),
) -> WalkerProfile:
    # Serialize with personal profile review submissions.
    locked_user = (
        db.query(User)
        .filter(User.id == current_user.id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )

    if (
        locked_user is None
        or not locked_user.is_active
        or locked_user.role != UserRole.WALKER
    ):
        raise HTTPException(
            status_code=403,
            detail="Prestador no habilitado.",
        )

    current_user = locked_user

    if payload.is_online:
        from app.services.profile_service_access import (
            ensure_profile_services_enabled,
        )

        ensure_profile_services_enabled(current_user)

    profile = _get_or_404_profile(db, current_user)

    # Bloqueo de seguridad: solo paseadores con KYC aprobado pueden ponerse online
    if payload.is_online:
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
                detail="Tu cuenta no está verificada por un administrador. Completá la verificación de identidad (KYC) para recibir paseos.",
            )

    return set_walker_online(db, profile, payload.is_online)


@router.get("/nearby", response_model=list[WalkerNearbyResult])
def nearby_walkers(
    latitude: float = Query(..., ge=-90, le=90),
    longitude: float = Query(..., ge=-180, le=180),
    radius_km: float = Query(5.0, gt=0, le=50),
    limit: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[dict]:
    return find_nearby_walkers(db, latitude, longitude, radius_km, limit)