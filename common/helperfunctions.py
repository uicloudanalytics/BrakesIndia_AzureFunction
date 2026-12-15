import hashlib


def generate_action_id(mailbox, message_id):
    return hashlib.sha256(
        (mailbox.lower() + "\n" + message_id).encode("utf-8")
    ).hexdigest()
