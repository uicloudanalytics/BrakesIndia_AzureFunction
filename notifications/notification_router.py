import os
import json
import logging

import azure.functions as func

from common.database import (
    db_transaction,
    claim_outbox,
    mark_outbox_sent,
    mark_outbox_failed
)


notification_router_bp = func.Blueprint()


def is_bot_enabled():

    return os.getenv(
        "SAM_TEAMS_BOT_ENABLED", "false"
    ).strip().lower() == "true"


def get_outbox_channel(outbox_id):

    with db_transaction() as cursor:

        cursor.execute("""
            SELECT Channel
            FROM sh_uai.NotificationOutbox
            WHERE OutboxId = %s
        """, (outbox_id,))

        record = cursor.fetchone()

        if not record:
            return None

        return record["Channel"]


def deliver_notification(record):

    channel = record["Channel"]

    if channel == "TeamsActivity":

        from notifications.teams_activity import (
            send_activity
        )

        return send_activity(record)

    if channel == "TeamsBot":

        from notifications.bot_client import (
            send_bot_notification
        )

        return send_bot_notification(record)

    raise ValueError("Unsupported notification channel")


@notification_router_bp.function_name(
    name="TeamsNotificationRouter"
)
@notification_router_bp.service_bus_queue_trigger(
    arg_name="msg",
    queue_name="notify-teams",
    connection="ServiceBusConnection"
)
def notification_router(
    msg: func.ServiceBusMessage
) -> None:

    logging.info(
        "TeamsNotificationRouter started. MessageId=%s",
        msg.message_id
    )

    # Step 1: Read Service Bus message

    data = json.loads(
        msg.get_body().decode("utf-8")
    )

    if not isinstance(data, dict):
        raise ValueError("Invalid notification event")

    outbox_id = data.get("outboxId")

    if type(outbox_id) is not int or outbox_id <= 0:
        raise ValueError("Invalid OutboxId")

    # Step 2: Check actual channel from SQL
    # before claiming the outbox.

    channel = get_outbox_channel(outbox_id)

    if channel is None:

        logging.warning(
            "Outbox record not found. OutboxId=%s",
            outbox_id
        )

        return

    # Preserve Bot outbox records while disabled.

    if channel == "TeamsBot" and not is_bot_enabled():

        logging.info(
            "Teams Bot delivery disabled. "
            "Outbox preserved in SQL. OutboxId=%s",
            outbox_id
        )

        return

    # Step 3: Atomically claim outbox record

    record = claim_outbox(outbox_id)

    if record is None:

        logging.info(
            "Outbox not eligible for processing. "
            "OutboxId=%s",
            outbox_id
        )

        return

    attempt_count = record["AttemptCount"]
    channel = record["Channel"]

    logging.info(
        "Outbox claimed. "
        "OutboxId=%s Channel=%s Attempt=%s",
        outbox_id,
        channel,
        attempt_count
    )

    # Step 4: Validate recipient identity

    if not record.get("EntraObjectId"):

        mark_outbox_failed(
            outbox_id,
            attempt_count,
            "Active recipient or Entra Object ID not found",
            retryable=False
        )

        logging.error(
            "Recipient identity unavailable. OutboxId=%s",
            outbox_id
        )

        return

    # Step 5: Validate notification channel

    if channel not in ("TeamsActivity", "TeamsBot"):

        mark_outbox_failed(
            outbox_id,
            attempt_count,
            "Unsupported notification channel",
            retryable=False
        )

        return

    # Step 6: Deliver notification

    try:

        teams_message_id = deliver_notification(record)

    except Exception as exc:

        # Do not store tokens, credentials or
        # sensitive HTTP response details in SQL.

        error_message = (
            f"Teams delivery failed: "
            f"{type(exc).__name__}"
        )

        updated = mark_outbox_failed(
            outbox_id,
            attempt_count,
            error_message,
            retryable=True
        )

        logging.error(
            "Teams delivery failed. "
            "OutboxId=%s Channel=%s Attempt=%s "
            "ErrorType=%s StatusUpdated=%s",
            outbox_id,
            channel,
            attempt_count,
            type(exc).__name__,
            updated
        )

        # Retry will be handled by the
        # outbox recovery dispatcher.

        return

    # Step 7: Update SQL after successful delivery

    updated = mark_outbox_sent(
        outbox_id,
        attempt_count,
        teams_message_id,
        delivered_payload=record.get("Payload") if channel == "TeamsBot" else None
    )

    if not updated:

        logging.error(
            "Teams delivery succeeded but outbox "
            "status could not be updated. OutboxId=%s",
            outbox_id
        )

        return

    logging.info(
        "Teams notification sent successfully. "
        "OutboxId=%s Channel=%s",
        outbox_id,
        channel
    )