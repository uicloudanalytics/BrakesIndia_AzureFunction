"""What SAMNormalizer does with an approved / rejected request.

1. SQL: the approver's notification becomes Approved / Rejected (UAI shows it completed and read).
2. SQL: the requester gets a notification of their own, with a Teams alert row in the outbox.
3. Each pending alert is published to notify-teams, so TeamsNotificationRouter delivers it.
"""
import logging

from common.database import save_notification
from common.servicebus import publish, queue_sender
from sam.decision_db import mark_decided

NO_USER = "No active UAI user found"


def requester_notification(data):
    """The requester's notification, as keyword arguments for save_notification."""
    decision = data["status"]
    decided_by = data.get("decidedByName") or data.get("approverName")
    lines = [f"Reference: {data['referenceNumber']}", f"Decision: {decision}"]
    if decided_by:
        lines.append(f"Decided by: {decided_by}")
    if data.get("amount"):
        lines.append(f"Amount: {data.get('currency', '')} {data['amount']}".replace("  ", " "))
    if data.get("comments"):
        lines.append(f"Comments: {data['comments']}")

    return {
        "source_app": "SAM",
        "event_id": data["eventId"],
        "source_record_id": data["sourceRecordId"],
        "recipient_email": data["requesterEmail"],
        "title": f"{data['referenceNumber']} {decision.lower()}: {data['title']}"[:255],
        "message": "\n".join(lines),
        "priority": data["priority"],
        "redirect_url": data["deepLink"],
        # status = the decision, so UAI shows it as completed with the outcome; sender = who decided
        "payload": {**data, "sender": decided_by or "", "completedDate": data["occurredAt"]},
    }


def publish_pending(result, action_id):
    """Hand every Pending alert row to TeamsNotificationRouter through notify-teams."""
    for outbox in result["outboxes"]:
        if outbox["outboxStatus"] != "Pending":
            logging.info("Teams alert publishing skipped. OutboxId=%s Status=%s", outbox["outboxId"], outbox["outboxStatus"])
            continue
        with queue_sender("notify-teams") as sender:
            publish(sender, {
                "actionId": action_id,
                "eventId": f"notification-{outbox['outboxId']}",
                "notificationId": result["notificationId"],
                "outboxId": outbox["outboxId"],
                "sourceApp": "SAM",
                "channel": outbox["channel"],
            })
        logging.info("Teams alert event published. OutboxId=%s Channel=%s", outbox["outboxId"], outbox["channel"])


def handle_decision(data):
    """Process one validated approved / rejected event (safe to repeat: Service Bus may deliver it twice)."""
    marked = mark_decided(
        data["sourceRecordId"], data["approverEmail"], data["eventId"],
        data["status"], data.get("comments", ""), data["occurredAt"],
    )
    logging.info("Approver notifications marked %s: %s", data["status"], marked)

    try:
        result = save_notification(**requester_notification(data))
    except ValueError as exc:
        if str(exc).startswith(NO_USER):
            # the requester is not a UAI user: there is nobody to notify, and a retry would not change that
            logging.warning("Requester has no UAI account; notification skipped. %s", exc)
            return
        raise

    logging.info("Requester notification saved. NotificationId=%s Created=%s", result["notificationId"], result["created"])
    publish_pending(result, data["actionId"])
