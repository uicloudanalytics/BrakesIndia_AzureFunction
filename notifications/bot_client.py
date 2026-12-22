import os
import json
import logging

from functools import lru_cache
from urllib.parse import quote

import requests
from azure.identity import ClientSecretCredential

from common.database import get_bot_conversation
from notifications.teams_activity import build_uai_deep_link

# Keep the card layout and the approve/reject verbs aligned with the backend's
# app/modules/bot/cards.py, which re-renders this card after a decision.


class BotConversationNotFound(Exception):
    """The user has not installed / opened the UAI bot yet; the outbox retries."""


@lru_cache(maxsize=1)
def _credential():
    return ClientSecretCredential(
        tenant_id=os.environ["BOT_TENANT_ID"],
        client_id=os.environ["BOT_APP_ID"],
        client_secret=os.environ["BOT_APP_PASSWORD"],
    )


def _payload_value(record, *keys):
    try:
        payload = json.loads(record.get("Payload") or "{}")
    except ValueError:
        return ""
    for key in keys:
        if payload.get(key):
            return str(payload[key])
    return ""


def build_card(record):
    notification_id = str(record["NotificationId"])
    status = _payload_value(record, "status")
    decision = status if status in ("Approved", "Rejected") else None
    approver = _payload_value(record, "approverEmail").strip().lower()
    recipient = (record.get("RecipientEmail") or "").strip().lower()
    actionable = (
        record.get("SourceApp") == "SAM" and status == "Pending"
        and bool(approver) and approver == recipient
        and _payload_value(record, "uaiStatus") != "Completed"
    )
    facts = [
        {"title": "Source", "value": record.get("SourceApp") or ""},
        {"title": "Priority", "value": record.get("Priority") or ""},
        {"title": "Reference",
         "value": _payload_value(record, "referenceId", "referenceNumber")},
        {"title": "Requested by",
         "value": _payload_value(record, "sender", "requesterName", "requesterEmail")},
    ]
    body = [
        {"type": "TextBlock", "text": decision or ("Approval required" if actionable else "Notification"),
         "weight": "Bolder", "color": {"Approved": "Good", "Rejected": "Attention"}.get(decision, "Accent")},
        {"type": "TextBlock", "text": record.get("Title") or "",
         "weight": "Bolder", "size": "Medium", "wrap": True},
        {"type": "FactSet", "facts": [f for f in facts if f["value"]]},
    ]
    if record.get("Message"):
        body.append({"type": "TextBlock", "text": record["Message"][:500],
                     "wrap": True, "isSubtle": True})
    actions = []
    if actionable:
        body.append({"type": "Input.Text", "id": "comments", "isMultiline": True,
                     "placeholder": "Comments (required)"})
        data = {"notificationId": notification_id}
        actions += [
            {"type": "Action.Execute", "title": "Approve", "verb": "approve",
             "style": "positive", "data": data},
            {"type": "Action.Execute", "title": "Reject", "verb": "reject",
             "style": "destructive", "data": data},
        ]
    url = record.get("RedirectUrl") or ""
    if url.startswith("https://"):
        actions.append({"type": "Action.OpenUrl", "title": "Open source", "url": url})
    if os.environ.get("TEAMS_APP_ID"):
        actions.append({"type": "Action.OpenUrl", "title": "Open in UAI",
                        "url": build_uai_deep_link(notification_id)})

    return {
        "type": "AdaptiveCard",
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "version": "1.4",
        "refresh": {
            "action": {
                "type": "Action.Execute", "title": "Refresh status", "verb": "refresh",
                "associatedInputs": "none", "data": {"notificationId": notification_id},
            },
        },
        "body": body,
        "actions": actions,
    }


def send_bot_notification(record):
    conversation = get_bot_conversation(record["EntraObjectId"])
    if not conversation:
        raise BotConversationNotFound("No bot conversation for user")

    service_url = conversation["ServiceUrl"]
    if not service_url.startswith("https://"):
        raise ValueError("Bot service URL must be https")

    token = _credential().get_token("https://api.botframework.com/.default").token
    activity = {
        "type": "message",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": build_card(record),
        }],
    }
    url = (f"{service_url.rstrip('/')}/v3/conversations/"
           f"{quote(conversation['ConversationId'], safe='')}/activities")

    message_id = record.get("TeamsMessageId")
    send = requests.put if message_id else requests.post
    if message_id:
        url += f"/{quote(message_id, safe='')}"
        activity["id"] = message_id
    response = send(
        url, json=activity,
        headers={"Authorization": f"Bearer {token}"},
        timeout=(10, 30),
    )
    if response.status_code not in (200, 201):
        logging.error("Bot send failed. OutboxId=%s HTTPStatus=%s",
                      record.get("OutboxId"), response.status_code)
        raise RuntimeError(f"Bot HTTP {response.status_code}")

    # The activity id lets the backend update this card after a decision.
    return message_id or response.json()["id"]
