import os
from functools import lru_cache
from urllib.parse import quote, urlencode, urlsplit
import requests
from azure.identity import ClientSecretCredential

GRAPH_URL = "https://graph.microsoft.com/v1.0"
SELECT_FIELDS = "id,subject,from,receivedDateTime,bodyPreview,webLink"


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
        raise RuntimeError(
            f"Microsoft Graph HTTP {response.status_code}; "
            f"Request ID: {response.headers.get('request-id', 'Unknown')}"
        )
    return response.json()


def get_mailbox_url():
    return GRAPH_URL + "/users/" + quote(os.environ["OUTLOOK_MAILBOX"], safe="")


def get_folder_id():
    folder_name = os.environ["OUTLOOK_FOLDER_NAME"]
    url = get_mailbox_url() + "/mailFolders?$select=id,displayName&$top=100"
    matches = []
    while url:
        page = get_graph_data(url)
        matches.extend(f["id"] for f in page["value"] if f["displayName"] == folder_name)
        url = page.get("@odata.nextLink")
    if len(matches) != 1:
        raise RuntimeError("Expected exactly one matching root-level Outlook folder")
    return matches[0]


def get_initial_delta_url():
    folder_id = quote(get_folder_id(), safe="")
    params = urlencode({"$select": SELECT_FIELDS, "changeType": "created"})
    return f"{get_mailbox_url()}/mailFolders/{folder_id}/messages/delta?{params}"
