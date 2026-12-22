import logging
import os
import azure.functions as func
from common.database import get_outlook_recipients
from common.servicebus import queue_sender, publish
from common.storage import checkpoint_blob, read_checkpoint, save_checkpoint
from outlook.graph_client import (
    GraphRequestError, OutlookFolderNotFound, get_folder_id,
    get_graph_data, get_initial_delta_url,
)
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
    folder = os.environ["OUTLOOK_FOLDER_NAME"].strip()
    if not folder:
        raise ValueError("OUTLOOK_FOLDER_NAME must not be empty")
    recipients = get_outlook_recipients()
    if not recipients:
        logging.info("No active Microsoft-linked UAI users to check for Outlook messages")
        return

    completed, skipped, failed = 0, 0, 0
    with queue_sender("ingress-outlook") as sender:
        for user in recipients:
            try:
                _sync_mailbox(user["mailbox"], user["recipient_id"], folder, sender)
                completed += 1
            except OutlookFolderNotFound:
                skipped += 1
                logging.info("Outlook folder not found; skipping UAI user %s", user["user_id"])
            except GraphRequestError as exc:
                failed += 1
                logging.error(
                    "Outlook sync failed for UAI user %s: Graph HTTP %s, request-id=%s",
                    user["user_id"], exc.status_code, exc.request_id,
                )
            except Exception as exc:
                failed += 1
                # SDK errors can contain credentials, message bodies or opaque delta URLs.
                logging.error(
                    "Outlook sync failed for UAI user %s: %s",
                    user["user_id"], type(exc).__name__,
                )
    logging.info(
        "Outlook sync finished. Users=%s Completed=%s Skipped=%s Failed=%s",
        len(recipients), completed, skipped, failed,
    )
    if failed:
        raise RuntimeError(f"Outlook sync failed for {failed} mailbox(es); inspect per-user diagnostics")


def _sync_mailbox(mailbox: str, recipient_id: str, folder: str, sender):
    folder_id = get_folder_id(recipient_id)
    published = 0
    with checkpoint_blob(mailbox, folder) as blob:
        url = read_checkpoint(blob)
        if url is None:
            logging.info("First execution. Starting initial sync")
            url = get_initial_delta_url(recipient_id, folder_id)
        for _ in range(20):
            page = get_graph_data(url)
            next_link = page.get("@odata.nextLink")
            cursor = next_link or page.get("@odata.deltaLink")
            if not cursor:
                raise RuntimeError("Graph synchronization cursor missing")
            for email in page["value"]:
                if "@removed" in email:
                    continue
                payload = prepare_outlook_payload(email, mailbox, recipient_id)
                publish(sender, payload)
                published += 1
                logging.info("Published Outlook action: %s", payload["actionId"])
            # At-least-once publishing: save only after successful sends.
            save_checkpoint(blob, cursor)
            if not next_link:
                break
            url = next_link
        else:
            logging.info("Page limit reached. Next run will resume. RecipientId=%s", recipient_id)
    logging.info(
        "Outlook mailbox sync complete. RecipientId=%s MessagesPublished=%s",
        recipient_id, published,
    )
