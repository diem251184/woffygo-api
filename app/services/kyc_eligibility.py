"""Criterio operativo KYC para prestadores de Woffy Go.

No altera verificaciones ni concede aprobaciones.
"""
from app.core.residential_address import plausible_birth_date
from app.models.walker_verification import (
    WalkerVerificationStatus,
    DocumentStatus,
)


def _birth_date_exclusive_cutoff(today):
    try:
        return today.replace(year=today.year - 121)
    except ValueError:
        return today.replace(year=today.year - 121, day=28)


def is_kyc_operationally_approved(verification, service_type) -> bool:
    if verification is None:
        return False

    if verification.status != WalkerVerificationStatus.APPROVED:
        return False

    if verification.identity_status != DocumentStatus.APPROVED:
        return False

    if service_type == "walk":
        return True

    if service_type == "transport":
        return (
            verification.license_status == DocumentStatus.APPROVED
            and verification.vehicle_status == DocumentStatus.APPROVED
        )

    return False

IDENTITY_DOCUMENT_FIELDS = (
    "dni_front_url", "dni_back_url", "selfie_url",
)

TRANSPORT_DOCUMENT_FIELDS = (
    "license_front_url", "license_back_url",
    "vehicle_photo_url", "vehicle_cedula_url",
    "vehicle_insurance_url",
)


def missing_identity_fields(user):
    from datetime import date

    missing = []

    if user.email_verified_at is None:
        missing.append("email")

    name = (user.full_name or "").strip()
    phone = (user.phone or "").strip()
    dni = (user.dni_number or "").strip()

    if len(name.split()) < 2 or len(name) > 120:
        missing.append("full_name")

    if not 6 <= len(phone) <= 30:
        missing.append("phone")

    if (
        len(dni) not in (7, 8)
        or not dni.isascii()
        or not dni.isdigit()
    ):
        missing.append("dni_number")

    if not (user.address or "").strip():
        missing.append("address")

    if not plausible_birth_date(user.birth_date):
        missing.append("birth_date")

    return missing


def provider_identity_ready(user):
    from app.models.user import UserRole

    return bool(
        user is not None
        and user.role == UserRole.WALKER
        and user.is_active
        and user.profile_review_status == "clear"
        and user.service_type in ("walk", "transport")
        and not missing_identity_fields(user)
    )


def is_provider_operationally_approved(user, verification):
    if not provider_identity_ready(user):
        return False

    if verification is None or verification.user_id != user.id:
        return False

    if not is_kyc_operationally_approved(
        verification, user.service_type
    ):
        return False

    fields = IDENTITY_DOCUMENT_FIELDS

    if user.service_type == "transport":
        fields += TRANSPORT_DOCUMENT_FIELDS

    return all(
        isinstance(getattr(verification, field, None), str)
        and getattr(verification, field).strip()
        for field in fields
    )


def provider_operational_sql():
    from datetime import date
    from sqlalchemy import and_, or_, func, select
    from app.models.user import User, UserRole
    from app.models.walker_verification import WalkerVerification

    def clean(column):
        return func.regexp_replace(
            column, r"^\s+|\s+$", "", "g"
        )

    def present(column):
        return and_(
            column.is_not(None),
            func.length(clean(column)) > 0,
        )

    latest = (
        select(func.max(WalkerVerification.id))
        .where(WalkerVerification.user_id == User.id)
        .correlate(User)
        .scalar_subquery()
    )

    identity_documents = [
        present(getattr(WalkerVerification, field))
        for field in IDENTITY_DOCUMENT_FIELDS
    ]

    transport_documents = [
        present(getattr(WalkerVerification, field))
        for field in TRANSPORT_DOCUMENT_FIELDS
    ]

    approved = (
        select(WalkerVerification.id)
        .where(
            WalkerVerification.user_id == User.id,
            WalkerVerification.id == latest,
            WalkerVerification.status ==
                WalkerVerificationStatus.APPROVED,
            WalkerVerification.identity_status ==
                DocumentStatus.APPROVED,
            *identity_documents,
            or_(
                User.service_type == "walk",
                and_(
                    User.service_type == "transport",
                    WalkerVerification.license_status ==
                        DocumentStatus.APPROVED,
                    WalkerVerification.vehicle_status ==
                        DocumentStatus.APPROVED,
                    *transport_documents,
                ),
            ),
        )
        .correlate(User)
        .exists()
    )

    today = date.today()
    birth_cutoff = _birth_date_exclusive_cutoff(today)

    return and_(
        User.role == UserRole.WALKER,
        User.is_active.is_(True),
        User.profile_review_status == "clear",
        User.email_verified_at.is_not(None),
        present(User.email),
        clean(User.full_name).op("~")(r"\S+\s+\S+"),
        func.length(clean(User.full_name)) <= 120,
        func.length(clean(User.phone)).between(6, 30),
        clean(User.dni_number).op("~")(r"^[0-9]{7,8}$"),
        present(User.address),
        User.birth_date.is_not(None),
        User.birth_date > birth_cutoff,
        User.birth_date <= today,
        approved,
    )
