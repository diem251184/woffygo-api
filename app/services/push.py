"""Servicio de envio de notificaciones push via Expo Push API.

Expo Push API:
- Endpoint: https://exp.host/--/api/v2/push/send
- Acepta hasta 100 mensajes por request.
- Si un token es invalido, devuelve error y lo desactivamos.
"""
import httpx
from sqlalchemy.orm import Session

from app.models.device_token import DeviceToken
from app.models.user import User, UserRole


EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"


def _get_tokens_for_user(db: Session, user_id: int) -> list:
    return _get_tokens_for_users(db, [user_id]).get(user_id, [])


def _get_tokens_for_users(db: Session, user_ids: list[int]) -> dict:
    if not user_ids:
        return {}

    rows = (
        db.query(
            DeviceToken.user_id,
            DeviceToken.token,
            DeviceToken.updated_at,
        )
        .join(User, User.id == DeviceToken.user_id)
        .filter(DeviceToken.user_id.in_(user_ids))
        .filter(DeviceToken.is_active.is_(True))
        .filter(User.is_active.is_(True))
        .all()
    )

    result = {}

    for user_id, token, updated_at in rows:
        result.setdefault(user_id, []).append(
            (user_id, token, updated_at)
        )

    return result


def _deactivate_tokens(db: Session, bindings: list) -> None:
    if not bindings:
        return

    try:
        # Never commit the caller's pending business transaction.
        bind = db.get_bind()

        if hasattr(bind, "engine"):
            bind = bind.engine

        with Session(bind=bind) as cleanup:
            for user_id, token, updated_at in bindings:
                cleanup.query(DeviceToken).filter(
                    DeviceToken.user_id == user_id,
                    DeviceToken.token == token,
                    DeviceToken.updated_at == updated_at,
                    DeviceToken.is_active.is_(True),
                ).update(
                    {DeviceToken.is_active: False},
                    synchronize_session=False,
                )

            cleanup.commit()

    except Exception as exc:
        print("[push] Error actualizando dispositivo:", type(exc).__name__)


def _send_batch(messages: list[dict]) -> list[dict]:
    """Envia hasta 100 mensajes a Expo Push API. Devuelve la lista de resultados."""
    if not messages:
        return []
    payload = messages[0] if len(messages) == 1 else messages
    try:
        with httpx.Client(timeout=15.0) as client:
            response = client.post(
                EXPO_PUSH_URL,
                json=payload,
                headers={
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip, deflate",
                    "Content-Type": "application/json",
                },
            )
            if response.status_code >= 400:
                print(f"[push] HTTP {response.status_code}")
            response.raise_for_status()
            data = response.json()
            tickets = data.get("data") if isinstance(data, dict) else data

            # Expo may return a single ticket as an object.
            if isinstance(tickets, dict) and len(messages) == 1:
                tickets = [tickets]

            if (
                not isinstance(tickets, list)
                or len(tickets) != len(messages)
                or any(not isinstance(ticket, dict) for ticket in tickets)
            ):
                print("[push] Respuesta no conciliada")
                return []

            return tickets
    except Exception as e:
        print("[push] Error enviando a Expo:", type(e).__name__)
        return []


def _build_message(token: str, title: str, body: str, data: dict | None = None) -> dict:
    msg = {
        "to": token,
        "priority": "high",
        "data": {
            "title": title,
            "body": body,
            "channelId": "walks-v7",
            "_contentAvailable": True,
        },
    }
    if data:
        msg["data"].update(data)
    return msg


def send_to_user(
    db: Session,
    user_id: int,
    title: str,
    body: str,
    data: dict | None = None,
) -> int:
    return send_to_users(db, [user_id], title, body, data)


def send_to_users(
    db: Session,
    user_ids: list[int],
    title: str,
    body: str,
    data: dict | None = None,
) -> int:
    user_tokens = _get_tokens_for_users(db, user_ids)

    bindings = []
    messages = []

    for uid, records in user_tokens.items():
        for record in records:
            _, token, _ = record

            # The server, not the caller, determines the recipient.
            payload = dict(data or {})
            payload["recipient_id"] = uid

            bindings.append(record)
            messages.append(_build_message(token, title, body, payload))

    total_attempted = 0

    for i in range(0, len(messages), 100):
        chunk = messages[i:i+100]
        results = _send_batch(chunk)
        _handle_results(db, bindings[i:i+100], results)
        total_attempted += len(chunk)

    return total_attempted


def send_to_admins(
    db: Session,
    title: str,
    body: str,
    data: dict | None = None,
) -> int:
    """Envia una notificacion push a todos los administradores activos del sistema."""
    admin_users = db.query(User.id).filter(User.role == UserRole.ADMIN, User.is_active.is_(True)).all()
    admin_ids = [u[0] for u in admin_users]
    if not admin_ids:
        return 0
    return send_to_users(db, admin_ids, title, body, data)


def _handle_results(db: Session, bindings: list, results: list[dict]) -> None:
    if (
        not isinstance(results, list)
        or len(bindings) != len(results)
        or any(not isinstance(result, dict) for result in results)
    ):
        return

    invalid = []

    for binding, result in zip(bindings, results):
        details = result.get("details")

        if (
            result.get("status") == "error"
            and isinstance(details, dict)
            and details.get("error") == "DeviceNotRegistered"
        ):
            invalid.append(binding)

    if invalid:
        _deactivate_tokens(db, invalid)


def notify_admin_review(db: Session, category: str) -> int:
    """Best-effort notification after a successful business commit."""

    messages = {
        "owner_identity": "Nueva verificacion de propietario.",
        "provider_identity": "Nueva verificacion de prestador.",
        "provider_license": "Nueva licencia para revisar.",
        "provider_vehicle": "Nueva documentacion vehicular.",
        "profile_review": "Nueva solicitud de revision de datos personales.",
    }

    if category not in messages:
        return 0

    try:
        bind = db.get_bind()

        if hasattr(bind, "engine"):
            bind = bind.engine

        with Session(bind=bind) as notification_db:
            return send_to_admins(
                notification_db,
                "Woofy Go - Revision pendiente",
                messages[category] + " Consulta el centro de control.",
                {"type": "admin_review_pending"},
            )

    except Exception as exc:
        print(
            "[push-admin] Envio no confirmado:",
            type(exc).__name__,
        )
        return 0
