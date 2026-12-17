import json
import logging

import azure.functions as func

from common.database import save_notification
from common.servicebus import queue_sender, publish
from sam.decision_handler import handle_decision
from sam.decision_payload import is_decision


sam_normalizer_bp = func.Blueprint()


def normalize_sam(data):

    if not isinstance(data, dict):
        raise ValueError("Invalid SAM message")

    if data.get("sourceSystem") != "SAM":
        raise ValueError("Invalid SAM source")

    if data.get("eventType") != "RequestCreated":
        raise ValueError("Unsupported SAM event type")

    if data.get("status") != "Pending":
        raise ValueError("Invalid SAM request status")

    action_id = (data.get("actionId") or "").strip()
    event_id = (data.get("eventId") or "").strip()

    source_record_id = (
        data.get("sourceRecordId") or ""
    ).strip()

    approver_email = (
        data.get("approverEmail") or ""
    ).strip().lower()

    title = (data.get("title") or "").strip()
    deep_link = (data.get("deepLink") or "").strip()

    if not all([
        action_id,
        event_id,
        source_record_id,
        approver_email,
        title,
        deep_link
    ]):
        raise ValueError(
            "Required SAM notification fields missing"
        )

    priority = data.get("priority", "Medium")

    if priority == "Normal":
        priority = "Medium"

    # Build the notification description
    message = "\n".join([
        f"Reference: {data.get('referenceNumber', '')}",
        f"Requester: {data.get('requesterName', '')}",
        f"Department: {data.get('department', '')}",
        f"Amount: {data.get('currency', '')} "
        f"{data.get('amount', '')}",
        f"Description: {data.get('description', '')}"
    ])

    return {
        "source_app": "SAM",
        "event_id": event_id,
        "source_record_id": source_record_id,
        "recipient_email": approver_email,
        "title": title,
        "message": message,
        "priority": priority,
        "redirect_url": deep_link,
        "payload": data
    }


@sam_normalizer_bp.function_name(
    name="SAMNormalizer"
)
@sam_normalizer_bp.service_bus_queue_trigger(
    arg_name="msg",
    queue_name="ingress-sam",
    connection="ServiceBusConnection"
)
def sam_normalizer(
    msg: func.ServiceBusMessage
) -> None:

    logging.info(
        "SAMNormalizer started. MessageId=%s",
        msg.message_id
    )

    try:

        # Step 1: Read Service Bus message
        data = json.loads(
            msg.get_body().decode("utf-8")
        )

        # Approved / rejected: update the approver's item and notify the requester
        if is_decision(data):
            handle_decision(data)
            logging.info("SAMNormalizer completed successfully (decision)")
            return

        # Step 2: Normalize SAM notification
        notification = normalize_sam(data)

        # Step 3: Insert notification and outbox
        # in a single SQL transaction
        result = save_notification(**notification)

        logging.info(
            "SAM SQL save completed. "
            "NotificationId=%s OutboxCount=%s Created=%s",
            result["notificationId"],
            len(result["outboxes"]),
            result["created"]
        )

        # Step 4: Publish each pending outbox immediately
        # after the successful SQL commit.
        for outbox in result["outboxes"]:

            if outbox["outboxStatus"] != "Pending":

                logging.info(
                    "SAM notification publishing skipped. "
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
                "sourceApp": "SAM",
                "channel": outbox["channel"]
            }

            with queue_sender("notify-teams") as sender:

                publish(sender, notification_event)

            logging.info(
                "SAM Teams notification event published. "
                "OutboxId=%s Channel=%s",
                outbox["outboxId"],
                outbox["channel"]
            )

        logging.info(
            "SAMNormalizer completed successfully"
        )

    except Exception:

        logging.exception(
            "SAMNormalizer failed. MessageId=%s",
            msg.message_id
        )

        # Allow Service Bus to retry the message
        raise