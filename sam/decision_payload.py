"""Approved / rejected events from SAM.

They enter through the same door as new requests (SAMConnector -> ingress-sam). Validation lives here, not in
payload.py, so the RequestCreated validation stays exactly as it is.
"""
import hashlib
from uuid import UUID

from sam.payload import detail_url, required_text, validate_email, validate_timestamp

DECISIONS = {"RequestApproved": "Approved", "RequestRejected": "Rejected"}
INGRESS_QUEUE = "ingress-sam"


def is_decision(data):
    return isinstance(data, dict) and data.get("eventType") in DECISIONS


def _text(data, key, limit):
    value = data.get(key)
    return value.strip()[:limit] if isinstance(value, str) else ""


def _priority(value):
    # SAM may send Normal / Critical; the notification table accepts Low / Medium / High.
    return {"Low": "Low", "Normal": "Medium", "Medium": "Medium", "High": "High", "Critical": "High"}.get(value, "Medium")


def prepare_decision_event(data, url_template):
    """Validate an approved / rejected event. Returns (queue, payload)."""
    if not isinstance(data, dict):
        raise ValueError("Invalid JSON payload")
    if data.get("sourceSystem") != "SAM":
        raise ValueError("Invalid sourceSystem")

    try:
        source_record_id = str(UUID(required_text(data, "sourceRecordId", 36)))
    except ValueError:
        raise ValueError("Invalid sourceRecordId") from None

    event_type = required_text(data, "eventType")
    if event_type not in DECISIONS:
        raise ValueError("Unsupported SAM eventType")

    status = required_text(data, "status")
    if status != DECISIONS[event_type]:
        raise ValueError(f"{event_type} requires {DECISIONS[event_type]} status")

    version = data.get("version")
    if type(version) is not int or version < 2:
        raise ValueError("Invalid version")

    # same action id as the request's creation event; the event id differs because the version differs
    action_id = hashlib.sha256(f"SAM\n{source_record_id}".encode("utf-8")).hexdigest()
    event_id = hashlib.sha256(f"{action_id}\n{version}".encode("utf-8")).hexdigest()

    amount = data.get("amount")
    payload = {
        "actionId": action_id,
        "eventId": event_id,
        "sourceSystem": "SAM",
        "sourceRecordId": source_record_id,
        "referenceNumber": required_text(data, "referenceNumber", 100),
        "eventType": event_type,
        "status": status,
        "version": version,
        "requesterEmail": validate_email(data, "requesterEmail"),
        "approverEmail": validate_email(data, "approverEmail"),
        "requesterName": _text(data, "requesterName", 200),
        "approverName": _text(data, "approverName", 200),
        "decidedByName": _text(data, "decidedByName", 200),
        "comments": _text(data, "comments", 1000),
        "title": required_text(data, "title", 250),
        "amount": "" if amount is None or isinstance(amount, bool) else str(amount),
        "currency": _text(data, "currency", 3).upper(),
        "department": _text(data, "department", 200),
        "priority": _priority(data.get("priority")),
        "occurredAt": validate_timestamp(data.get("occurredAt"), "occurredAt"),
        "deepLink": detail_url(url_template, source_record_id),
    }
    return INGRESS_QUEUE, payload
