import json
import os
from contextlib import contextmanager
from azure.identity import ManagedIdentityCredential
from azure.servicebus import ServiceBusClient, ServiceBusMessage


@contextmanager
def queue_sender(queue_name):
    namespace = os.environ["ServiceBusConnection__fullyQualifiedNamespace"]
    with ManagedIdentityCredential() as credential:
        with ServiceBusClient(
            fully_qualified_namespace=namespace, credential=credential
        ) as client:
            with client.get_queue_sender(queue_name=queue_name) as sender:
                yield sender


def publish(sender, payload):
    sender.send_messages(ServiceBusMessage(
        json.dumps(payload, ensure_ascii=False),
        message_id=payload.get("eventId", payload["actionId"]),
        content_type="application/json"
    ))
