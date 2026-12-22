import json
import unittest
from contextlib import contextmanager
from unittest import mock

from common import database
from notifications import bot_client


def record(status="Pending", recipient="approver@example.com", source="SAM"):
    return {
        "NotificationId": "n1", "SourceApp": source, "RecipientEmail": recipient,
        "EntraObjectId": "oid", "Title": "SAM request",
        "Payload": json.dumps({
            "status": status, "approverEmail": "approver@example.com",
            "requesterEmail": "requester@example.com",
        }),
    }


class BotCardTests(unittest.TestCase):
    def test_only_pending_assigned_sam_request_has_decision_controls(self):
        for status, recipient, source, actionable in [
            ("Pending", "APPROVER@example.com", "SAM", True),
            ("Approved", "requester@example.com", "SAM", False),
            ("Rejected", "requester@example.com", "SAM", False),
            ("Approved", "approver@example.com", "SAM", False),
            ("Pending", "requester@example.com", "SAM", False),
            ("Pending", "approver@example.com", "Outlook", False),
        ]:
            with self.subTest(status=status, recipient=recipient, source=source):
                card = bot_client.build_card(record(status, recipient, source))
                self.assertEqual(card["refresh"]["action"]["verb"], "refresh")
                self.assertEqual(card["refresh"]["action"]["data"], {"notificationId": "n1"})
                self.assertEqual(card["refresh"]["action"]["associatedInputs"], "none")
                self.assertEqual(any(a["type"] == "Action.Execute" for a in card["actions"]), actionable)
                self.assertEqual(any(b["type"] == "Input.Text" for b in card["body"]), actionable)
                if status in ("Approved", "Rejected"):
                    self.assertEqual(card["body"][0]["text"], status)
                elif not actionable:
                    self.assertNotEqual(card["body"][0]["text"], "Approval required")

    def test_existing_activity_is_updated_not_sent_again(self):
        row = {**record("Approved"), "TeamsMessageId": "activity/1"}
        credential = mock.Mock()
        credential.get_token.return_value.token = "test-token"
        response = mock.Mock(status_code=200)
        response.json.return_value = {}
        with mock.patch.object(bot_client, "get_bot_conversation", return_value={
            "ServiceUrl": "https://bot.example.com/", "ConversationId": "conversation",
        }), mock.patch.object(bot_client, "_credential", return_value=credential), \
                mock.patch.object(bot_client.requests, "put", return_value=response) as put, \
                mock.patch.object(bot_client.requests, "post") as post:
            self.assertEqual(bot_client.send_bot_notification(row), "activity/1")
        post.assert_not_called()
        self.assertTrue(put.call_args.args[0].endswith("/activities/activity%2F1"))
        card = put.call_args.kwargs["json"]["attachments"][0]["content"]
        self.assertEqual(card["body"][0]["text"], "Approved")
        self.assertFalse(any(a["type"] == "Action.Execute" for a in card["actions"]))


class BotDeliveryRaceTests(unittest.TestCase):
    def test_decision_during_delivery_schedules_refresh_after_saving_activity_id(self):
        cursor = mock.Mock()
        cursor.fetchone.side_effect = [{"OutboxId": 1}, {"NotificationId": "n1"}]

        @contextmanager
        def transaction():
            yield cursor

        with mock.patch.object(database, "db_transaction", transaction), \
                mock.patch.object(database, "requeue_bot_card") as requeue:
            self.assertTrue(database.mark_outbox_sent(
                1, 1, "original-activity", delivered_payload='{"status":"Pending"}',
            ))
        self.assertIn("original-activity", cursor.execute.call_args_list[0].args[1])
        requeue.assert_called_once_with(cursor, "n1")

    def test_unchanged_delivery_or_lost_lease_does_not_schedule_refresh(self):
        for results in ([{"OutboxId": 1}, None], [None]):
            with self.subTest(results=results):
                cursor = mock.Mock()
                cursor.fetchone.side_effect = results

                @contextmanager
                def transaction():
                    yield cursor

                with mock.patch.object(database, "db_transaction", transaction), \
                        mock.patch.object(database, "requeue_bot_card") as requeue:
                    database.mark_outbox_sent(1, 1, "activity", delivered_payload="{}")
                requeue.assert_not_called()
