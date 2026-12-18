import os
import json
import logging

from functools import lru_cache
from urllib.parse import quote, urlencode
from uuid import UUID

import requests
from azure.identity import ClientSecretCredential


@lru_cache(maxsize=1)
def get_graph_credential():

    return ClientSecretCredential(
        tenant_id=os.environ["TEAMS_TENANT_ID"],
        client_id=os.environ["TEAMS_CLIENT_ID"],
        client_secret=os.environ["TEAMS_CLIENT_SECRET"]
    )


def get_graph_token():

    credential = get_graph_credential()

    return credential.get_token(
        "https://graph.microsoft.com/.default"
    ).token


def build_uai_deep_link(notification_id):

    teams_app_id = os.environ["TEAMS_APP_ID"]

    entity_id = os.environ.get(
        "TEAMS_TAB_ENTITY_ID",
        "uai-inbox"
    )

    context = {
        "subEntityId": str(notification_id)
    }

    query = urlencode({
        "context": json.dumps(context)
    })

    return (
        "https://teams.microsoft.com/l/entity/"
        f"{quote(teams_app_id, safe='')}/"
        f"{quote(entity_id, safe='')}?"
        f"{query}"
    )


def send_activity(record):

    source = record["SourceApp"]

    if source not in ("Outlook", "SAM"):
        raise ValueError(
            "Unsupported Teams Activity source"
        )

    recipient_id = str(
        UUID(str(record["EntraObjectId"]))
    )

    notification_id = str(
        record["NotificationId"]
    )

    outbox_id = int(record["OutboxId"])

    title = (
        record.get("Title") or "New action required"
    )[:150]

    deep_link = build_uai_deep_link(
        notification_id
    )

    payload = {
        "topic": {
            "source": "text",
            "value": "Unified Action Inbox",
            "webUrl": deep_link
        },
        "activityType": "actionRequired",
        "chainId": outbox_id,
        "previewText": {
            "content": title
        },
        "templateParameters": [
            {
                "name": "source",
                "value": source
            },
            {
                "name": "title",
                "value": title
            }
        ]
    }

    access_token = get_graph_token()

    url = (
        "https://graph.microsoft.com/v1.0/users/"
        f"{recipient_id}/teamwork/"
        "sendActivityNotification"
    )

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json"
    }

    logging.info(
        "Sending Teams Activity. "
        "Source=%s OutboxId=%s",
        source,
        outbox_id
    )

    response = requests.post(
        url,
        headers=headers,
        json=payload,
        timeout=(10, 30)
    )

    if response.status_code != 204:

        try:
            error = response.json().get("error", {})
        except ValueError:
            error = {}

        logging.error(
            "Teams Activity failed. "
            "OutboxId=%s HTTPStatus=%s RequestId=%s "
            "GraphCode=%s GraphMessage=%s",
            outbox_id,
            response.status_code,
            response.headers.get("request-id"),
            error.get("code"),
            str(error.get("message"))[:300]
        )

        raise RuntimeError(
            f"Teams Graph HTTP {response.status_code}"
        )

    logging.info(
        "Teams Activity sent successfully. "
        "OutboxId=%s Source=%s",
        outbox_id,
        source
    )

    # Graph returns HTTP 204 without a message ID.
    return None