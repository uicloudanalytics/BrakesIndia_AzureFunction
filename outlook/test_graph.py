"""Run from the project root: python -m outlook.test_graph"""
from urllib.parse import quote, urlencode
from outlook.graph_client import get_folder_id, get_mailbox_url, get_graph_data, SELECT_FIELDS


def main():
    folder_id = quote(get_folder_id(), safe="")
    url = (f"{get_mailbox_url()}/mailFolders/{folder_id}/messages?"
           + urlencode({"$select": SELECT_FIELDS, "$top": 10}))
    messages = get_graph_data(url)["value"]
    print(f"Mailbox access OK; messages returned: {len(messages)}")
    print(f"Messages with webLink: {sum(bool(m.get('webLink')) for m in messages)}")


if __name__ == "__main__":
    main()
