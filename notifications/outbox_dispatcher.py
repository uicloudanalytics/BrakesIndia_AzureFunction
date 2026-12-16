import os
import logging

import azure.functions as func

from common.database import (
    db_transaction,
    MAX_OUTBOX_ATTEMPTS,
    OUTBOX_LEASE_SECONDS
)

from common.servicebus import (
    queue_sender,
    publish
)


outbox_dispatcher_bp = func.Blueprint()

BATCH_SIZE = 100


def is_bot_enabled():

    return os.getenv(
        "SAM_TEAMS_BOT_ENABLED", "false"
    ).strip().lower() == "true"


def get_pending_outboxes():

    bot_enabled = int(is_bot_enabled())

    with db_transaction() as cursor:

        # Mark expired final attempts as failed.
        # Prevent records remaining in Processing forever.

        cursor.execute("""
            UPDATE sh_uai.NotificationOutbox
            SET
                Status = 'Failed',
                ErrorMessage = 'Delivery lease expired',
                NextAttemptAt = NULL,
                UpdatedAt = SYSUTCDATETIME()
            WHERE Status = 'Processing'
              AND AttemptCount >= %s
              AND LastAttemptAt <= DATEADD(
                  SECOND,
                  %s,
                  SYSUTCDATETIME()
              )
              AND
              (
                  Channel = 'TeamsActivity'
                  OR
                  (
                      Channel = 'TeamsBot'
                      AND %s = 1
                  )
              )
        """, (
            MAX_OUTBOX_ATTEMPTS,
            -OUTBOX_LEASE_SECONDS,
            bot_enabled
        ))

        # Retrieve eligible outbox records.

        cursor.execute("""
            SELECT TOP (%s)
                o.OutboxId,
                o.Channel,
                o.Status,
                o.AttemptCount,

                CONVERT(
                    varchar(36),
                    n.NotificationId
                ) AS NotificationId,

                n.SourceApp,
                n.EventId

            FROM sh_uai.NotificationOutbox o

            INNER JOIN sh_uai.Notifications n
                ON n.NotificationId = o.NotificationId

            WHERE o.AttemptCount < %s

              AND
              (
                  o.Channel = 'TeamsActivity'
                  OR
                  (
                      o.Channel = 'TeamsBot'
                      AND %s = 1
                  )
              )

              AND
              (
                  (
                      o.Status = 'Pending'
                      AND o.CreatedAt <= DATEADD(
                          SECOND,
                          -60,
                          SYSUTCDATETIME()
                      )
                      AND
                      (
                          o.NextAttemptAt IS NULL
                          OR o.NextAttemptAt <= SYSUTCDATETIME()
                      )
                  )

                  OR

                  (
                      o.Status = 'Failed'
                      AND o.NextAttemptAt IS NOT NULL
                      AND o.NextAttemptAt <= SYSUTCDATETIME()
                  )

                  OR

                  (
                      o.Status = 'Processing'
                      AND o.LastAttemptAt <= DATEADD(
                          SECOND,
                          %s,
                          SYSUTCDATETIME()
                      )
                  )
              )

            ORDER BY o.CreatedAt, o.OutboxId

        """, (
            BATCH_SIZE,
            MAX_OUTBOX_ATTEMPTS,
            bot_enabled,
            -OUTBOX_LEASE_SECONDS
        ))

        return cursor.fetchall()


@outbox_dispatcher_bp.function_name(
    name="TeamsOutboxDispatcher"
)
@outbox_dispatcher_bp.timer_trigger(
    schedule="0 */1 * * * *",
    arg_name="timer",
    run_on_startup=False,
    use_monitor=True
)
def outbox_dispatcher(
    timer: func.TimerRequest
) -> None:

    try:

        records = get_pending_outboxes()

        if not records:

            logging.info(
                "No Teams outbox records eligible for retry"
            )

            return

        logging.info(
            "Teams outbox recovery started. Count=%s",
            len(records)
        )

        published_count = 0
        failed_count = 0

        with queue_sender("notify-teams") as sender:

            for record in records:

                outbox_id = record["OutboxId"]

                notification_event = {
                    "actionId": record["EventId"],
                    "eventId": f"notification-{outbox_id}",
                    "notificationId": record["NotificationId"],
                    "outboxId": outbox_id,
                    "sourceApp": record["SourceApp"],
                    "channel": record["Channel"]
                }

                try:

                    publish(
                        sender,
                        notification_event
                    )

                    published_count += 1

                    logging.info(
                        "Outbox recovery event published. "
                        "OutboxId=%s Channel=%s Status=%s",
                        outbox_id,
                        record["Channel"],
                        record["Status"]
                    )

                except Exception as exc:

                    failed_count += 1

                    logging.error(
                        "Outbox recovery publishing failed. "
                        "OutboxId=%s ErrorType=%s",
                        outbox_id,
                        type(exc).__name__
                    )

        logging.info(
            "Teams outbox recovery completed. "
            "Published=%s Failed=%s",
            published_count,
            failed_count
        )

    except Exception:

        logging.exception(
            "TeamsOutboxDispatcher failed"
        )

        raise