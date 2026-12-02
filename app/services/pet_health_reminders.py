import os
import time
import httpx

from datetime import datetime, timedelta
from sqlalchemy import select, func, case
from sqlalchemy.orm import Session

from app.models.pet import Pet
from app.models.pet_health_document import PetHealthDocument
from app.models.pet_health_reminder import PetHealthReminder
from app.models.user import User, UserRole
from app.models.device_token import DeviceToken

from app.services import push


MESSAGES = {
    "D5": (
        "Libreta sanitaria pendiente",
        "Quedan hasta cinco dias para regularizar "
        "la documentacion de una de tus mascotas."
    ),
    "D8": (
        "Recordatorio sanitario",
        "Quedan hasta dos dias para presentar "
        "la documentacion obligatoria."
    ),
    "D9": (
        "Ultimo dia para regularizar",
        "Presenta la libreta antes del vencimiento."
    ),
    "EXPIRED": (
        "Documentacion sanitaria vencida",
        "Regulariza la libreta de tu mascota "
        "para poder contratar nuevos servicios."
    ),
}


def reminder_stage(due_at, now, document_count):
    if (
        not isinstance(due_at, datetime)
        or not isinstance(now, datetime)
        or due_at.utcoffset() is None
        or now.utcoffset() is None
        or type(document_count) is not int
        or document_count < 0
    ):
        raise ValueError("Invalid reminder state")

    if document_count:
        return None

    remaining = due_at - now

    if remaining <= timedelta(0):
        return "EXPIRED"

    if remaining <= timedelta(days=1):
        return "D9"

    if remaining <= timedelta(days=2):
        return "D8"

    if remaining <= timedelta(days=5):
        return "D5"

    return None


def summarize_tickets(results, attempted):
    if isinstance(results, dict):
        results = [results]

    if (
        not isinstance(results, list)
        or len(results) != attempted
    ):
        return (0, 0, attempted)

    accepted = 0
    rejected = 0
    uncertain = 0

    for ticket in results:
        if not isinstance(ticket, dict):
            uncertain += 1
        elif (
            ticket.get("status") == "ok"
            and isinstance(ticket.get("id"), str)
            and ticket["id"].strip()
        ):
            accepted += 1
        elif ticket.get("status") == "error":
            rejected += 1
        else:
            uncertain += 1

    return accepted, rejected, uncertain


def test_owner_scope():
    if os.environ.get(
        "WOFFY_HEALTH_REMINDERS_TEST_ENABLED"
    ) != "1":
        return ()

    raw = os.environ.get(
        "WOFFY_HEALTH_REMINDERS_TEST_OWNER_IDS", ""
    ).strip()

    if not raw:
        return ()

    values = raw.split(",")

    if any(
        not value.strip().isascii()
        or not value.strip().isdigit()
        or len(value.strip()) > 10
        for value in values
    ):
        return ()

    ids = tuple(sorted({
        int(value.strip()) for value in values
    }))

    if not ids or any(
        i <= 0 or i > 2147483647 for i in ids
    ):
        return ()

    return ids


def _document_count(db, pet_id):
    return db.execute(
        select(func.count(PetHealthDocument.id))
        .where(PetHealthDocument.pet_id == pet_id)
    ).scalar_one()


from sqlalchemy import and_
from app.models.pet_health_grace import PetHealthGraceException


def _grace_window_open(
    restricted_at, original_due_at, granted_at, due_at, now
):
    return and_(
        granted_at.is_(None),
        restricted_at == due_at,
        original_due_at > now,
    )


def _pending_grace_window(pet_id, owner_id, due_at, now):
    grace = PetHealthGraceException

    return (
        select(grace.pet_id)
        .where(
            grace.pet_id == pet_id,
            grace.owner_id == owner_id,
            _grace_window_open(
                grace.restricted_at,
                grace.original_due_at,
                grace.granted_at,
                due_at,
                now,
            ),
        )
        .correlate(Pet)
        .exists()
    )


