"""SAM functions entry point.

  sam_ingestion  HTTP in: receives a SAM event from the SAM API, validates it and publishes it to the
                 Service Bus queue (SERVICEBUS_QUEUE, "ingress-sam").
  sam_normalizer Service Bus trigger on that queue: normalizes each event into the standard UAI notification and
                 stores it (Notifications + NotificationOutbox) in one transaction.

Helpers (validation, normalization, Graph lookup, SQL) live in normalizer.py. Never log amounts, titles or justifications; log identifiers only.
"""

import json
import logging
import os
import time

import azure.functions as func

import normalizer
import outlook_connector
from normalizer import InvalidEvent, parse_event

# AuthLevel.FUNCTION: callers must send the function key (x-functions-key header).
app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)


def _service_bus_client():
    """Connection string for local testing; managed identity (SERVICEBUS_NAMESPACE) in Azure."""
    from azure.servicebus import ServiceBusClient

    connection_string = os.environ.get("SERVICEBUS_CONNECTION_STRING")
    if connection_string:
        return ServiceBusClient.from_connection_string(connection_string)

    namespace = os.environ.get("SERVICEBUS_NAMESPACE")  # e.g. brakesindia-uaipoc.servicebus.windows.net
    if not namespace:
        raise RuntimeError("Set SERVICEBUS_CONNECTION_STRING (local) or SERVICEBUS_NAMESPACE (Azure).")
    from azure.identity import DefaultAzureCredential

    return ServiceBusClient(namespace, DefaultAzureCredential())


def publish_event(event: dict, event_id: str, correlation_id: str | None) -> None:
    """Send the event to the ingress queue.

    message_id = the Outbox EventId, so a queue with duplicate detection drops a repeated send.
    """
    from azure.servicebus import ServiceBusMessage

    queue = os.environ.get("SERVICEBUS_QUEUE", "sb-ingress-sam")
    message = ServiceBusMessage(
        json.dumps(event),
        content_type="application/json",
        message_id=event_id,
        correlation_id=correlation_id or None,
        subject=event["eventType"],
        application_properties={
            "sourceSystem": event["sourceSystem"],
            "version": event["version"],
            "referenceNumber": event["referenceNumber"],
        },
    )
    with _service_bus_client() as client, client.get_queue_sender(queue_name=queue) as sender:
        sender.send_messages(message)
    logging.info(
        "Published %s v%s for %s (event %s)",
        event["eventType"], event["version"], event["referenceNumber"], event_id,
    )


def _reply(status: int, body: dict) -> func.HttpResponse:
    return func.HttpResponse(json.dumps(body), status_code=status, mimetype="application/json")


@app.route(route="sam-events", methods=["POST"])
def sam_ingestion(req: func.HttpRequest) -> func.HttpResponse:
    """Receives a SAM event from the SAM API, validates it, and queues it for UAI."""
    event_id = req.headers.get("X-Event-Id", "").strip()
    correlation_id = req.headers.get("X-Correlation-Id", "").strip() or None
    if not event_id:
        return _reply(400, {"message": "X-Event-Id header is required."})

    try:
        event = parse_event(req.get_body())
    except InvalidEvent as exc:
        logging.warning("Rejected event %s: %s", event_id, exc)
        return _reply(400, {"message": str(exc)})

    try:
        publish_event(event, event_id, correlation_id)
    except Exception:  # noqa: BLE001 - the caller retries on 5xx; details go to the log only
        logging.exception("Could not publish event %s to Service Bus", event_id)
        return _reply(502, {"message": "Could not queue the event."})

    return _reply(202, {"status": "queued", "eventId": event_id})


