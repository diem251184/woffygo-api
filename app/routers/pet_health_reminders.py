from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import require_admin_or_cron
from app.models.user import User
from app.services.pet_health_reminders import run_test_reminders


router = APIRouter(
    prefix="/pets",
    tags=["pet-health-reminders"]
)


@router.post("/health-reminders/run")
def run_health_reminders(
    authorized: User | None = Depends(require_admin_or_cron),
    db: Session = Depends(get_db),
):
    return run_test_reminders(db)
