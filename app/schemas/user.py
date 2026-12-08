from datetime import datetime, date
from typing import Literal
from pydantic import BaseModel, EmailStr, Field, ConfigDict
from app.models.user import UserRole


from pydantic import field_validator, model_validator
from app.core.residential_address import (
    apply_address_model,
    plausible_birth_date,
)


class UserBase(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=6, max_length=30)
    role: UserRole


class UserCreate(UserBase):
    password: str = Field(min_length=8, max_length=128)
    dni_number: str | None = None
    address: str | None = None
    birth_date: date | None = None
    emergency_contact: str | None = None
    service_type: Literal["walk", "transport"] = "walk"


class RegistrationEmailRequest(BaseModel):
    email: EmailStr


class VerifiedUserCreate(UserCreate):
    dni_number: str
    address: str | None = None
    address_street: str
    address_number: str
    address_floor: str | None = None
    address_unit: str | None = None
    address_neighborhood: str
    address_locality: str
    address_province: str
    address_postal_code: str
    address_country: str
    birth_date: date

    @model_validator(mode="after")
    def validate_registration_address(self):
        return apply_address_model(self, required=True)

    @field_validator("full_name", "phone", "dni_number", "address", mode="before")
    @classmethod
    def normalize_registration_text(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("full_name")
    @classmethod
    def validate_registration_name(cls, value):
        if len(value.split()) < 2:
            raise ValueError("Ingresa nombre y apellido completos.")
        return value

    @field_validator("dni_number")
    @classmethod
    def validate_registration_dni(cls, value):
        if len(value) not in (7, 8) or not value.isascii() or not value.isdigit():
            raise ValueError("Ingresa un DNI de siete u ocho digitos.")
        return value

    @field_validator("birth_date", mode="before")
    @classmethod
    def validate_registration_birth(cls, value):
        if type(value) is date:
            parsed = value
        elif isinstance(value, str):
            import re
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                raise ValueError("Fecha de nacimiento invalida.")
            parsed = date.fromisoformat(value)
        else:
            raise ValueError("Fecha de nacimiento obligatoria.")

        if not plausible_birth_date(parsed):
            raise ValueError("Fecha de nacimiento invalida o fuera de rango.")

        return parsed

    verification_code: str = Field(
        min_length=8,
        max_length=8,
        pattern=r"^[0-9]{8}$",
    )


class UserLogin(BaseModel):
    email: EmailStr
    password: str


class UserUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    full_name: str | None = Field(default=None, min_length=2, max_length=120)
    phone: str | None = Field(default=None, min_length=6, max_length=30)
    dni_number: str | None = None
    address: str | None = None
    address_street: str | None = None
    address_number: str | None = None
    address_floor: str | None = None
    address_unit: str | None = None
    address_neighborhood: str | None = None
    address_locality: str | None = None
    address_province: str | None = None
    address_postal_code: str | None = None
    address_country: str | None = None
    birth_date: date | None = None
    emergency_contact: str | None = None

    @model_validator(mode="after")
    def validate_profile_address(self):
        return apply_address_model(self)

    @field_validator("birth_date")
    @classmethod
    def validate_profile_birth_date(cls, value):
        if value is not None and not plausible_birth_date(value):
            raise ValueError("Fecha de nacimiento fuera de rango.")
        return value


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: EmailStr
    full_name: str
    phone: str
    role: UserRole
    service_type: str
    profile_photo_url: str | None = None
    dni_number: str | None = None
    address: str | None = None
    address_street: str | None = None
    address_number: str | None = None
    address_floor: str | None = None
    address_unit: str | None = None
    address_neighborhood: str | None = None
    address_locality: str | None = None
    address_province: str | None = None
    address_postal_code: str | None = None
    address_country: str | None = None
    birth_date: date | None = None
    emergency_contact: str | None = None
    profile_review_status: str = "clear"
    is_active: bool
    created_at: datetime
    updated_at: datetime


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserResponse | None = None


class TokenData(BaseModel):
    user_id: int | None = None
    email: str | None = None
    role: UserRole | None = None


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str = Field(min_length=8, max_length=128)


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8, max_length=128)


class PasswordResetResponse(BaseModel):
    message: str
