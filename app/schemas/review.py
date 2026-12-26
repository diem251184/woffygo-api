from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field


class ReviewCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rating: int = Field(strict=True, ge=1, le=5)
    comment: str | None = Field(default=None, max_length=500)


class ReviewResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    walk_id: int
    owner_id: int
    walker_id: int
    rating: int
    comment: str | None
    created_at: datetime


class PeerReviewStatus(BaseModel):
    my_review: ReviewResponse | None = None
    received_review: ReviewResponse | None = None
    can_review: bool
    deadline: datetime | None = None
    reason: str


class OwnerReputationResponse(BaseModel):
    rating_avg: float | None = None
    rating_count: int
