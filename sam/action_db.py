"""SQL for sh_uai.ActionRequests: the Approve / Reject requests that the UAI backend reserves and queues."""
from common.database import db_transaction


def set_action_status(action_request_id, status, result_status=None, error=None):
    """Update an action request. A Completed request is never changed (a repeated delivery must not undo it).
    Returns False if the row does not exist or is already Completed."""
    with db_transaction() as cursor:
        cursor.execute("""
            UPDATE sh_uai.ActionRequests
            SET Status = %s,
                ResultStatus = COALESCE(%s, ResultStatus),
                ErrorMessage = %s,
                UpdatedAt = SYSUTCDATETIME()
            WHERE ActionRequestId = %s
              AND Status <> 'Completed'
        """, (status, result_status, error[:500] if error else None, action_request_id))
        return cursor.rowcount > 0
