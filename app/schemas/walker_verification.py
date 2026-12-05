from datetime import datetime, date
from pydantic import BaseModel, ConfigDict, Field

from pydantic import AliasChoices, field_validator


class WalkerVerificationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    @field_validator(
        "has_dni_front",
        "has_dni_back",
        "has_selfie",
        "has_license_front",
        "has_license_back",
        "has_vehicle_photo",
        "has_vehicle_cedula",
        "has_vehicle_insurance",
        "has_vehicle_inspection",
        mode="before",
    )
    @classmethod
    def document_presence(cls, value):
        if type(value) is bool:
            return value
        if value is None:
            return False
        if isinstance(value, str):
            return bool(value.strip())
        raise ValueError("Invalid document presence")

    id: int
    user_id: int

    # Identidad
    identity_status: str
    identity_rejection_reason: str | None = None
    has_dni_front: bool = Field(default=False, validation_alias=AliasChoices("has_dni_front", "dni_front_url"))
    has_dni_back: bool = Field(default=False, validation_alias=AliasChoices("has_dni_back", "dni_back_url"))
    has_selfie: bool = Field(default=False, validation_alias=AliasChoices("has_selfie", "selfie_url"))

    # Licencia
    license_status: str
    license_rejection_reason: str | None = None
    license_number: str | None = None
    license_class: str | None = None
    license_jurisdiction: str | None = None
    license_expiration: date | None = None
    has_license_front: bool = Field(default=False, validation_alias=AliasChoices("has_license_front", "license_front_url"))
    has_license_back: bool = Field(default=False, validation_alias=AliasChoices("has_license_back", "license_back_url"))

    # Vehiculo
    vehicle_status: str
    vehicle_rejection_reason: str | None = None
    vehicle_plate: str | None = None
    vehicle_brand: str | None = None
    vehicle_model: str | None = None
    vehicle_year: int | None = None
    has_vehicle_photo: bool = Field(default=False, validation_alias=AliasChoices("has_vehicle_photo", "vehicle_photo_url"))
    has_vehicle_cedula: bool = Field(default=False, validation_alias=AliasChoices("has_vehicle_cedula", "vehicle_cedula_url"))
    has_vehicle_insurance: bool = Field(default=False, validation_alias=AliasChoices("has_vehicle_insurance", "vehicle_insurance_url"))
    has_vehicle_inspection: bool = Field(default=False, validation_alias=AliasChoices("has_vehicle_inspection", "vehicle_inspection_url"))

    # Global y Auditoria
    status: str
    rejection_reason: str | None = None
    reviewed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    # Datos del usuario (Uber style)
    user_full_name: str | None = None
    user_email: str | None = None
    user_phone: str | None = None
    user_dni_number: str | None = None
    user_address: str | None = None
    user_birth_date: date | None = None
    user_emergency_contact: str | None = None

class WalkerVerificationStatusOut(BaseModel):
    operationally_approved: bool = False
    identity_requirements_complete: bool = False
    has_verification: bool
    has_dni_front: bool = False
    has_dni_back: bool = False
    has_selfie: bool = False
    has_license_front: bool = False
    has_license_back: bool = False
    has_vehicle_photo: bool = False
    has_vehicle_cedula: bool = False
    has_vehicle_insurance: bool = False
    status: str | None = None
    identity_status: str | None = None
    license_status: str | None = None
    vehicle_status: str | None = None
    rejection_reason: str | None = None

class RejectRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class WalkerVerificationAdminOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    user_id: int
    identity_status: str
    identity_rejection_reason: str | None = None
    license_status: str
    license_rejection_reason: str | None = None
    license_number: str | None = None
    license_class: str | None = None
    license_jurisdiction: str | None = None
    license_expiration: date | None = None
    vehicle_status: str
    vehicle_rejection_reason: str | None = None
    vehicle_plate: str | None = None
    vehicle_brand: str | None = None
    vehicle_model: str | None = None
    vehicle_year: int | None = None
    status: str
    rejection_reason: str | None = None
    reviewed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    user_full_name: str | None = None
    user_email: str | None = None
    user_phone: str | None = None
    user_dni_number: str | None = None
    user_address: str | None = None
    user_birth_date: date | None = None
    user_emergency_contact: str | None = None
    user_is_active: bool
    user_service_type: str | None = None

    has_dni_front: bool = False
    has_dni_back: bool = False
    has_selfie: bool = False
    has_license_front: bool = False
    has_license_back: bool = False
    has_vehicle_photo: bool = False
    has_vehicle_cedula: bool = False
    has_vehicle_insurance: bool = False
    has_vehicle_inspection: bool = False