def _claim_one(db, owner_ids):
    now = db.execute(
        select(func.clock_timestamp())
    ).scalar_one()

    milestone = case(
        (Pet.health_documents_due_at <= now, "EXPIRED"),
        (
            Pet.health_documents_due_at <=
            now + timedelta(days=1), "D9"
        ),
        (
            Pet.health_documents_due_at <=
            now + timedelta(days=2), "D8"
        ),
        (
            Pet.health_documents_due_at <=
            now + timedelta(days=5), "D5"
        ),
        else_=None,
    )

    has_documents = (
        select(PetHealthDocument.id)
        .where(PetHealthDocument.pet_id == Pet.id)
        .correlate(Pet)
        .exists()
    )

    has_device = (
        select(DeviceToken.id)
        .where(
            DeviceToken.user_id == Pet.owner_id,
            DeviceToken.is_active.is_(True),
        )
        .correlate(Pet)
        .exists()
    )

    already_claimed = (
        select(PetHealthReminder.pet_id)
        .where(
            PetHealthReminder.pet_id == Pet.id,
            PetHealthReminder.milestone == milestone,
        )
        .correlate(Pet)
        .exists()
    )

    pet = db.execute(
        select(Pet)
        .join(User, User.id == Pet.owner_id)
        .where(
            Pet.owner_id.in_(owner_ids),
            User.role == UserRole.OWNER,
            User.is_active.is_(True),
            milestone.is_not(None),
            ~has_documents,
            ~_pending_grace_window(
                Pet.id,
                Pet.owner_id,
                Pet.health_documents_due_at,
                now,
            ),
            has_device,
            ~already_claimed,
        )
        .order_by(
            Pet.health_documents_due_at.asc(),
            Pet.id.asc(),
        )
        .limit(1)
        .with_for_update(
            of=Pet, skip_locked=True
        )
    ).scalar_one_or_none()

    if pet is None:
        db.rollback()
        return None

    # Revalidate after acquiring the pet lock.
    now = db.execute(
        select(func.clock_timestamp())
    ).scalar_one()

    current = reminder_stage(
        pet.health_documents_due_at,
        now,
        _document_count(db, pet.id),
    )

    deferred = db.execute(
        select(_pending_grace_window(
            pet.id,
            pet.owner_id,
            pet.health_documents_due_at,
            now,
        ))
    ).scalar_one()

    if current is None or deferred:
        db.rollback()
        return None

    existing = db.get(
        PetHealthReminder, (pet.id, current)
    )

    if existing is not None:
        db.rollback()
        return None

    key = (pet.id, current)

    db.add(
        PetHealthReminder(
            pet_id=pet.id,
            milestone=current,
            owner_id=pet.owner_id,
            status="CLAIMED",
        )
    )

    # Durable claim before any external request.
    # Uncertain claims are never automatically retried.
    db.commit()

    return key


def _send_sanitized(messages):
    count = len(messages)

    try:
        with httpx.Client(
            timeout=5.0,
            follow_redirects=False
        ) as client:
            response = client.post(
                push.EXPO_PUSH_URL,
                json=messages,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
            )

            response.raise_for_status()

            result = response.json()

            if isinstance(result, dict):
                result = result.get("data")

            return summarize_tickets(result, count)

    except (httpx.HTTPError, ValueError):
        # Do not log tokens, response bodies or credentials.
        return (0, 0, count)


def _dispatch_claim(db, key, owner_ids):
    pet_id, milestone = key

    pet = db.execute(
        select(Pet)
        .where(Pet.id == pet_id)
        .with_for_update(of=Pet)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()

    event = db.get(
        PetHealthReminder,
        key,
        with_for_update=True,
    )

    if pet is None or event is None:
        db.rollback()
        return "SKIPPED"

    if event.status != "CLAIMED":
        db.rollback()
        return "SKIPPED"

    now = db.execute(
        select(func.clock_timestamp())
    ).scalar_one()

    owner_active = db.execute(
        select(User.id)
        .where(
            User.id == pet.owner_id,
            User.role == UserRole.OWNER,
            User.is_active.is_(True),
        )
    ).scalar_one_or_none()

    valid = (
        pet.owner_id == event.owner_id
        and pet.owner_id in owner_ids
        and owner_active is not None
        and not db.execute(
            select(_pending_grace_window(
                pet.id,
                pet.owner_id,
                pet.health_documents_due_at,
                now,
            ))
        ).scalar_one()
        and reminder_stage(
            pet.health_documents_due_at,
            now,
            _document_count(db, pet.id),
        ) == milestone
    )

    tokens = []

    if valid:
        tokens = db.execute(
            select(DeviceToken.token)
            .where(
                DeviceToken.user_id == pet.owner_id,
                DeviceToken.is_active.is_(True),
            )
            .order_by(DeviceToken.id.asc())
            .with_for_update(of=DeviceToken)
        ).scalars().all()

    if not tokens:
        event.status = "SKIPPED"
        event.finished_at = func.clock_timestamp()
        db.commit()
        return "SKIPPED"

    title, body = MESSAGES[milestone]

    attempted = 0
    accepted = 0
    rejected = 0
    uncertain = 0

    for index in range(0, len(tokens), 100):
        chunk = tokens[index:index + 100]

        messages = [
            push._build_message(
                token, title, body,
                {"type": "pet_health_reminder"},
            )
            for token in chunk
        ]

        a, r, u = _send_sanitized(messages)

        attempted += len(chunk)
        accepted += a
        rejected += r
        uncertain += u

    event.status = "ATTEMPTED"
    event.finished_at = func.clock_timestamp()
    event.attempted = attempted
    event.accepted = accepted
    event.rejected = rejected
    event.uncertain = uncertain

    db.commit()

    return "ATTEMPTED"


def run_test_reminders(db: Session):
    owners = test_owner_scope()

    if not owners:
        return {
            "enabled": False,
            "claimed": 0,
            "attempted_events": 0,
            "skipped": 0,
        }

    started = time.monotonic()

    summary = {
        "enabled": True,
        "claimed": 0,
        "attempted_events": 0,
        "skipped": 0,
    }

    # Bounded work for the existing periodic runner.
    for _ in range(10):
        if time.monotonic() - started >= 20:
            break

        key = _claim_one(db, owners)

        if key is None:
            break

        summary["claimed"] += 1

        try:
            outcome = _dispatch_claim(
                db, key, owners
            )
        except Exception:
            db.rollback()
            # Durable CLAIMED state remains for review.
            raise

        if outcome == "ATTEMPTED":
            summary["attempted_events"] += 1
        else:
            summary["skipped"] += 1

    return summary
