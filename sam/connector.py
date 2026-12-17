"""SAM ingress: authenticated server-to-server requests, no business approval here."""
import json
import logging
import os
import azure.functions as func
from common.servicebus import queue_sender, publish
from sam.decision_payload import is_decision, prepare_decision_event
from sam.payload import prepare_sam_event

sam_bp = func.Blueprint()


def response(body, status_code):
    return func.HttpResponse(json.dumps(body), status_code=status_code,
                             mimetype="application/json")


@sam_bp.function_name(name="SAMConnector")
@sam_bp.route(route="sam/events", methods=["POST"], auth_level=func.AuthLevel.FUNCTION)
def sam_connector(req: func.HttpRequest) -> func.HttpResponse:
    if len(req.get_body()) > 32 * 1024:
        return response({"error": "Request exceeds 32 KiB"}, 413)
    try:
        data = req.get_json()
    except ValueError:
        return response({"error": "Invalid JSON"}, 400)
    try:
        template = os.environ.get("SAM_DETAIL_URL_TEMPLATE", "")
        prepare = prepare_decision_event if is_decision(data) else prepare_sam_event
        queue, payload = prepare(data, template)
    except ValueError as exc:
        return response({"error": str(exc)}, 400)
    except Exception as exc:
        logging.error("SAM connector configuration error: %s", type(exc).__name__)
        return response({"error": "SAM connector configuration error"}, 500)
    try:
        with queue_sender(queue) as sender:
            publish(sender, payload)
    except Exception as exc:
        logging.error("SAM publish failed: %s", type(exc).__name__)
        return response({"error": "Queue publishing failed; retry the same event"}, 503)
    logging.info("SAM event accepted: %s; queue: %s", payload["eventId"], queue)
    return response({"status": "Accepted", "actionId": payload["actionId"],
                     "eventId": payload["eventId"], "queue": queue}, 202)
