
import hashlib
import re

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlsplit
from uuid import UUID


def required_text(data, key, limit=250):

    value = data.get(key)

    if not isinstance(value, str):
        raise ValueError(f"{key} is required")

    value = value.strip()

    if not value or len(value) > limit:
        raise ValueError(f"Invalid {key}")

    return value


def validate_timestamp(value, field_name):

    if not isinstance(value, str):
        raise ValueError(f"{field_name} is required")

    try:

        dt = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        if dt.tzinfo is None:
            raise ValueError()

        return dt.astimezone(timezone.utc).isoformat().replace(
            "+00:00", "Z"
        )

    except ValueError:

        raise ValueError(
            f"Invalid timestamp: {field_name}"
        ) from None


def validate_email(data, field):

    email = required_text(data, field, 255).lower()

    if not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
        raise ValueError(f"Invalid {field}")

    return email


def detail_url(template, request_id):

    if template.count("{requestId}") != 1:
        raise RuntimeError(
            "Invalid SAM_DETAIL_URL_TEMPLATE"
        )

    try:

        parsed = urlsplit(template)

        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or "{requestId}" not in parsed.path
            or "{requestId}" in parsed.netloc
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError()

        _ = parsed.port

    except ValueError:

        raise RuntimeError(
            "Invalid SAM deep-link configuration"
        ) from None

    return template.replace(
        "{requestId}",
        quote(request_id, safe="")
    )


def prepare_sam_event(data, url_template):

    if not isinstance(data, dict):
        raise ValueError("Invalid JSON payload")

    # Validate source application
    if data.get("sourceSystem") != "SAM":
        raise ValueError("Invalid sourceSystem")

    # Validate SAM request ID
    try:

        source_record_id = str(
            UUID(required_text(
                data, "sourceRecordId", 36
            ))
        )

    except ValueError:

        raise ValueError(
            "Invalid sourceRecordId"
        ) from None

    # Currently support request creation
    event_type = required_text(data, "eventType")

    if event_type != "RequestCreated":
        raise ValueError("Unsupported SAM eventType")

    version = data.get("version")

    if type(version) is not int or version != 1:
        raise ValueError("Invalid version")

    status = required_text(data, "status")

    if status != "Pending":
        raise ValueError(
            "RequestCreated requires Pending status"
        )

    # Requester and approver
    requester_email = validate_email(
        data, "requesterEmail"
    )

    approver_email = validate_email(
        data, "approverEmail"
    )

    # Validate amount
    try:

        raw_amount = data.get("amount")

        if isinstance(raw_amount, bool):
            raise ValueError()

        amount = Decimal(str(raw_amount))

        if (
            not amount.is_finite()
            or amount <= 0
            or amount > Decimal("999999999999.99")
            or amount != amount.quantize(
                Decimal("0.01")
            )
        ):
            raise ValueError()

    except (InvalidOperation, ValueError):

        raise ValueError("Invalid SAM amount") from None

    # Validate currency
    currency = required_text(
        data, "currency", 3
    ).upper()

    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Invalid currency")

    # Validate priority
    priority = data.get("priority", "Normal")

    if priority not in (
        "Low", "Normal", "Medium", "High"
    ):
        raise ValueError("Invalid priority")

    # Convert priority to SQL-supported value
    if priority == "Normal":
        priority = "Medium"

    # Validate dates
    occurred_at = validate_timestamp(
        data.get("occurredAt"),
        "occurredAt"
    )

    due_date = data.get("dueDate")

    if due_date is not None:

        due_date = validate_timestamp(
            due_date,
            "dueDate"
        )

    # Generate stable IDs for duplicate prevention
    action_id = hashlib.sha256(
        f"SAM\n{source_record_id}".encode("utf-8")
    ).hexdigest()

    event_id = hashlib.sha256(
        f"{action_id}\n{version}".encode("utf-8")
    ).hexdigest()

    # Generate SAM request URL internally
    deep_link = detail_url(
        url_template,
        source_record_id
    )

    # Prepare Service Bus payload
    payload = {

        "actionId": action_id,

        "eventId": event_id,

        "sourceSystem": "SAM",

        "sourceRecordId": source_record_id,

        "referenceNumber": required_text(
            data, "referenceNumber", 100
        ),

        "eventType": event_type,

        "status": status,

        "version": version,

        "requesterId": data.get("requesterId"),

        "approverId": data.get("approverId"),

        "requesterEmail": requester_email,

        "approverEmail": approver_email,

        "requesterName": data.get(
            "requesterName", ""
        ),

        "approverName": data.get(
            "approverName", ""
        ),

        "title": required_text(
            data, "title", 250
        ),

        "description": (
            data.get("description")
            or data.get("justification")
            or ""
        ),

        "amount": format(amount, ".2f"),

        "currency": currency,

        "department": data.get("department", ""),

        "priority": priority,

        "dueDate": due_date,

        "occurredAt": occurred_at,

        "deepLink": deep_link
    }

    return "ingress-sam", payload
