import json
import os
from contextlib import contextmanager
from azure.identity import ManagedIdentityCredential
from azure.storage.blob import BlobClient
from azure.core.exceptions import ResourceNotFoundError
from common.helperfunctions import generate_action_id


@contextmanager
def checkpoint_blob(mailbox, folder_name):
    name = generate_action_id(mailbox, folder_name) + ".json"
    with ManagedIdentityCredential() as credential:
        with BlobClient(
            account_url=os.environ["OUTLOOK_STATE_ACCOUNT_URL"],
            container_name="outlook-state",
            blob_name=name,
            credential=credential
        ) as blob:
            yield blob


def read_checkpoint(blob):
    try:
        return json.loads(blob.download_blob().readall())["url"]
    except ResourceNotFoundError:
        return None


def save_checkpoint(blob, url):
    blob.upload_blob(json.dumps({"url": url}), overwrite=True)
