from datetime import datetime, date
from typing import Literal
from pydantic import BaseModel, EmailStr, Field, ConfigDict
from app.models.user import UserRole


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
    birth_date: date | None = None
    emergency_contact: str | None = None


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
