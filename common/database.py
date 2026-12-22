
import os
import json
import hashlib
import uuid
from contextlib import contextmanager

import pymssql


def get_connection():

    return pymssql.connect(
        server=os.environ["SQL_SERVER"],
        database=os.environ["SQL_DATABASE"],
        user=os.environ["SQL_USER"],
        password=os.environ["SQL_PASSWORD"],
        port="1433",
        login_timeout=15,
        timeout=30,
        charset="UTF-8",
        encryption="require",
        as_dict=True,
        autocommit=False
    )


@contextmanager
def db_transaction():

    conn = get_connection()

    try:
        cursor = conn.cursor()

        try:
            yield cursor
            conn.commit()

        finally:
            cursor.close()

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()


def test_connection():

    with db_transaction() as cursor:

        cursor.execute("""
            SELECT
                DB_NAME() AS DatabaseName,
                SYSUTCDATETIME() AS ServerTime
        """)

        return cursor.fetchone()


def get_bot_conversation(aad_object_id):

    with db_transaction() as cursor:

        cursor.execute("""
            SELECT ConversationId, ServiceUrl
            FROM sh_uai.BotConversations
            WHERE AadObjectId = %s
        """, (str(aad_object_id).lower(),))

        return cursor.fetchone()


def get_user_by_email(cursor, email):

    email = email.strip().lower()

    cursor.execute("""
        SELECT TOP (2)
            id,
            email,
            azure_oid
        FROM dbo.[user]
        WHERE LOWER(email) = %s
          AND is_active = 1
          AND is_deleted = 0
    """, (email,))

    users = cursor.fetchall()

    if not users:
        raise ValueError(
            f"No active UAI user found for {email}"
        )

    if len(users) > 1:
        raise ValueError(
            f"Multiple UAI users found for {email}"
        )

    return users[0]


def get_outlook_recipients():
    with db_transaction() as cursor:
        cursor.execute("""
            SELECT id, email, azure_oid
            FROM dbo.[user]
            WHERE is_active = 1 AND is_deleted = 0
              AND NULLIF(LTRIM(RTRIM(email)), '') IS NOT NULL
              AND NULLIF(LTRIM(RTRIM(azure_oid)), '') IS NOT NULL
        """)
        rows = cursor.fetchall()

    recipients = []
    emails, object_ids = set(), set()
    for row in rows:
        mailbox = row["email"].strip().lower()
        try:
            recipient_id = str(uuid.UUID(str(row["azure_oid"]).strip()))
        except ValueError as exc:
            raise ValueError(f"Invalid Outlook Entra object ID for UAI user {row['id']}") from exc
        if mailbox in emails or recipient_id in object_ids:
            raise ValueError("Ambiguous Outlook user mapping: duplicate email or Entra object ID")
        emails.add(mailbox)
        object_ids.add(recipient_id)
        recipients.append({
            "user_id": str(row["id"]),
            "mailbox": mailbox,
            "recipient_id": recipient_id,
        })
    return recipients


def validate_length(value, field, max_length):

    if value is not None:
        length = len(value.encode("utf-16-le")) // 2

        if length > max_length:
            raise ValueError(
                f"{field} exceeds {max_length} characters"
            )


