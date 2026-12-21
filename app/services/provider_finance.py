from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation


PROVIDER_FINANCE_SQL = """
WITH approved_charges AS (
    SELECT
        a.payment_id,
        COUNT(*) AS approved_count,
        COUNT(
            CASE WHEN
                c.mp_payment_id = p.mp_payment_id
                AND c.currency = 'ARS'
                AND a.currency = 'ARS'
                AND c.amount = p.amount
                AND a.amount = p.amount
            THEN 1 END
        ) AS matching_count
    FROM payment_attempts a
    JOIN payment_attempt_charges c
        ON c.attempt_id = a.id
    JOIN payments p
        ON p.id = a.payment_id
    JOIN bookings b
        ON b.id = p.booking_id
    WHERE b.provider_id = :provider_id
        AND LOWER(c.status) = 'approved'
    GROUP BY a.payment_id
)
SELECT
    b.id AS booking_id,
    b.provider_id,
    b.owner_id,
    CAST(b.service_type AS TEXT) AS service_type,
    CAST(b.status AS TEXT) AS booking_status,
    b.finished_at,
    b.walk_owner_received_at,
    b.price_total,
    b.platform_fee AS booking_fee,
    b.provider_earnings,
    p.payer_id,
    p.amount,
    p.platform_fee AS payment_fee,
    p.walker_earnings,
    CAST(p.status AS TEXT) AS payment_status,
    p.financial_origin,
    p.approved_at,
    p.released_at,
    p.dispute_opened_at,
    p.dispute_resolved_at,
    t.owner_received_at AS transport_owner_received_at,
    t.used_at AS transport_used_at,
    t.invalidated_at AS transport_invalidated_at,
    COALESCE(c.approved_count, 0) AS approved_count,
    COALESCE(c.matching_count, 0) AS matching_count
FROM bookings b
JOIN payments p
    ON p.booking_id = b.id
LEFT JOIN transport_delivery_credentials t
    ON t.booking_id = b.id
LEFT JOIN approved_charges c
    ON c.payment_id = p.id
WHERE b.provider_id = :provider_id
    AND b.service_type IN ('WALK', 'TRANSPORT')
ORDER BY COALESCE(b.finished_at, p.created_at) DESC, b.id DESC
"""


ZERO = Decimal("0.00")
CENT = Decimal("0.01")

# Argentina: operating timezone for current QA/service periods.
ART = timezone(timedelta(hours=-3), name="ART")


def money(value):
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result < ZERO:
            return None
        if result != result.quantize(CENT):
            return None
        return result.quantize(CENT)
    except (InvalidOperation, TypeError, ValueError):
        return None


