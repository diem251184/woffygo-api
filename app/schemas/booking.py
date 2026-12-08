from datetime import datetime
from decimal import Decimal
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from app.models.booking import ServiceType, BookingStatus
from app.schemas.pet import PetResponse



MIN_WALK_DURATION_MINUTES = 60
MAX_WALK_DURATION_MINUTES = 1440


def validate_walk_duration(value: int) -> None:
    if not MIN_WALK_DURATION_MINUTES <= value <= MAX_WALK_DURATION_MINUTES:
        raise ValueError(
            "La duracion del paseo debe estar entre 60 y 1440 minutos."
        )


class BookingCreate(BaseModel):
    scheduled_pickup_at: datetime | None = None
    service_type: ServiceType = ServiceType.WALK
    pet_ids: list[int] = Field(..., min_items=1, max_items=3)
    pickup_latitude: float = Field(..., ge=-90, le=90, allow_inf_nan=False)
    pickup_longitude: float = Field(..., ge=-180, le=180, allow_inf_nan=False)
    pickup_address: str
    dropoff_latitude: float | None = Field(default=None, ge=-90, le=90, allow_inf_nan=False)
    dropoff_longitude: float | None = Field(default=None, ge=-180, le=180, allow_inf_nan=False)
    dropoff_address: str | None = None
    duration_minutes: int = Field(
        default=60,
        ge=15,
        le=MAX_WALK_DURATION_MINUTES,
        description="Paseos: 60 a 1440 minutos. Traslados: 15 a 180 minutos."
    )
    notes: str | None = None
    estimated_price: Decimal | None = None



    @model_validator(mode="after")
    def validate_service_duration(self):
        if self.service_type == ServiceType.WALK:
            validate_walk_duration(self.duration_minutes)

        elif self.service_type == ServiceType.TRANSPORT:
            if "duration_minutes" not in self.model_fields_set:
                self.duration_minutes = 30

            if not 15 <= self.duration_minutes <= 180:
                raise ValueError(
                    "Duracion de traslado fuera del rango existente."
                )

        return self


class BookingQuoteRequest(BaseModel):
    service_type: ServiceType = ServiceType.WALK
    provider_id: int | None = None
    duration_minutes: int = 60
    num_pets: int = Field(default=1, ge=1, le=3)
    origin_latitude: float | None = None
    origin_longitude: float | None = None
    destination_latitude: float | None = None
    destination_longitude: float | None = None



    @model_validator(mode="after")
    def validate_service_duration(self):
        if self.service_type == ServiceType.WALK:
            validate_walk_duration(self.duration_minutes)

        elif self.service_type == ServiceType.TRANSPORT:
            if "duration_minutes" not in self.model_fields_set:
                self.duration_minutes = 30

        return self


class BookingQuoteResponse(BaseModel):
    price_total: Decimal
    platform_fee: Decimal
    provider_earnings: Decimal
    currency: str = "ARS"
    distance_km: Decimal | None = None


class BookingStatusUpdateRequest(BaseModel):
    status: BookingStatus
    reason: str | None = None
    walk_early_finish_reason: str | None = Field(
        default=None, max_length=40
    )
    walk_early_finish_note: str | None = Field(
        default=None, max_length=500
    )

    # Required by the service for transport completion.
    # SecretStr prevents accidental representation of PIN.
    delivery_pin: SecretStr | None = Field(
        default=None,
        repr=False,
        max_length=6,
    )


class BookingPetConditionsAtRequest(BaseModel):
    """Condiciones originales de una mascota asociada a una reserva."""

    model_config = ConfigDict(from_attributes=True)

    pet_id: int
    conditions_snapshot: dict[str, str | bool | None] | None = None


class BookingResponse(BaseModel):
    id: int
    owner_id: int
    provider_id: int | None
    provider_name: str | None = None
    owner_name: str | None = None
    cancelled_by_name: str | None = None
    service_type: ServiceType
    status: BookingStatus
    pickup_address: str
    duration_minutes: int
    price_total: Decimal
    platform_fee: Decimal
    provider_earnings: Decimal
    notes: str | None
    cancel_reason: str | None
    requested_at: datetime
    scheduled_pickup_at: datetime | None = None
    accepted_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    cancelled_at: datetime | None
    created_at: datetime
    updated_at: datetime
    flagged_for_review: bool
    flag_reason: str | None
    walk_early_finish_reason: str | None = None
    walk_early_finish_note: str | None = None
    walk_early_review_resolved_at: datetime | None = None
    walk_early_review_resolution: str | None = None
    distance_meters: Decimal | None
    pets: list[PetResponse] = []
    pet_conditions_at_request: list[BookingPetConditionsAtRequest] = Field(
        default_factory=list,
        validation_alias="booking_pets",
    )
    pickup_latitude: float | None = None
    pickup_longitude: float | None = None
    dropoff_address: str | None = None
    dropoff_latitude: float | None = None
    dropoff_longitude: float | None = None
    current_distance_meters: Decimal | None = None

    class Config:
        from_attributes = True


class BookingLocationCreate(BaseModel):
    latitude: float
    longitude: float
    accuracy_meters: float | None = None
    speed_kmh: float | None = None

    # Actual device capture time.
    # None means that capture time is not established.
    captured_at: datetime | None = None

    # Android-reported mock location indicator.
    # None means that the indicator is unavailable.
    is_mocked: bool | None = Field(
        default=None,
        strict=True,
    )


class BookingLocationDetail(BaseModel):
    id: int
    booking_id: int
    latitude: float
    longitude: float
    accuracy_meters: float | None
    speed_kmh: float | None
    recorded_at: datetime

    class Config:
        from_attributes = True