from datetime import datetime
from sqlalchemy import Integer, Text, DateTime, ForeignKey, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


from sqlalchemy import CheckConstraint, UniqueConstraint, or_, select


class Review(Base):
    __tablename__ = "reviews"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    walk_id: Mapped[int] = mapped_column(
        ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False, unique=True, index=True
    )
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    walker_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Null preserves visibility of legacy owner-to-provider reviews.
    publish_after: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    @property
    def reviewer_id(self) -> int:
        return self.owner_id

    @property
    def reviewed_user_id(self) -> int:
        return self.walker_id


class OwnerReview(Base):
    __tablename__ = "owner_reviews"
    __table_args__ = (
        UniqueConstraint("walk_id", name="uq_owner_reviews_walk_id"),
        CheckConstraint(
            "rating BETWEEN 1 AND 5",
            name="ck_owner_reviews_rating",
        ),
        CheckConstraint(
            "owner_id <> walker_id",
            name="ck_owner_reviews_participants",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)

    walk_id: Mapped[int] = mapped_column(
        ForeignKey("bookings.id", ondelete="CASCADE"),
        nullable=False,
    )

    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    walker_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    publish_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    @property
    def reviewer_id(self) -> int:
        return self.walker_id

    @property
    def reviewed_user_id(self) -> int:
        return self.owner_id


def provider_review_visible():
    reciprocal = select(OwnerReview.id).where(
        OwnerReview.walk_id == Review.walk_id,
        OwnerReview.owner_id == Review.owner_id,
        OwnerReview.walker_id == Review.walker_id,
    ).correlate(Review).exists()

    return or_(
        Review.publish_after.is_(None),
        Review.publish_after <= func.now(),
        reciprocal,
    )


def owner_review_visible():
    reciprocal = select(Review.id).where(
        Review.walk_id == OwnerReview.walk_id,
        Review.owner_id == OwnerReview.owner_id,
        Review.walker_id == OwnerReview.walker_id,
    ).correlate(OwnerReview).exists()

    return or_(
        OwnerReview.publish_after <= func.now(),
        reciprocal,
    )
