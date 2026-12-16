import json
import logging

import azure.functions as func

from common.database import save_notification
from common.servicebus import queue_sender, publish


outlook_normalizer_bp = func.Blueprint()


def normalize_outlook(data):

    action_id = (data.get("actionId") or "").strip()
    mailbox = (data.get("mailbox") or "").strip().lower()

    if data.get("source") != "Outlook":
        raise ValueError("Invalid Outlook source")

    if not action_id or not mailbox:
        raise ValueError(
            "Outlook message requires actionId and mailbox"
        )

    title = (data.get("subject") or "").strip()

    return {
        "source_app": "Outlook",
        "event_id": action_id,
        "source_record_id": data.get("sourceId"),
        "recipient_email": mailbox,
        "title": title or "(No subject)",
        "message": data.get("description") or "",
        "priority": "Medium",
        "redirect_url": data.get("deepLink"),
        "payload": data
    }


@outlook_normalizer_bp.function_name(
    name="OutlookNormalizer"
)
@outlook_normalizer_bp.service_bus_queue_trigger(
    arg_name="msg",
    queue_name="ingress-outlook",
    connection="ServiceBusConnection"
)
def outlook_normalizer(
    msg: func.ServiceBusMessage
) -> None:

    logging.info(
        "OutlookNormalizer started. MessageId=%s",
        msg.message_id
    )

    try:

        # Step 1: Read Service Bus message
        data = json.loads(
            msg.get_body().decode("utf-8")
        )

        # Step 2: Normalize Outlook payload
        notification = normalize_outlook(data)

        # Step 3: Save notification and outbox
        # in a single SQL transaction
        result = save_notification(**notification)

        logging.info(
            "Outlook SQL save completed. "
            "NotificationId=%s OutboxCount=%s Created=%s",
            result["notificationId"],
            len(result["outboxes"]),
            result["created"]
        )

        # Step 4: Publish each pending outbox
        # after successful SQL commit.
        for outbox in result["outboxes"]:

            if outbox["outboxStatus"] != "Pending":

                logging.info(
                    "Notification publishing skipped. "
                    "OutboxId=%s Status=%s",
                    outbox["outboxId"],
                    outbox["outboxStatus"]
                )

                continue

            notification_event = {
                "actionId": data["actionId"],
                "eventId": f"notification-{outbox['outboxId']}",
                "notificationId": result["notificationId"],
                "outboxId": outbox["outboxId"],
                "sourceApp": "Outlook",
                "channel": outbox["channel"]
            }

            with queue_sender("notify-teams") as sender:

                publish(sender, notification_event)

            logging.info(
                "Teams notification event published. "
                "OutboxId=%s Channel=%s",
                outbox["outboxId"],
                outbox["channel"]
            )

        logging.info(
            "OutlookNormalizer completed successfully"
        )

    except Exception:

        logging.exception(
            "OutlookNormalizer failed. MessageId=%s",
            msg.message_id
        )

        # Allow Service Bus to retry the message.
        raise