"""Consumes `sam-actions`: sends the approver's decision to SAM, then records the outcome in UAI.

Queued by the UAI backend after it validated the user and reserved the action in sh_uai.ActionRequests.
SAM's `actionRequestId` makes a repeated call safe, so transient failures are simply retried by Service Bus.
"""
import json
import logging
import os
from datetime import datetime, timezone

import azure.functions as func
import requests

from sam.action_db import set_action_status
from sam.decision_db import mark_decided


sam_action_bp = func.Blueprint()

QUEUE = "sam-actions"
MAX_DELIVERY = 10  # keep equal to the queue's max delivery count
ACTIONS = {"Approve": "Approved", "Reject": "Rejected"}
REQUIRED = ("actionRequestId", "notificationId", "sourceRecordId", "action", "performedBy")
# SAM answered, and retrying the same request cannot change the answer
FINAL_REFUSALS = (400, 401, 403, 404, 409)


class RetryableError(Exception):
    pass


def validate(data):
    if not isinstance(data, dict):
        raise ValueError("Invalid action message")
    for field in REQUIRED:
        if not isinstance(data.get(field), str) or not data[field].strip():
            raise ValueError(f"Missing {field}")
    if data["action"] not in ACTIONS:
        raise ValueError("Unsupported action")
    if "/" in data["sourceRecordId"] or "?" in data["sourceRecordId"] or ".." in data["sourceRecordId"]:
        raise ValueError("Invalid sourceRecordId")
    comments = data.get("comments")
    if comments is not None and not isinstance(comments, str):
        raise ValueError("Invalid comments")
    return data


def sam_url(source_record_id):
    base = (os.environ.get("SAM_API_URL") or "").strip().rstrip("/")
    if not base.startswith("https://"):
        raise RuntimeError("SAM_API_URL must be an https URL")
    return f"{base}/api/sam/integration/requests/{source_record_id}/decision"


def call_sam(data):
    """Returns (http_status, body). Network errors become RetryableError."""
    key = os.environ.get("SAM_ACTION_KEY")
    if not key:
        raise RuntimeError("SAM_ACTION_KEY is not configured")
    try:
        response = requests.post(
            sam_url(data["sourceRecordId"]),
            json={
                "action": data["action"],
                "performedBy": data["performedBy"],
                "comments": data.get("comments") or "",
                "actionRequestId": data["actionRequestId"],
            },
            headers={"X-API-Key": key},
            timeout=(10, 30),
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise RetryableError(f"SAM not reachable: {type(exc).__name__}") from exc
    try:
        body = response.json()
    except ValueError:
        body = {}
    return response.status_code, body if isinstance(body, dict) else {}


def refusal_text(code, body):
    if code == 401:
        return "UAI is not authorised to call SAM."
    text = body.get("message") or body.get("detail") or body.get("error")
    return str(text)[:300] if text else "SAM refused the action."


def process_action(data, delivery_count=1):
    data = validate(data)
    action_id = data["actionRequestId"]
    if not set_action_status(action_id, "Processing"):
        logging.warning("Action request %s is unknown or already completed; skipped", action_id)
        return

    try:
        code, body = call_sam(data)
        if code in FINAL_REFUSALS:
            set_action_status(action_id, "Failed", error=refusal_text(code, body))
            logging.warning("SAM refused action %s: HTTP %s", action_id, code)
            return
        if code != 200:
            raise RetryableError(f"SAM returned HTTP {code}")
    except RetryableError:
        if delivery_count >= MAX_DELIVERY:
            set_action_status(action_id, "Failed", error="SAM did not respond. Please try again.")
        raise

    result = body.get("status") if body.get("status") in ("Approved", "Rejected") else ACTIONS[data["action"]]
    mark_decided(
        data["sourceRecordId"], data["performedBy"], action_id, result,
        data.get("comments") or "", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    set_action_status(action_id, "Completed", result_status=result)
    logging.info("Action %s completed with status %s", action_id, result)


@sam_action_bp.function_name(name="SAMActionConsumer")
@sam_action_bp.service_bus_queue_trigger(
    arg_name="msg",
    queue_name=QUEUE,
    connection="ServiceBusConnection"
)
def sam_action_consumer(msg: func.ServiceBusMessage) -> None:

    logging.info("SAMActionConsumer started. MessageId=%s", msg.message_id)

    try:
        try:
            data = json.loads(msg.get_body().decode("utf-8"))
            validate(data)
        except ValueError:
            # a malformed message can never succeed; do not retry it
            logging.exception("Invalid action message. MessageId=%s", msg.message_id)
            return

        process_action(data, getattr(msg, "delivery_count", None) or 1)

    except Exception:
        logging.exception("SAMActionConsumer failed. MessageId=%s", msg.message_id)
        raise  # Service Bus retries
