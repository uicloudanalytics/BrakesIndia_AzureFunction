import json
import logging
import os
import urllib.request
from typing import Any

import azure.functions as func

outlook_normalizer_bp = func.Blueprint()


def to_uai_ingest_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Map an OutlookConnector Service Bus message into UAI's /api/notifications/ingest schema."""
    action_id = (data.get("actionId") or "").strip()
    mailbox = (data.get("mailbox") or "").strip().lower()
    if not action_id or not mailbox:
        raise ValueError("Outlook message requires actionId and mailbox")

    return {
        "externalMessageId": action_id,
        "applicationName": "Outlook",
        "title": (data.get("subject") or "(No subject)").strip(),
        "description": data.get("description") or "",
        "sender": data.get("sender") or "",
        "category": "Email",
        "priority": "Medium",
        "assignedTo": mailbox,
        "receivedDate": data.get("receivedAt"),
        "sourceRedirectUrl": data.get("deepLink"),
    }


def post_ingest(payload: dict[str, Any]) -> dict[str, Any]:
    ingest_url = os.environ["UAI_INGEST_URL"].strip()
    ingest_key = os.environ["UAI_INGEST_API_KEY"].strip()
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        ingest_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-API-Key": ingest_key,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
        raw = resp.read()
        return json.loads(raw) if raw else {}


@outlook_normalizer_bp.function_name(name="OutlookNormalizer")
@outlook_normalizer_bp.service_bus_queue_trigger(
    arg_name="msg",
    queue_name="ingress-outlook",
    connection="ServiceBusConnection",
)
def outlook_normalizer(msg: func.ServiceBusMessage) -> None:
    """Consume OutlookConnector events from ingress-outlook and push to UAI backend."""
    data = json.loads(msg.get_body().decode("utf-8"))
    payload = to_uai_ingest_payload(data)
    result = post_ingest(payload)
    logging.info(
        "OutlookNormalizer actionId=%s created=%s",
        payload["externalMessageId"],
        result.get("created"),
    )