def save_notification(
    source_app,
    event_id,
    source_record_id,
    recipient_email,
    title,
    message,
    priority,
    redirect_url,
    payload
):

    if source_app not in ("Outlook", "SAM"):
        raise ValueError("Unsupported source application")

    if not event_id or not recipient_email or not title:
        raise ValueError("Required notification fields missing")

    if priority == "Normal":
        priority = "Medium"

    if priority not in ("Low", "Medium", "High"):
        raise ValueError("Invalid notification priority")

    recipient_email = recipient_email.strip().lower()

    validate_length(event_id, "EventId", 100)
    validate_length(title, "Title", 255)
    validate_length(recipient_email, "RecipientEmail", 255)
    validate_length(redirect_url, "RedirectUrl", 1000)

    # Outlook message identifiers can exceed
    # the SourceRecordId column size.
    # Preserve the original identifier in Payload.

    if source_record_id:
        source_record_id = str(source_record_id)

        if len(source_record_id.encode("utf-16-le")) // 2 > 100:
            source_record_id = hashlib.sha256(
                source_record_id.encode("utf-8")
            ).hexdigest()

    channels = ["TeamsActivity"]

    if (
        source_app == "SAM"
        and os.getenv(
            "SAM_TEAMS_BOT_ENABLED", "false"
        ).strip().lower() == "true"
    ):
        channels.append("TeamsBot")

    payload_json = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False
    )

    with db_transaction() as cursor:

        # Prevent duplicate notifications during
        # Service Bus retries and concurrent processing.

        cursor.execute("""
            SELECT
                NotificationId,
                RecipientUserId,
                RecipientEmail
            FROM sh_uai.Notifications
                WITH (UPDLOCK, HOLDLOCK)
            WHERE SourceApp = %s
              AND EventId = %s
        """, (source_app, event_id))

        existing = cursor.fetchone()

        if existing:

            notification_id = str(
                existing["NotificationId"]
            )

            if (
                (existing["RecipientEmail"] or "").lower()
                != recipient_email
            ):
                raise ValueError(
                    "Existing event has a different recipient"
                )

            created = False

        else:

            user = get_user_by_email(
                cursor,
                recipient_email
            )

            cursor.execute("""
                INSERT INTO sh_uai.Notifications
                (
                    EventId,
                    SourceApp,
                    SourceRecordId,
                    RecipientUserId,
                    RecipientEmail,
                    Title,
                    Message,
                    Priority,
                    RedirectUrl,
                    Payload
                )
                OUTPUT INSERTED.NotificationId
                VALUES
                (
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s
                )
            """, (
                event_id,
                source_app,
                source_record_id,
                user["id"],
                user["email"],
                title,
                message or "",
                priority,
                redirect_url,
                payload_json
            ))

            notification_id = str(
                cursor.fetchone()["NotificationId"]
            )

            created = True

        outboxes = []

        for channel in channels:

            cursor.execute("""
                SELECT
                    OutboxId,
                    Status
                FROM sh_uai.NotificationOutbox
                    WITH (UPDLOCK, HOLDLOCK)
                WHERE NotificationId = %s
                  AND Channel = %s
            """, (notification_id, channel))

            outbox = cursor.fetchone()

            if outbox:
                outbox_id = outbox["OutboxId"]
                outbox_status = outbox["Status"]

            else:
                cursor.execute("""
                    INSERT INTO sh_uai.NotificationOutbox
                    (
                        NotificationId,
                        Channel,
                        Status
                    )
                    OUTPUT INSERTED.OutboxId
                    VALUES (%s, %s, 'Pending')
                """, (notification_id, channel))

                outbox_id = cursor.fetchone()["OutboxId"]
                outbox_status = "Pending"

            outboxes.append({
                "outboxId": outbox_id,
                "outboxStatus": outbox_status,
                "channel": channel
            })

        return {
            "notificationId": notification_id,
            "created": created,
            "outboxes": outboxes
        }


MAX_OUTBOX_ATTEMPTS = 5
OUTBOX_LEASE_SECONDS = 300


def requeue_bot_card(cursor, notification_id):
    """Keep the saved activity ID so the dispatcher updates the original card."""
    cursor.execute("""
        UPDATE sh_uai.NotificationOutbox
        SET Status = 'Pending',
            AttemptCount = 0,
            NextAttemptAt = NULL,
            ErrorMessage = NULL,
            UpdatedAt = SYSUTCDATETIME()
        WHERE NotificationId = %s
          AND Channel = 'TeamsBot'
          AND Status IN ('Sent', 'Failed')
    """, (notification_id,))


