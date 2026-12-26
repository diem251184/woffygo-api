
"""Pure eligibility rules for reciprocal booking reviews."""

from datetime import datetime, timedelta

REVIEW_WINDOW_DAYS = 14


def enum_value(value):
    return getattr(value, "value", value)


def participant_direction(role, user_id, owner_id, provider_id):
    identifiers = (user_id, owner_id, provider_id)

    if not all(type(value) is int and value > 0 for value in identifiers):
        return None

    if owner_id == provider_id:
        return None

    role = enum_value(role)

    if role == "owner" and user_id == owner_id:
        return "OWNER_TO_PROVIDER"

    if role == "walker" and user_id == provider_id:
        return "PROVIDER_TO_OWNER"

    return None


def aware_datetime(value):
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() is not None
    )


def deadline_for_receipt(
    *,
    service_type,
    status,
    finished_at,
    now,
    walk_owner_received_at=None,
    transport_owner_received_at=None,
    transport_used_at=None,
    transport_invalidated_at=None,
):
    service = enum_value(service_type)

    if enum_value(status) != "COMPLETED":
        return None

    if not aware_datetime(now) or not aware_datetime(finished_at):
        return None

    if service == "WALK":
        received = walk_owner_received_at

    elif service == "TRANSPORT":
        received = transport_owner_received_at

        if transport_invalidated_at is not None:
            return None

        if not aware_datetime(transport_used_at):
            return None

        if not aware_datetime(received):
            return None

        if transport_used_at > received:
            return None

    else:
        return None

    if not aware_datetime(received):
        return None

    if not finished_at <= received <= now:
        return None

    return received + timedelta(days=REVIEW_WINDOW_DAYS)


def can_submit(deadline, now):
    return (
        aware_datetime(deadline)
        and aware_datetime(now)
        and now < deadline
    )
