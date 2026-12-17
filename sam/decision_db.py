"""Database step for an approved / rejected request. Uses the existing transaction helper; database.py is unchanged."""
import json

from common.database import db_transaction


def mark_decided(source_record_id, approver_email, event_id, status, comments, occurred_at):
    """Mark the approver's notification(s) for this request as Approved / Rejected, completed and read.

    UAI derives its Completed status from Payload.status, so that is what is written. Safe to repeat.
    Returns how many notifications were updated (0 if the approver never received one).
    """
    with db_transaction() as cursor:
        cursor.execute("""
            SELECT NotificationId, Payload
            FROM sh_uai.Notifications WITH (UPDLOCK, HOLDLOCK)
            WHERE SourceApp = 'SAM'
              AND SourceRecordId = %s
              AND LOWER(RecipientEmail) = %s
              AND EventId <> %s
        """, (source_record_id, approver_email.strip().lower(), event_id))

        rows = cursor.fetchall()
        for row in rows:
            try:
                payload = json.loads(row["Payload"] or "{}")
            except ValueError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            payload.update(status=status, completedDate=occurred_at, decisionComments=comments)

            cursor.execute("""
                UPDATE sh_uai.Notifications
                SET Payload = %s,
                    IsRead = 1,
                    ReadAt = COALESCE(ReadAt, SYSUTCDATETIME())
                WHERE NotificationId = %s
            """, (json.dumps(payload, ensure_ascii=False), str(row["NotificationId"])))

        return len(rows)