def claim_outbox(outbox_id):

    with db_transaction() as cursor:

        # Atomically claim the notification.
        # Prevent concurrent processing of the same record.

        cursor.execute("""
            UPDATE sh_uai.NotificationOutbox
            SET
                Status = 'Processing',
                AttemptCount = AttemptCount + 1,
                LastAttemptAt = SYSUTCDATETIME(),
                NextAttemptAt = NULL,
                UpdatedAt = SYSUTCDATETIME()
            OUTPUT INSERTED.AttemptCount
            WHERE OutboxId = %s
              AND AttemptCount < %s
              AND
              (
                  (
                      Status = 'Pending'
                      AND
                      (
                          NextAttemptAt IS NULL
                          OR NextAttemptAt <= SYSUTCDATETIME()
                      )
                  )
                  OR
                  (
                      Status = 'Failed'
                      AND NextAttemptAt IS NOT NULL
                      AND NextAttemptAt <= SYSUTCDATETIME()
                  )
                  OR
                  (
                      Status = 'Processing'
                      AND LastAttemptAt <= DATEADD(
                          SECOND,
                          %s,
                          SYSUTCDATETIME()
                      )
                  )
              )
        """, (
            outbox_id,
            MAX_OUTBOX_ATTEMPTS,
            -OUTBOX_LEASE_SECONDS
        ))

        claimed = cursor.fetchone()

        if not claimed:
            return None

        # Retrieve complete notification and
        # recipient identity details.

        cursor.execute("""
            SELECT
                o.OutboxId,
                o.Channel,
                o.Status,
                o.AttemptCount,
                o.TeamsMessageId,

                CONVERT(
                    varchar(36), n.NotificationId
                ) AS NotificationId,

                n.EventId,
                n.SourceApp,
                n.SourceRecordId,
                n.RecipientUserId,
                n.RecipientEmail,
                n.Title,
                n.Message,
                n.Priority,
                n.RedirectUrl,
                n.Payload,
                n.CreatedAt,

                u.azure_oid AS EntraObjectId

            FROM sh_uai.NotificationOutbox o

            INNER JOIN sh_uai.Notifications n
                ON n.NotificationId = o.NotificationId

            LEFT JOIN dbo.[user] u
                ON u.id = n.RecipientUserId
                AND u.is_active = 1
                AND u.is_deleted = 0

            WHERE o.OutboxId = %s

        """, (outbox_id,))

        record = cursor.fetchone()

        if not record:
            raise RuntimeError(
                "Unable to retrieve claimed notification"
            )

        return record


def mark_outbox_sent(
    outbox_id,
    attempt_count,
    teams_message_id=None,
    delivered_payload=None
):

    with db_transaction() as cursor:

        cursor.execute("""
            UPDATE sh_uai.NotificationOutbox
            SET
                Status = 'Sent',
                SentAt = SYSUTCDATETIME(),
                TeamsMessageId = %s,
                ErrorMessage = NULL,
                NextAttemptAt = NULL,
                UpdatedAt = SYSUTCDATETIME()

            OUTPUT INSERTED.OutboxId

            WHERE OutboxId = %s
              AND Status = 'Processing'
              AND AttemptCount = %s

        """, (
            teams_message_id,
            outbox_id,
            attempt_count
        ))

        updated = cursor.fetchone() is not None
        if updated and delivered_payload is not None:
            # A decision can arrive while the first card is in flight. Save its
            # activity ID, then retry with the latest payload instead of losing the update.
            cursor.execute("""
                SELECT n.NotificationId
                FROM sh_uai.NotificationOutbox o
                INNER JOIN sh_uai.Notifications n
                    ON n.NotificationId = o.NotificationId
                WHERE o.OutboxId = %s
                  AND o.Channel = 'TeamsBot'
                  AND n.Payload <> %s
            """, (outbox_id, delivered_payload))
            changed = cursor.fetchone()
            if changed:
                requeue_bot_card(cursor, str(changed["NotificationId"]))
        return updated


def mark_outbox_failed(
    outbox_id,
    attempt_count,
    error_message,
    retryable=True
):

    # Retry after 30, 60, 120 or 240 seconds.
    retry_delay = min(
        30 * (2 ** max(attempt_count - 1, 0)),
        300
    )

    should_retry = (
        retryable
        and attempt_count < MAX_OUTBOX_ATTEMPTS
    )

    # Pass sanitized errors only.
    # Never store tokens, secrets or auth headers.
    error_message = str(error_message)[:2000]

    with db_transaction() as cursor:

        cursor.execute("""
            UPDATE sh_uai.NotificationOutbox
            SET
                Status = 'Failed',
                ErrorMessage = %s,

                NextAttemptAt = CASE
                    WHEN %s = 1
                    THEN DATEADD(
                        SECOND,
                        %s,
                        SYSUTCDATETIME()
                    )
                    ELSE NULL
                END,

                UpdatedAt = SYSUTCDATETIME()

            OUTPUT INSERTED.OutboxId

            WHERE OutboxId = %s
              AND Status = 'Processing'
              AND AttemptCount = %s

        """, (
            error_message,
            int(should_retry),
            retry_delay,
            outbox_id,
            attempt_count
        ))

        return cursor.fetchone() is not None
