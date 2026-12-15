"""Outlook ('UAI - Important Actions') connector helpers for BrakesIndia_AzureFunction.

Uses only Python stdlib + azure-identity so no extra packages are needed in requirements.txt.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

from azure.identity import ClientSecretCredential, DefaultAzureCredential

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
PRIORITY_MAP = {"high": "High", "normal": "Medium", "low": "Low"}


def _graph_token() -> str:
    tenant = os.environ.get("GRAPH_TENANT_ID", "").strip()
    client = os.environ.get("GRAPH_CLIENT_ID", "").strip()
    secret = os.environ.get("GRAPH_CLIENT_SECRET", "").strip()
    if tenant and client and secret:
        cred = ClientSecretCredential(tenant, client, secret)
    else:
        cred = DefaultAzureCredential()
    return cred.get_token("https://graph.microsoft.com/.default").token


def _http_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: int = 20,
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Accept": "application/json", **(headers or {})}
    if body is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        raw = resp.read()
        return json.loads(raw) if raw else {}


def fetch_target_users(token: str) -> list[str]:
    """Discover users dynamically from UAI /api/notifications/sync-users and/or an Entra Group."""
    users: set[str] = set()

    sync_url = os.environ.get("UAI_SYNC_USERS_URL", "").strip()
    ingest_key = os.environ.get("UAI_INGEST_API_KEY", "").strip()
    if sync_url and ingest_key:
        data = _http_json("GET", sync_url, headers={"X-API-Key": ingest_key})
        for email in data.get("users", []):
            if isinstance(email, str) and email.strip():
                users.add(email.strip().lower())

    group_id = os.environ.get("OUTLOOK_GROUP_ID", "").strip()
    if group_id:
        next_url: str | None = (
            f"{GRAPH_BASE}/groups/{urllib.parse.quote(group_id)}/members"
            "?$select=mail,userPrincipalName&$top=100"
        )
        while next_url:
            page = _http_json("GET", next_url, headers={"Authorization": f"Bearer {token}"})
            for m in page.get("value", []):
                addr = (m.get("mail") or m.get("userPrincipalName") or "").strip().lower()
                if addr:
                    users.add(addr)
            next_url = page.get("@odata.nextLink")

    for extra in os.environ.get("OUTLOOK_SYNC_USERS", "").split(","):
        if extra.strip():
            users.add(extra.strip().lower())

    return sorted(users)


def _find_folder_id(token: str, user_email: str, folder_name: str) -> str | None:
    escaped = folder_name.replace("'", "''")
    query = urllib.parse.urlencode({"$filter": f"displayName eq '{escaped}'", "$select": "id,displayName"})
    url = f"{GRAPH_BASE}/users/{urllib.parse.quote(user_email)}/mailFolders?{query}"
    data = _http_json("GET", url, headers={"Authorization": f"Bearer {token}"})
    folders = data.get("value", [])
    return folders[0]["id"] if folders else None


def _list_active_subscriptions(token: str) -> dict[str, dict[str, Any]]:
    """Map resource path -> subscription dict for existing Graph mail subscriptions."""
    by_resource: dict[str, dict[str, Any]] = {}
    next_url: str | None = f"{GRAPH_BASE}/subscriptions"
    while next_url:
        page = _http_json("GET", next_url, headers={"Authorization": f"Bearer {token}"})
        for sub in page.get("value", []):
            res = (sub.get("resource") or "").lower()
            if res:
                by_resource[res] = sub
        next_url = page.get("@odata.nextLink")
    return by_resource


def ensure_outlook_subscriptions() -> dict[str, int]:
    """Create or renew Graph change-notification subscriptions for all target users."""
    webhook_url = os.environ["OUTLOOK_WEBHOOK_URL"].strip()
    folder_name = os.environ.get("OUTLOOK_FOLDER_NAME", "UAI - Important Actions").strip()
    client_state = os.environ.get("OUTLOOK_WEBHOOK_SECRET", "").strip()

    token = _graph_token()
    users = fetch_target_users(token)
    if not users:
        logging.info("OutlookSubscriptionManager: no target users discovered.")
        return {"users": 0, "created": 0, "renewed": 0}

    existing = _list_active_subscriptions(token)
    expires = (datetime.now(timezone.utc) + timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
    created = 0
    renewed = 0

    for user_email in users:
        try:
            folder_id = _find_folder_id(token, user_email, folder_name)
            if not folder_id:
                continue
            resource = f"users/{user_email}/mailFolders/{folder_id}/messages"
            sub = existing.get(resource.lower())
            if sub:
                _http_json(
                    "PATCH",
                    f"{GRAPH_BASE}/subscriptions/{sub['id']}",
                    headers={"Authorization": f"Bearer {token}"},
                    payload={"expirationDateTime": expires},
                )
                renewed += 1
            else:
                payload: dict[str, Any] = {
                    "changeType": "created",
                    "notificationUrl": webhook_url,
                    "resource": resource,
                    "expirationDateTime": expires,
                }
                if client_state:
                    payload["clientState"] = client_state
                _http_json(
                    "POST",
                    f"{GRAPH_BASE}/subscriptions",
                    headers={"Authorization": f"Bearer {token}"},
                    payload=payload,
                )
                created += 1
        except Exception:
            logging.warning("Failed ensuring Outlook subscription for %s", user_email, exc_info=True)

    logging.info(
        "OutlookSubscriptionManager users=%d created=%d renewed=%d",
        len(users), created, renewed,
    )
    return {"users": len(users), "created": created, "renewed": renewed}


def parse_webhook_notifications(raw: bytes) -> list[dict[str, str]]:
    """Extract {userEmail, messageId} items from a Graph webhook notification payload."""
    expected_state = os.environ.get("OUTLOOK_WEBHOOK_SECRET", "").strip()
    body = json.loads(raw)
    events: list[dict[str, str]] = []

    for item in body.get("value", []):
        if expected_state and item.get("clientState") != expected_state:
            logging.warning("Rejected Graph webhook item with invalid clientState")
            continue
        resource = item.get("resource") or ""
        # Expected: users/{userEmail}/mailFolders/{folderId}/messages/{messageId}
        parts = [p for p in resource.split("/") if p]
        user_email = ""
        message_id = (item.get("resourceData") or {}).get("id") or ""
        if len(parts) >= 2 and parts[0].lower() == "users":
            user_email = urllib.parse.unquote(parts[1])
        if not message_id and len(parts) >= 2 and parts[-2].lower() == "messages":
            message_id = parts[-1]
        if user_email and message_id:
            events.append({"userEmail": user_email, "messageId": message_id})
    return events


def process_outlook_message(raw: bytes) -> dict[str, Any]:
    """Fetch full mail details from Graph, normalize, and POST to UAI /api/notifications/ingest."""
    envelope = json.loads(raw)
    user_email = envelope["userEmail"]
    message_id = envelope["messageId"]

    token = _graph_token()
    select = "id,subject,bodyPreview,from,toRecipients,receivedDateTime,importance,webLink"
    url = (
        f"{GRAPH_BASE}/users/{urllib.parse.quote(user_email)}/messages/{urllib.parse.quote(message_id)}"
        f"?$select={select}"
    )
    try:
        msg = _http_json("GET", url, headers={"Authorization": f"Bearer {token}"})
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            logging.info("Outlook message %s for %s no longer exists; skipping.", message_id, user_email)
            return {"status": "skipped", "messageId": message_id}
        raise

    sender = (msg.get("from") or {}).get("emailAddress", {}).get("address", "")
    recipients = [
        r["emailAddress"]["address"]
        for r in (msg.get("toRecipients") or [])
        if (r.get("emailAddress") or {}).get("address")
    ]
    importance = str(msg.get("importance") or "normal").lower()

    ingest_payload = {
        "externalMessageId": msg["id"],
        "applicationName": "Outlook",
        "title": msg.get("subject") or "(No subject)",
        "description": msg.get("bodyPreview") or "",
        "sender": sender,
        "recipients": recipients,
        "category": "Email",
        "priority": PRIORITY_MAP.get(importance, "Medium"),
        "assignedTo": user_email,
        "receivedDate": msg.get("receivedDateTime"),
        "sourceRedirectUrl": msg.get("webLink"),
    }

    ingest_url = os.environ["UAI_INGEST_URL"].strip()
    ingest_key = os.environ["UAI_INGEST_API_KEY"].strip()
    result = _http_json(
        "POST",
        ingest_url,
        headers={"X-API-Key": ingest_key},
        payload=ingest_payload,
    )
    logging.info("OutlookNormalizer ingested message=%s user=%s created=%s", message_id, user_email, result.get("created"))
    return result
