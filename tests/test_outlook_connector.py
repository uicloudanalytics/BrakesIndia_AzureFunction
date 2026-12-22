import unittest
from contextlib import contextmanager
from unittest import mock

from common import database
from outlook import connector, graph_client

OID_A = "aaaaaaaa-1111-4111-8111-111111111111"
OID_B = "bbbbbbbb-2222-4222-8222-222222222222"
USERS = [
    {"user_id": "user-a", "mailbox": "a@example.com", "recipient_id": OID_A},
    {"user_id": "user-b", "mailbox": "b@example.com", "recipient_id": OID_B},
]


def message(message_id="same-message-id"):
    return {
        "id": message_id, "subject": "Approval required",
        "webLink": "https://outlook.office.com/mail/item",
    }


class OutlookRecipientTests(unittest.TestCase):
    def load(self, rows):
        cursor = mock.Mock()
        cursor.fetchall.return_value = rows

        @contextmanager
        def transaction():
            yield cursor

        with mock.patch.object(database, "db_transaction", transaction):
            return database.get_outlook_recipients()

    def test_normalizes_registered_user_email_and_entra_id(self):
        result = self.load([{"id": "user-a", "email": " A@Example.com ", "azure_oid": OID_A.upper()}])
        self.assertEqual(result, [USERS[0]])

    def test_ambiguous_user_identity_is_rejected(self):
        for email, oid in [("a@example.com", OID_B), ("b@example.com", OID_A)]:
            with self.subTest(email=email, oid=oid), self.assertRaises(ValueError):
                self.load([
                    {"id": "user-a", "email": "a@example.com", "azure_oid": OID_A},
                    {"id": "user-b", "email": email.upper(), "azure_oid": oid},
                ])

    def test_invalid_entra_id_is_rejected(self):
        with self.assertRaises(ValueError):
            self.load([{"id": "user-a", "email": "a@example.com", "azure_oid": "not-an-object-id"}])


class OutlookConnectorTests(unittest.TestCase):
    def setUp(self):
        self.published, self.saved, self.blobs = [], [], []
        self.checkpoints = {}
        self.pages = {
            "initial-a": {"value": [message()], "@odata.deltaLink": "cursor-a"},
            "initial-b": {"value": [message()], "@odata.deltaLink": "cursor-b"},
        }

        @contextmanager
        def checkpoint(mailbox, folder):
            self.blobs.append((mailbox, folder))
            yield mailbox

        @contextmanager
        def sender(queue):
            self.assertEqual(queue, "ingress-outlook")
            yield "sender"

        def page(url):
            result = self.pages[url]
            if isinstance(result, Exception):
                raise result
            return result

        def save(blob, cursor):
            self.saved.append((blob, cursor))
            self.checkpoints[blob] = cursor

        patches = [
            mock.patch.dict("os.environ", {"OUTLOOK_FOLDER_NAME": "UAI-Actions"}, clear=True),
            mock.patch.object(connector, "get_outlook_recipients", return_value=USERS),
            mock.patch.object(connector, "get_folder_id", side_effect=lambda oid: {
                OID_A: "folder-a", OID_B: "folder-b",
            }[oid]),
            mock.patch.object(connector, "get_initial_delta_url", side_effect=lambda oid, folder: {
                OID_A: "initial-a", OID_B: "initial-b",
            }[oid]),
            mock.patch.object(connector, "get_graph_data", side_effect=page),
            mock.patch.object(connector, "checkpoint_blob", checkpoint),
            mock.patch.object(connector, "read_checkpoint", side_effect=lambda blob: self.checkpoints.get(blob)),
            mock.patch.object(connector, "save_checkpoint", side_effect=save),
            mock.patch.object(connector, "queue_sender", side_effect=sender),
            mock.patch.object(connector, "publish", side_effect=lambda _, body: self.published.append(body)),
        ]
        started = [patch.start() for patch in patches]
        for patch in patches:
            self.addCleanup(patch.stop)
        self.recipients, self.folder, self.initial, self.graph = started[1:5]
        self.sender, self.publish = started[-2:]

    def run_timer(self):
        connector.outlook_connector._function.get_user_function()(None)

    def test_reads_both_registered_mailboxes_without_single_mailbox_settings(self):
        self.run_timer()
        self.assertEqual([p["mailbox"] for p in self.published], ["a@example.com", "b@example.com"])
        self.assertEqual([p["recipientId"] for p in self.published], [OID_A, OID_B])
        self.assertNotEqual(self.published[0]["actionId"], self.published[1]["actionId"])
        self.assertEqual(self.saved, [("a@example.com", "cursor-a"), ("b@example.com", "cursor-b")])
        self.assertEqual(self.blobs, [("a@example.com", "UAI-Actions"), ("b@example.com", "UAI-Actions")])
        self.assertEqual(self.initial.call_args_list, [mock.call(OID_A, "folder-a"), mock.call(OID_B, "folder-b")])

    def test_resumes_each_mailbox_cursor_and_ignores_removed_messages(self):
        self.checkpoints["a@example.com"] = "resume-a"
        self.pages["resume-a"] = {
            "value": [{"id": "removed", "@removed": {}}, message("new-a")],
            "@odata.deltaLink": "next-a",
        }
        self.run_timer()
        self.initial.assert_called_once_with(OID_B, "folder-b")
        self.assertEqual(self.folder.call_args_list, [mock.call(OID_A), mock.call(OID_B)])
        self.assertEqual(self.published[0]["sourceId"], "new-a")
        self.assertEqual(len(self.published), 2)
        self.assertEqual(self.checkpoints["a@example.com"], "next-a")

    def test_missing_folder_skips_only_that_user(self):
        def folder(oid):
            if oid == OID_A:
                raise graph_client.OutlookFolderNotFound()
            return "folder-b"

        self.folder.side_effect = folder
        self.run_timer()
        self.assertEqual([p["mailbox"] for p in self.published], ["b@example.com"])
        self.assertNotIn("a@example.com", self.checkpoints)

    def test_graph_failure_does_not_block_other_mailbox_and_is_reported(self):
        self.pages["initial-a"] = graph_client.GraphRequestError(403, "request-123")
        with self.assertLogs(level="ERROR") as logs, self.assertRaisesRegex(RuntimeError, "1 mailbox"):
            self.run_timer()
        self.assertIn("user-a: Graph HTTP 403, request-id=request-123", logs.output[0])
        self.assertEqual([p["mailbox"] for p in self.published], ["b@example.com"])
        self.assertNotIn("a@example.com", self.checkpoints)

    def test_page_limit_preserves_continuation_and_allows_next_mailbox(self):
        self.checkpoints["a@example.com"] = "page-0"
        for index in range(20):
            self.pages[f"page-{index}"] = {
                "value": [message(f"message-{index}")],
                "@odata.nextLink": f"page-{index + 1}",
            }
        self.run_timer()
        self.assertEqual(self.checkpoints["a@example.com"], "page-20")
        self.assertEqual(self.checkpoints["b@example.com"], "cursor-b")
        self.assertEqual(self.graph.call_count, 21)
        self.assertEqual(len(self.published), 21)

    def test_failed_publish_preserves_cursor_and_continues_other_mailbox(self):
        def publish(_, body):
            if body["mailbox"] == "a@example.com":
                raise RuntimeError("Bus unavailable")
            self.published.append(body)

        self.publish.side_effect = publish
        with self.assertRaisesRegex(RuntimeError, "1 mailbox"):
            self.run_timer()
        self.assertNotIn("a@example.com", self.checkpoints)
        self.assertEqual(self.checkpoints["b@example.com"], "cursor-b")

    def test_no_registered_users_does_not_open_graph_or_service_bus(self):
        self.recipients.return_value = []
        self.run_timer()
        self.folder.assert_not_called()
        self.graph.assert_not_called()
        self.sender.assert_not_called()


