"""Copy into the SAM server/backend; not the React frontend or Function App."""
import os
from urllib.parse import urlsplit
import requests


def send_sam_event(event):
    url = os.environ["UAI_SAM_INGEST_URL"]
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("UAI_SAM_INGEST_URL must be a trusted HTTPS URL")
    result = requests.post(url, json=event, headers={
        "x-functions-key": os.environ["UAI_SAM_FUNCTION_KEY"]
    }, timeout=(10, 45), allow_redirects=False)
    if result.status_code != 202:
        raise RuntimeError(f"UAI ingestion returned HTTP {result.status_code}")
    return result.json()

# Invoke only from the SAM backend after the source transaction commits.
# For reliability, persist events in a SAM outbox and retry the identical
# request ID/version/event after a transient error or ambiguous timeout.
