"""Validate the proposed SAM event contract and build a common UAI payload."""
import hashlib
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlsplit
from uuid import UUID


def required_text(data, key, limit):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{key} must be a nonempty string of at most {limit} characters")
    return value.strip()


def timestamp(data):
    value = required_text(data, "occurredAt", 50)
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError()
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except ValueError:
        raise ValueError("occurredAt must be an ISO 8601 timestamp with timezone") from None


def detail_url(template, request_id):
    if template.count("{requestId}") != 1:
        raise RuntimeError("SAM_DETAIL_URL_TEMPLATE must contain exactly one {requestId}")
    try:
        parsed = urlsplit(template)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or "{requestId}" in parsed.netloc
                or "{requestId}" not in parsed.path or parsed.query or parsed.fragment):
            raise ValueError()
        _ = parsed.port
    except ValueError:
        raise RuntimeError("SAM_DETAIL_URL_TEMPLATE must be an HTTPS URL with a request ID in its path") from None
    return template.replace("{requestId}", quote(request_id, safe=""))


def prepare_sam_event(data, url_template):
    if not isinstance(data, dict):
        raise ValueError("JSON object required")
    event_type = data.get("eventType")
    if event_type not in ("Created", "StatusUpdated"):
        raise ValueError("eventType must be Created or StatusUpdated")
    source_id = required_text(data, "requestId", 100)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", source_id):
        raise ValueError("requestId must contain only letters, digits, hyphens or underscores")
    version = data.get("version")
    if type(version) is not int or not 1 <= version <= 2147483647:
        raise ValueError("version must be a positive integer")
    if (event_type == "Created" and version != 1) or (event_type == "StatusUpdated" and version < 2):
        raise ValueError("Created requires version 1; StatusUpdated requires version >= 2")
    try:
        recipient = str(UUID(required_text(data, "recipientId", 36)))
    except ValueError:
        raise ValueError("recipientId must be the approver's Entra user object ID (UUID)") from None
    status = data.get("status")
    allowed = ("Pending",) if event_type == "Created" else ("Approved", "Rejected")
    if status not in allowed:
        raise ValueError("Invalid status for eventType")
    action_id = hashlib.sha256(f"SAM\n{source_id}".encode()).hexdigest()
    event_id = hashlib.sha256(f"{action_id}\n{version}".encode()).hexdigest()
    occurred = timestamp(data)
    payload = {
        "source": "SAM", "sourceId": source_id, "actionId": action_id,
        "eventId": event_id, "eventType": event_type, "version": version,
        "recipientId": recipient, "status": status, "occurredAt": occurred,
        "deepLink": detail_url(url_template, source_id),
    }
    if event_type == "Created":
        currency = required_text(data, "currency", 3).upper()
        if currency != "INR":
            raise ValueError("Only INR is supported in this PoC")
        raw_amount = data.get("amount")
        if not isinstance(raw_amount, str) or not re.fullmatch(r"[0-9]{1,12}(\.[0-9]{1,2})?", raw_amount):
            raise ValueError("amount must be a decimal string with up to 12 whole digits and 2 decimal places")
        try:
            amount = Decimal(raw_amount)
            if amount <= 0:
                raise ValueError("amount must be greater than zero")
        except InvalidOperation:
            raise ValueError("Invalid amount") from None
        priority = data.get("priority", "Normal")
        if priority not in ("Low", "Normal", "High"):
            raise ValueError("priority must be Low, Normal or High")
        payload.update(subject=required_text(data, "title", 250),
                       description=required_text(data, "justification", 2000),
                       department=required_text(data, "department", 100),
                       sender=required_text(data, "requestedBy", 254),
                       amount=format(amount, ".2f"), currency=currency,
                       priority=priority, receivedAt=occurred)
    return ("ingress-sam" if event_type == "Created" else "status-update"), payload
