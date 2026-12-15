import logging
import os
import azure.functions as func
from common.servicebus import queue_sender, publish
from common.storage import checkpoint_blob, read_checkpoint, save_checkpoint
from outlook.graph_client import get_graph_data, get_initial_delta_url
from outlook.payload import prepare_outlook_payload

outlook_bp = func.Blueprint()


@outlook_bp.function_name(name="OutlookConnector")
@outlook_bp.timer_trigger(
    schedule="%OUTLOOK_POLL_SCHEDULE%",
    arg_name="timer",
    run_on_startup=False,
    use_monitor=True
)
def outlook_connector(timer: func.TimerRequest):
    logging.info("Outlook Connector started")
    mailbox = os.environ["OUTLOOK_MAILBOX"]
    recipient = os.environ["OUTLOOK_RECIPIENT_ID"]
    folder = os.environ["OUTLOOK_FOLDER_NAME"]
    published = 0
    with checkpoint_blob(mailbox, folder) as blob:
        url = read_checkpoint(blob)
        if url is None:
            logging.info("First execution. Starting initial sync")
            url = get_initial_delta_url()
        with queue_sender("ingress-outlook") as sender:
            for _ in range(20):
                page = get_graph_data(url)
                next_link = page.get("@odata.nextLink")
                cursor = next_link or page.get("@odata.deltaLink")
                if not cursor:
                    raise RuntimeError("Graph synchronization cursor missing")
                for email in page["value"]:
                    if "@removed" in email:
                        continue
                    payload = prepare_outlook_payload(email, mailbox, recipient)
                    publish(sender, payload)
                    published += 1
                    logging.info("Published Outlook action: %s", payload["actionId"])
                # At-least-once publishing: save only after successful sends.
                save_checkpoint(blob, cursor)
                if not next_link:
                    break
                url = next_link
            else:
                logging.info("Page limit reached. Next run will resume.")
    logging.info("Outlook Connector completed. Messages published: %s", published)