def date_value(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None

    if not isinstance(value, datetime):
        return None

    if value.tzinfo is None or value.utcoffset() is None:
        return None

    return value


def classify(row, now):
    status = str(row["payment_status"]).lower()
    origin = str(row["financial_origin"]).upper()
    finished = date_value(row["finished_at"])

    terminal = {
        "pendiente": "PAYMENT_PENDING",
        "rechazado": "PAYMENT_REJECTED",
        "cancelado": "PAYMENT_CANCELLED",
        "reembolsado": "REFUNDED",
        "contracargo": "CHARGEBACK",
        "en_disputa": "DISPUTED",
    }

    if status in terminal:
        return terminal[status], None, finished

    if status not in ("aprobado", "liberado"):
        return "REVIEW", None, finished

    if (
        row["dispute_opened_at"] is not None
        and row["dispute_resolved_at"] is None
    ):
        return "DISPUTED", None, finished

    gross = money(row["price_total"])
    amount = money(row["amount"])
    net = money(row["provider_earnings"])
    payment_net = money(row["walker_earnings"])
    booking_fee = money(row["booking_fee"])
    payment_fee = money(row["payment_fee"])
    approved = date_value(row["approved_at"])

    if (
        origin not in ("TEST", "REAL")
        or row["payer_id"] != row["owner_id"]
        or gross is None
        or net is None
        or booking_fee is None
        or gross <= ZERO
        or net <= ZERO
        or amount != gross
        or payment_net != net
        or payment_fee != booking_fee
        or net + booking_fee != gross
        or approved is None
        or approved > now
        or row["approved_count"] != 1
        or row["matching_count"] != 1
    ):
        return "REVIEW", None, finished

    booking_status = str(row["booking_status"]).upper()

    if booking_status in ("REQUESTED", "ACCEPTED", "IN_PROGRESS"):
        return "SERVICE_PENDING", None, finished

    if (
        booking_status != "COMPLETED"
        or finished is None
        or finished > now
    ):
        return "REVIEW", None, finished

    if status == "liberado":
        released = date_value(row["released_at"])

        if (
            origin != "REAL"
            or released is None
            or released < approved
            or released > now
        ):
            return "REVIEW", None, finished

        # Existing administrative release is not proof of transfer.
        return "RELEASE_RECORDED", net, finished

    if row["released_at"] is not None:
        return "REVIEW", None, finished

    service = str(row["service_type"]).upper()

    if service == "WALK":
        raw_received = row["walk_owner_received_at"]

    elif service == "TRANSPORT":
        raw_received = row["transport_owner_received_at"]

        if raw_received is not None:
            used = date_value(row["transport_used_at"])
            received = date_value(raw_received)

            if (
                used is None
                or received is None
                or received < used
                or row["transport_invalidated_at"] is not None
            ):
                return "REVIEW", None, finished
    else:
        return "REVIEW", None, finished

    if raw_received is None:
        return "AWAITING_RECEIPT", net, finished

    received = date_value(raw_received)

    if (
        received is None
        or received < finished
        or received > now
    ):
        return "REVIEW", None, finished

    if origin == "TEST":
        return "TEST_NO_RELEASE", net, finished

    # Receipt is evidence only. No payout eligibility is granted here.
    return "AWAITING_SETTLEMENT_REVIEW", net, finished


def empty_totals():
    return {
        "completed_paid_net": ZERO,
        "today_completed_paid_net": ZERO,
        "week_completed_paid_net": ZERO,
        "month_completed_paid_net": ZERO,
        "awaiting_receipt": ZERO,
        "awaiting_settlement_review": ZERO,
        "release_recorded": ZERO,
        "test_no_release": ZERO,
    }


def summarize_provider_finance(rows, provider_id, now, offset=0, limit=50):
    if now.tzinfo is None:
        raise ValueError("timezone required")

    if offset < 0 or not 1 <= limit <= 100:
        raise ValueError("invalid pagination")

    local_day = now.astimezone(ART).date()
    week_start = local_day - timedelta(days=local_day.weekday())
    month_start = local_day.replace(day=1)

    totals = {
        "REAL": empty_totals(),
        "TEST": empty_totals(),
    }

    bucket_names = {
        "AWAITING_RECEIPT": "awaiting_receipt",
        "AWAITING_SETTLEMENT_REVIEW": "awaiting_settlement_review",
        "RELEASE_RECORDED": "release_recorded",
        "TEST_NO_RELEASE": "test_no_release",
    }

    history = []
    history_total = 0
    review_count = 0

    for row in rows:
        if row["provider_id"] != provider_id:
            raise ValueError("provider scope mismatch")

        origin = str(row["financial_origin"]).upper()

        if origin not in totals:
            origin = "UNVERIFIED"

        state, net, finished = classify(row, now)

        if state == "REVIEW":
            review_count += 1

        if net is not None and origin in totals:
            account = totals[origin]
            account["completed_paid_net"] += net
            account[bucket_names[state]] += net

            service_day = finished.astimezone(ART).date()

            if service_day == local_day:
                account["today_completed_paid_net"] += net

            if week_start <= service_day <= local_day:
                account["week_completed_paid_net"] += net

            if month_start <= service_day <= local_day:
                account["month_completed_paid_net"] += net

        if offset <= history_total < offset + limit:
            history.append({
                "booking_id": row["booking_id"],
                "service_type": str(row["service_type"]),
                "financial_origin": origin,
                "state": state,
                "net_amount": net,
                "finished_at": finished,
            })

        history_total += 1

    return {
        "currency": "ARS",
        "as_of": now,
        "real": totals["REAL"],
        "test": totals["TEST"],
        "review_count": review_count,
        "history_total": history_total,
        "history_offset": offset,
        "history_limit": limit,
        "history": history,
    }