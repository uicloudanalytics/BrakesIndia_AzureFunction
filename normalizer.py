"""SAMNormalizer logic in one file: validate -> normalize -> (optional Graph lookup) -> save to SQL Server.

Used by the `sam_normalizer` queue reader in function_app.py.

The incoming message is the SAM event JSON that SAMIngestion publishes: sourceRecordId, referenceNumber,
eventType, status, version, requesterId/approverId (+ Email, Name), title, amount, currency, department,
priority, dueDate, deepLink, occurredAt. The unique EventId is NOT in the JSON: SAMIngestion sends it as
the Service Bus message id.
"""

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from typing import Any

SOURCE_APP = "SAM"
EVENT_TYPES = {"RequestCreated", "RequestApproved", "RequestRejected"}
STATUSES = {"Pending", "Approved", "Rejected"}

# Field name -> accepted type(s). Same contract as the SAM API's event.
REQUIRED_FIELDS: dict[str, Any] = {
    "sourceSystem": str,
    "sourceRecordId": str,
    "referenceNumber": str,
    "eventType": str,
    "status": str,
    "version": int,
    "requesterId": str,
    "approverId": str,
    "title": str,
    "amount": (int, float),
    "currency": str,
    "department": str,
    "priority": str,
    "dueDate": str,
    "deepLink": str,
    "occurredAt": str,
}

# The Notifications.Priority check constraint allows only High / Medium / Low.
PRIORITY_MAP = {"Low": "Low", "Normal": "Medium", "High": "High", "Critical": "High"}


class InvalidEvent(ValueError):
    """The message is not a valid SAM event."""


class DuplicateNotification(Exception):
    """This (SourceApp, EventId) was already stored: the message is a replay and must not be stored again."""


# =============================================================================================
# 1. Validation and normalization (pure logic)
# =============================================================================================

def parse_event(raw: bytes) -> dict:
    """Deserialize and validate the mandatory fields; raises InvalidEvent when not acceptable."""
    try:
        event = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise InvalidEvent("Message body is not valid JSON.") from exc
    if not isinstance(event, dict):
        raise InvalidEvent("Message body must be a JSON object.")

    for name, expected in REQUIRED_FIELDS.items():
        value = event.get(name)
        # bool is a subclass of int; reject it for numeric fields.
        if value is None or isinstance(value, bool) or not isinstance(value, expected):
            raise InvalidEvent(f"Field '{name}' is missing or has the wrong type.")
        if isinstance(value, str) and not value.strip():
            raise InvalidEvent(f"Field '{name}' must not be empty.")

    if event["sourceSystem"] != SOURCE_APP:
        raise InvalidEvent("Unsupported sourceSystem.")
    if event["eventType"] not in EVENT_TYPES:
        raise InvalidEvent("Unsupported eventType.")
    if event["status"] not in STATUSES:
        raise InvalidEvent("Unsupported status.")
    if event["version"] < 1:
        raise InvalidEvent("version must be 1 or greater.")
    return event


