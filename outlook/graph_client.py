import os
from functools import lru_cache
from urllib.parse import quote, urlencode, urlsplit
import requests
from azure.identity import ClientSecretCredential

GRAPH_URL = "https://graph.microsoft.com/v1.0"
SELECT_FIELDS = "id,subject,from,receivedDateTime,bodyPreview,webLink"


class OutlookFolderNotFound(RuntimeError):
    pass


class GraphRequestError(RuntimeError):
    def __init__(self, status_code: int, request_id: str):
        self.status_code = status_code
        self.request_id = request_id
        super().__init__(f"Microsoft Graph HTTP {status_code}; Request ID: {request_id}")


@lru_cache(maxsize=1)
def get_credential():
    return ClientSecretCredential(
        tenant_id=os.environ["OUTLOOK_TENANT_ID"],
        client_id=os.environ["OUTLOOK_CLIENT_ID"],
        client_secret=os.environ["OUTLOOK_CLIENT_SECRET"]
    )


def get_graph_data(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc != "graph.microsoft.com"
            or not parsed.path.startswith("/v1.0/")):
        raise ValueError("Invalid Microsoft Graph URL")
    token = get_credential().get_token("https://graph.microsoft.com/.default").token
    response = requests.get(url, headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
        "Prefer": 'IdType="ImmutableId"'
    }, timeout=(10, 40), allow_redirects=False)
    if not 200 <= response.status_code < 300:
        # Never log access tokens, message bodies or opaque delta URLs.
        raise GraphRequestError(response.status_code, response.headers.get("request-id", "Unknown"))
    return response.json()


def get_mailbox_url(mailbox: str | None = None):
    if mailbox is None:
        mailbox = os.environ["OUTLOOK_MAILBOX"]
    if not mailbox.strip():
        raise ValueError("Outlook mailbox must not be empty")
    return GRAPH_URL + "/users/" + quote(mailbox, safe="")


def get_folder_id(mailbox: str | None = None):
    folder_name = os.environ["OUTLOOK_FOLDER_NAME"].strip()
    if not folder_name:
        raise ValueError("OUTLOOK_FOLDER_NAME must not be empty")
    url = get_mailbox_url(mailbox) + "/mailFolders?$select=id,displayName&$top=100"
    matches = []
    while url:
        page = get_graph_data(url)
        matches.extend(f["id"] for f in page["value"] if f["displayName"] == folder_name)
        url = page.get("@odata.nextLink")
    if not matches:
        raise OutlookFolderNotFound("Configured root-level Outlook folder was not found")
    if len(matches) != 1:
        raise RuntimeError("Expected exactly one matching root-level Outlook folder")
    return matches[0]


def get_initial_delta_url(mailbox: str | None = None, folder_id: str | None = None):
    if folder_id is None:
        folder_id = get_folder_id(mailbox)
    folder_id = quote(folder_id, safe="")
    params = urlencode({"$select": SELECT_FIELDS, "changeType": "created"})
    return f"{get_mailbox_url(mailbox)}/mailFolders/{folder_id}/messages/delta?{params}"
