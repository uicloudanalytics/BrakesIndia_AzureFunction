from urllib.parse import urlsplit
from common.helperfunctions import generate_action_id


def prepare_outlook_payload(email, mailbox, recipient_id):
    message_id = email.get("id")
    deep_link = email.get("webLink") or ""
    if not message_id:
        raise ValueError("Outlook message ID missing")
    parsed = urlsplit(deep_link)
    if (parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("Valid Outlook HTTPS deep link missing")
    sender = (email.get("from") or {}).get("emailAddress") or {}
    return {
        "actionId": generate_action_id(mailbox, message_id),
        "source": "Outlook",
        "sourceId": message_id,
        "mailbox": mailbox.lower(),
        "recipientId": recipient_id,
        "subject": email.get("subject") or "(No subject)",
        "sender": sender.get("address") or "",
        "receivedAt": email.get("receivedDateTime"),
        "description": (email.get("bodyPreview") or "")[:500],
        "deepLink": deep_link,
        "status": "Pending"
    }