def _safe_link(link: str) -> str | None:
    """The link to store as RedirectUrl: only an https link (and, if DEEPLINK_ALLOWED_HOSTS is set, one on an allowed
    host). Anything else is stored as NULL. A bad link never rejects the message: the notification still goes out."""
    parsed = urllib.parse.urlparse(link)
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    allowed = [h.strip().lower() for h in os.environ.get("DEEPLINK_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if allowed and parsed.hostname.lower() not in allowed:
        return None
    return link


def _email(event: dict, role: str) -> str:
    """requester / approver email. SAM identifies people by sign-in email (the *Id fields hold it too)."""
    return (event.get(f"{role}Email") or event[f"{role}Id"]).strip().lower()


def recipient_email(event: dict) -> str:
    """Who is notified: the approver when a request is created, the requester when it is decided."""
    return _email(event, "approver" if event["eventType"] == "RequestCreated" else "requester")


def normalize_event(event: dict, event_id: str, correlation_id: str | None, recipient_object_id: str | None) -> dict:
    """The standard UAI notification structure.

    recipient_object_id is the Entra object id when it could be resolved; otherwise the email is used,
    because Notifications.RecipientUserId is required.
    """
    created = event["eventType"] == "RequestCreated"
    requester, approver = _email(event, "requester"), _email(event, "approver")
    requester_name = event.get("requesterName") or requester
    approver_name = event.get("approverName") or approver
    ref, title = event["referenceNumber"], event["title"]

    if created:
        subject = f"New sanction approval request: {ref}"
        message = (
            f"{requester_name} submitted \"{title}\" ({event['department']}, {event['currency']} "
            f"{event['amount']:,.2f}, {event['priority']} priority) for your approval. "
            f"Due {event['dueDate'][:10]}."
        )
    else:
        verdict = "approved" if event["status"] == "Approved" else "rejected"
        subject = f"Sanction request {verdict}: {ref}"
        message = f"Your request \"{title}\" ({ref}) was {verdict} by {approver_name}."

    recipient = recipient_email(event)
    return {
        "eventId": event_id,
        "sourceApp": SOURCE_APP,
        "sourceRecordId": ref,  # the readable reference; the request's GUID is kept in payload.requestId
        "recipientUserId": recipient_object_id or recipient,
        "recipientEmail": recipient,
        "title": subject[:255],
        "message": message,
        "priority": PRIORITY_MAP.get(event["priority"], "Medium"),
        "redirectUrl": _safe_link(event["deepLink"]),
        "payload": {
            "requestType": "Sanction Approval",
            "status": event["status"],
            "eventType": event["eventType"],
            "version": event["version"],
            "requestId": event["sourceRecordId"],
            "referenceNumber": ref,
            "requester": {"email": requester, "name": event.get("requesterName")},
            "approver": {"email": approver, "name": event.get("approverName")},
            "department": event["department"],
            "amount": event["amount"],
            "currency": event["currency"],
            "dueDate": event["dueDate"],
            "occurredAt": event["occurredAt"],
            "correlationId": correlation_id,
            "original": event,  # the incoming message, unchanged
        },
    }


# =============================================================================================
# 2. Optional: Entra object id from the email, through Microsoft Graph
# =============================================================================================

_object_id_cache: dict[str, str | None] = {}


def resolve_object_id(email: str) -> str | None:
    """Entra object id for an email/UPN, or None if it cannot be resolved.

    Needs GRAPH_TENANT_ID / GRAPH_CLIENT_ID / GRAPH_CLIENT_SECRET (an app registration with the Graph
    application permission User.Read.All). Without them it returns None and the email is used instead.
    A user that does not exist gives None; any other Graph failure is raised, so Service Bus retries.
    """
    key = email.strip().lower()
    if key in _object_id_cache:
        return _object_id_cache[key]

    tenant = os.environ.get("GRAPH_TENANT_ID")
    client = os.environ.get("GRAPH_CLIENT_ID")
    secret = os.environ.get("GRAPH_CLIENT_SECRET")
    if not (tenant and client and secret):
        logging.info("Graph is not configured; the recipient is identified by email.")
        return None

    from azure.identity import ClientSecretCredential

    token = ClientSecretCredential(tenant, client, secret).get_token("https://graph.microsoft.com/.default").token
    url = f"https://graph.microsoft.com/v1.0/users/{urllib.parse.quote(key)}?$select=id"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - fixed https host
            object_id = json.loads(response.read()).get("id")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        logging.warning("No Entra user found for %s", key)
        object_id = None
    _object_id_cache[key] = object_id
    return object_id


# =============================================================================================
# 3. SQL Server (pyodbc, parameterized SQL only). The tables already exist and are not changed here.
# =============================================================================================

def schema_name() -> str:
    """Schema of Notifications / NotificationOutbox. Defaults to sh_uai; set UAI_SCHEMA=dbo if they live in dbo."""
    name = os.environ.get("UAI_SCHEMA", "sh_uai")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):  # it is placed into SQL text, so keep it strict
        raise RuntimeError("UAI_SCHEMA must be a plain SQL identifier.")
    return name


def _installed_driver(connection_string: str, installed: list[str]) -> str:
    """If the named ODBC driver is not installed on this host (Azure has Driver 18, a laptop may have 17), use the
    newest "ODBC Driver NN for SQL Server" that is, so the same SQL_CONNECTION_STRING works in both places."""
    match = re.search(r"(?i)driver\s*=\s*\{([^}]*)\}", connection_string)
    if not match or match.group(1) in installed:
        return connection_string
    modern = sorted((d for d in installed if re.fullmatch(r"ODBC Driver \d+ for SQL Server", d)),
                    key=lambda d: int(re.search(r"\d+", d).group()))
    if not modern:
        return connection_string
    return connection_string[: match.start(1)] + modern[-1] + connection_string[match.end(1):]


@contextmanager
def connection():
    """One connection per unit of work. Commits on success and rolls back on any error."""
    connection_string = os.environ.get("SQL_CONNECTION_STRING", "").strip()
    if not connection_string:
        raise RuntimeError("SQL_CONNECTION_STRING is not configured.")
    import pyodbc  # imported here so the HTTP function still starts if the SQL driver is unavailable

    connection_string = _installed_driver(connection_string, pyodbc.drivers())
    conn = pyodbc.connect(connection_string, autocommit=False, timeout=15)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _is_unique_violation(exc: Exception) -> bool:
    text = " ".join(str(a) for a in exc.args)
    return "2627" in text or "2601" in text  # unique constraint / unique index violation


def save_notification(cur, schema: str, n: dict) -> str:
    """Insert the notification, then its Teams outbox row. The caller owns the transaction.

    NotificationId is generated by SQL Server (NEWSEQUENTIALID) and read back with OUTPUT.
    The outbox row takes the table defaults (Channel Teams, Status Pending, AttemptCount 0).
    Raises DuplicateNotification when the event was already stored.
    """
    if cur.execute(
        f"SELECT 1 FROM {schema}.Notifications WHERE SourceApp = ? AND EventId = ?", n["sourceApp"], n["eventId"]
    ).fetchone():
        raise DuplicateNotification

    import pyodbc

    try:
        row = cur.execute(
            f"""INSERT INTO {schema}.Notifications
                  (EventId, SourceApp, SourceRecordId, RecipientUserId, RecipientEmail,
                   Title, Message, Priority, RedirectUrl, Payload)
                OUTPUT INSERTED.NotificationId
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            n["eventId"], n["sourceApp"], n["sourceRecordId"], n["recipientUserId"], n["recipientEmail"],
            n["title"], n["message"], n["priority"], n["redirectUrl"], json.dumps(n["payload"]),
        ).fetchone()
    except pyodbc.IntegrityError as exc:
        if _is_unique_violation(exc):  # two copies of the same message raced past the check above
            raise DuplicateNotification from exc
        raise

    notification_id = str(row[0])
    cur.execute(f"INSERT INTO {schema}.NotificationOutbox (NotificationId) VALUES (?)", notification_id)
    return notification_id


# =============================================================================================
# 4. One message, start to finish (called by the queue reader in function_app.py)
# =============================================================================================

def process_message(body: bytes, event_id: str | None, correlation_id: str | None) -> dict:
    """Validate, normalize and store ONE message. Returns {"result": "stored" | "duplicate", ...}.

    Raises InvalidEvent for a message that can never succeed (it is dead-lettered by the caller) and any
    other exception for a failure worth retrying (the caller abandons the message so Service Bus redelivers it).
    """
    if not event_id:
        raise InvalidEvent("Message has no message id (the SAM outbox EventId).")
    event = parse_event(body)
    object_id = resolve_object_id(recipient_email(event))  # Graph; kept out of the transaction
    notification = normalize_event(event, event_id, correlation_id, object_id)
    if os.environ.get("LOG_PAYLOAD", "").lower() == "true":  # debugging only: has amounts and titles
        logging.info("Normalized notification: %s", json.dumps(notification))

    try:
        with connection() as conn:  # both inserts commit together, or neither does
            notification_id = save_notification(conn.cursor(), schema_name(), notification)
    except DuplicateNotification:
        return {"result": "duplicate", "reference": event["referenceNumber"], "eventType": event["eventType"]}
    return {
        "result": "stored", "notificationId": notification_id, "reference": event["referenceNumber"],
        "eventType": event["eventType"], "recipient": notification["recipientUserId"],
    }