class OutlookGraphTests(unittest.TestCase):
    def test_single_mailbox_diagnostic_remains_compatible(self):
        with mock.patch.dict("os.environ", {"OUTLOOK_MAILBOX": "a@example.com"}, clear=True), \
                mock.patch.object(graph_client, "get_folder_id", return_value="folder-a"):
            url = graph_client.get_initial_delta_url()
        self.assertIn("/users/a%40example.com/mailFolders/folder-a/messages/delta?", url)

    def test_folder_lookup_and_delta_are_scoped_to_explicit_user(self):
        pages = [
            {"value": [{"id": "wrong", "displayName": "Inbox"}], "@odata.nextLink": "next"},
            {"value": [{"id": "folder/a", "displayName": "UAI-Actions"}]},
        ]
        with mock.patch.dict("os.environ", {"OUTLOOK_FOLDER_NAME": "UAI-Actions"}, clear=True), \
                mock.patch.object(graph_client, "get_graph_data", side_effect=pages) as get:
            url = graph_client.get_initial_delta_url(OID_B)
        self.assertIn(f"/users/{OID_B}/mailFolders/folder%2Fa/messages/delta?", url)
        self.assertIn(f"/users/{OID_B}/mailFolders?", get.call_args_list[0].args[0])

    def test_missing_folder_and_ambiguous_folder_are_distinct(self):
        for matches in ([], [{"id": "1", "displayName": "UAI-Actions"}] * 2):
            with self.subTest(matches=matches), \
                    mock.patch.dict("os.environ", {"OUTLOOK_FOLDER_NAME": "UAI-Actions"}, clear=True), \
                    mock.patch.object(graph_client, "get_graph_data", return_value={"value": matches}):
                expected = graph_client.OutlookFolderNotFound if not matches else RuntimeError
                with self.assertRaises(expected):
                    graph_client.get_folder_id(OID_A)

    def test_graph_permission_failure_has_safe_diagnostic_fields(self):
        response = mock.Mock(status_code=403, headers={"request-id": "request-123"})
        with mock.patch.object(graph_client, "get_credential") as credential, \
                mock.patch.object(graph_client.requests, "get", return_value=response):
            credential.return_value.get_token.return_value.token = "private-token"
            with self.assertRaises(graph_client.GraphRequestError) as error:
                graph_client.get_graph_data(f"https://graph.microsoft.com/v1.0/users/{OID_A}/mailFolders")
        self.assertEqual(error.exception.status_code, 403)
        self.assertEqual(error.exception.request_id, "request-123")
        self.assertNotIn("private-token", str(error.exception))