def handle_message(message_body: bytes, event_id: str | None, correlation_id: str | None) -> dict:
    """Normalizes one queue message and stores it. Raises on any failure, so Service Bus retries the message and,
    after the queue's max delivery count, moves it to the dead-letter queue (nothing is dropped silently)."""
    started = time.perf_counter()
    try:
        outcome = normalizer.process_message(message_body, event_id, correlation_id)
    except InvalidEvent as exc:
        logging.error("SAMNormalizer result=invalid event=%s correlation=%s reason=%s", event_id, correlation_id, exc)
        raise
    except Exception:
        logging.exception("SAMNormalizer result=failed event=%s correlation=%s", event_id, correlation_id)
        raise
    logging.info(
        "SAMNormalizer result=%s event=%s ref=%s type=%s notification=%s recipient=%s correlation=%s ms=%d",
        outcome["result"], event_id, outcome["reference"], outcome["eventType"],
        outcome.get("notificationId"), outcome.get("recipient"), correlation_id,
        (time.perf_counter() - started) * 1000,
    )
    return outcome


# Service Bus trigger. The queue name comes from the existing SERVICEBUS_QUEUE setting; the namespace from
# ServiceBusConnection__fullyQualifiedNamespace (managed identity, needs the Data Receiver role).
# The message is completed when this function returns, abandoned (retried) when it raises.
@app.service_bus_queue_trigger(arg_name="msg", queue_name="%SERVICEBUS_QUEUE%", connection="ServiceBusConnection")
def sam_normalizer(msg: func.ServiceBusMessage) -> None:
    """SAMNormalizer: normalizes a SAM event from the queue and stores it (Notifications + NotificationOutbox)."""
    handle_message(msg.get_body(), msg.message_id, msg.correlation_id)


# =============================================================================================
# Outlook ('UAI - Important Actions') Connector + Normalizer (Service Bus: ingress-outlook)
# =============================================================================================

@app.timer_trigger(schedule="0 0 */12 * * *", arg_name="timer", run_on_startup=False)
def outlook_subscription_manager(timer: func.TimerRequest) -> None:
    """Create/renew Microsoft Graph mail folder subscriptions for all dynamic UAI users."""
    if not os.environ.get("OUTLOOK_WEBHOOK_URL", "").strip():
        logging.info("OUTLOOK_WEBHOOK_URL not set; skipping Outlook subscription sync.")
        return
    outlook_connector.ensure_outlook_subscriptions()


@app.route(route="outlook-webhook", methods=["GET", "POST"], auth_level=func.AuthLevel.ANONYMOUS)
def outlook_webhook(req: func.HttpRequest) -> func.HttpResponse:
    """Graph change-notification webhook: validates handshake and queues events to ingress-outlook."""
    validation_token = req.params.get("validationToken")
    if validation_token:
        return func.HttpResponse(validation_token, status_code=200, mimetype="text/plain")

    try:
        events = outlook_connector.parse_webhook_notifications(req.get_body())
    except Exception:
        logging.warning("Invalid Outlook webhook payload", exc_info=True)
        return _reply(400, {"message": "Invalid notification payload."})

    if events:
        from azure.servicebus import ServiceBusMessage

        queue = os.environ.get("OUTLOOK_SERVICEBUS_QUEUE", "ingress-outlook")
        messages = [
            ServiceBusMessage(
                json.dumps(ev),
                content_type="application/json",
                message_id=ev["messageId"],
            )
            for ev in events
        ]
        with _service_bus_client() as client, client.get_queue_sender(queue_name=queue) as sender:
            sender.send_messages(messages)
        logging.info("Queued %d Outlook webhook event(s) to %s", len(messages), queue)

    return _reply(202, {"queued": len(events)})


@app.service_bus_queue_trigger(
    arg_name="msg",
    queue_name="%OUTLOOK_SERVICEBUS_QUEUE%",
    connection="ServiceBusConnection",
)
def outlook_normalizer(msg: func.ServiceBusMessage) -> None:
    """OutlookNormalizer: fetches mail from Graph, normalizes it, and pushes to UAI /api/notifications/ingest."""
    outlook_connector.process_outlook_message(msg.get_body())
