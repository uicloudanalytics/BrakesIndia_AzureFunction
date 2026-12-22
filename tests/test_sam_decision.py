"""Approved / rejected requests through SAMConnector -> ingress-sam -> SAMNormalizer, and that new requests still work."""
import json
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

import azure.functions as func

from sam import connector, decision_db, decision_handler, normalizer
from sam.decision_payload import is_decision, prepare_decision_event
from sam.payload import prepare_sam_event

TEMPLATE = "https://sam.example.com/request/{requestId}"
REQUEST_ID = "5d3f7c3e-0a43-4a69-9f0e-1b6a2f6a9c11"


def user_function(builder):
    """The plain Python function behind an Azure Functions decorator."""
    return builder._function.get_user_function()


def decision_event(**changes):
    event = {
        "sourceSystem": "SAM", "sourceRecordId": REQUEST_ID, "referenceNumber": "SAM-2026-0029",
        "eventType": "RequestApproved", "status": "Approved", "version": 2,
        "requesterEmail": "Requester@Example.com", "approverEmail": "approver@example.com",
        "requesterName": "Rita Requester", "approverName": "Arun Approver",
        "decidedByEmail": "approver@example.com", "decidedByName": "Arun Approver", "comments": "Looks fine",
        "title": "Request for the sales team approval", "amount": 300000, "currency": "INR",
        "department": "Sales", "priority": "Critical", "occurredAt": "2026-12-17T10:15:00Z",
    }
    event.update(changes)
    return event


def created_event(**changes):
    event = {
        "sourceSystem": "SAM", "sourceRecordId": REQUEST_ID, "referenceNumber": "SAM-2026-0029",
        "eventType": "RequestCreated", "status": "Pending", "version": 1,
        "requesterEmail": "requester@example.com", "approverEmail": "approver@example.com",
        "title": "Request for the sales team approval", "amount": 300000, "currency": "INR",
        "priority": "Medium", "description": "sample", "occurredAt": "2026-12-17T10:00:00Z",
    }
    event.update(changes)
    return event


class DecisionPayloadTests(unittest.TestCase):
    def test_approved(self):
        queue, payload = prepare_decision_event(decision_event(), TEMPLATE)
        self.assertEqual(queue, "ingress-sam")
        self.assertEqual(payload["status"], "Approved")
        self.assertEqual(payload["requesterEmail"], "requester@example.com")
        self.assertEqual(payload["priority"], "High")  # Critical is not accepted by the notification table
        self.assertEqual(payload["deepLink"], f"https://sam.example.com/request/{REQUEST_ID}")

    def test_same_action_as_creation_but_different_event(self):
        _, created = prepare_sam_event(created_event(), TEMPLATE)
        _, decided = prepare_decision_event(decision_event(), TEMPLATE)
        self.assertEqual(created["actionId"], decided["actionId"])
        self.assertNotEqual(created["eventId"], decided["eventId"])

    def test_repeat_gives_same_event(self):
        self.assertEqual(prepare_decision_event(decision_event(), TEMPLATE), prepare_decision_event(decision_event(), TEMPLATE))

    def test_rejected(self):
        _, payload = prepare_decision_event(decision_event(eventType="RequestRejected", status="Rejected"), TEMPLATE)
        self.assertEqual(payload["status"], "Rejected")

    def test_bad_events(self):
        for field, value in [
            ("eventType", "RequestCreated"), ("status", "Pending"), ("status", "Rejected"), ("version", 1),
            ("version", "2"), ("sourceRecordId", "../abc"), ("requesterEmail", "nope"), ("sourceSystem", "X"),
            ("occurredAt", "2026-12-17"), ("title", ""),
        ]:
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                prepare_decision_event(decision_event(**{field: value}), TEMPLATE)

    def test_bad_template(self):
        with self.assertRaises(RuntimeError):
            prepare_decision_event(decision_event(), "http://sam.example.com/{requestId}")

    def test_is_decision(self):
        self.assertTrue(is_decision(decision_event()))
        self.assertFalse(is_decision(created_event()))
        self.assertFalse(is_decision("text"))


class RequesterNotificationTests(unittest.TestCase):
    def test_content(self):
        _, data = prepare_decision_event(decision_event(), TEMPLATE)
        note = decision_handler.requester_notification(data)
        self.assertEqual(note["recipient_email"], "requester@example.com")
        self.assertEqual(note["event_id"], data["eventId"])
        self.assertTrue(note["title"].startswith("SAM-2026-0029 approved:"))
        self.assertIn("Decided by: Arun Approver", note["message"])
        self.assertIn("Comments: Looks fine", note["message"])
        self.assertIn("Amount: INR 300000", note["message"])
        self.assertEqual(note["payload"]["status"], "Approved")  # UAI shows the item as completed with this outcome
        self.assertEqual(note["payload"]["sender"], "Arun Approver")
        self.assertIn(note["priority"], ("Low", "Medium", "High"))

    def test_title_fits_the_column(self):
        _, data = prepare_decision_event(decision_event(title="x" * 250), TEMPLATE)
        self.assertLessEqual(len(decision_handler.requester_notification(data)["title"]), 255)


class FakeCursor:
    def __init__(self, rows):
        self.rows, self.updates = rows, []

    def execute(self, sql, params=None):
        if sql.lstrip().startswith("UPDATE sh_uai.Notifications"):
            self.updates.append(params)

    def fetchall(self):
        return self.rows


class MarkDecidedTests(unittest.TestCase):
    def run_with(self, rows):
        cursor = FakeCursor(rows)

        @contextmanager
        def fake_transaction():
            yield cursor

        with mock.patch.object(decision_db, "db_transaction", fake_transaction), \
                mock.patch.object(decision_db, "requeue_bot_card") as requeue:
            count = decision_db.mark_decided(REQUEST_ID, "Approver@Example.com", "evt", "Approved", "ok", "2026-12-17T10:15:00Z")
        cursor.requeue = requeue
        return count, cursor

    def test_updates_payload_and_keeps_other_fields(self):
        count, cursor = self.run_with([{"NotificationId": "n1", "Payload": json.dumps({"referenceNumber": "SAM-1"})}])
        self.assertEqual(count, 1)
        saved = json.loads(cursor.updates[0][0])
        self.assertEqual(saved["status"], "Approved")
        self.assertEqual(saved["referenceNumber"], "SAM-1")
        self.assertEqual(saved["completedDate"], "2026-12-17T10:15:00Z")
        cursor.requeue.assert_called_once_with(cursor, "n1")

    def test_repeated_decision_does_not_reset_card_delivery_attempts(self):
        payload = {"status": "Approved", "decisionComments": "ok", "completedDate": "2026-12-17T10:15:00Z"}
        _, cursor = self.run_with([{"NotificationId": "n1", "Payload": json.dumps(payload)}])
        cursor.requeue.assert_not_called()

    def test_broken_payload_is_replaced(self):
        _, cursor = self.run_with([{"NotificationId": "n1", "Payload": "not json"}])
        self.assertEqual(json.loads(cursor.updates[0][0])["status"], "Approved")

    def test_no_notification_is_fine(self):
        self.assertEqual(self.run_with([])[0], 0)


class HandleDecisionTests(unittest.TestCase):
    def setUp(self):
        _, self.data = prepare_decision_event(decision_event(), TEMPLATE)
        self.published = []

        @contextmanager
        def fake_sender(queue):
            yield queue

        self.patches = [
            mock.patch.object(decision_handler, "mark_decided", return_value=1),
            mock.patch.object(decision_handler, "queue_sender", fake_sender),
            mock.patch.object(decision_handler, "publish", lambda queue, body: self.published.append((queue, body))),
        ]
        self.mark = self.patches[0].start()
        for patch in self.patches[1:]:
            patch.start()
        self.addCleanup(mock.patch.stopall)

    def result(self, *statuses):
        return {"notificationId": "n-req", "created": True,
                "outboxes": [{"outboxId": 10 + i, "outboxStatus": s, "channel": "TeamsActivity"} for i, s in enumerate(statuses)]}

    def test_marks_approver_saves_requester_and_publishes_alert(self):
        with mock.patch.object(decision_handler, "save_notification", return_value=self.result("Pending")) as save:
            decision_handler.handle_decision(self.data)
        self.mark.assert_called_once_with(REQUEST_ID, "approver@example.com", self.data["eventId"], "Approved", "Looks fine", "2026-12-17T10:15:00Z")
        self.assertEqual(save.call_args.kwargs["recipient_email"], "requester@example.com")
        self.assertEqual(self.published[0][0], "notify-teams")
        self.assertEqual(self.published[0][1]["outboxId"], 10)
        self.assertEqual(self.published[0][1]["channel"], "TeamsActivity")

    def test_alert_already_sent_is_not_published_again(self):
        with mock.patch.object(decision_handler, "save_notification", return_value=self.result("Sent")):
            decision_handler.handle_decision(self.data)
        self.assertEqual(self.published, [])

    def test_requester_without_uai_account_is_skipped_without_retry(self):
        with mock.patch.object(decision_handler, "save_notification", side_effect=ValueError("No active UAI user found for x")):
            decision_handler.handle_decision(self.data)  # does not raise
        self.assertEqual(self.published, [])
        self.mark.assert_called_once()  # the approver's item was still updated

    def test_other_errors_are_retried(self):
        with mock.patch.object(decision_handler, "save_notification", side_effect=ValueError("Existing event has a different recipient")):
            with self.assertRaises(ValueError):
                decision_handler.handle_decision(self.data)
        with mock.patch.object(decision_handler, "save_notification", side_effect=RuntimeError("db down")):
            with self.assertRaises(RuntimeError):
                decision_handler.handle_decision(self.data)


class ConnectorTests(unittest.TestCase):
    def post(self, body):
        sent = []

        @contextmanager
        def fake_sender(queue):
            yield queue

        request = func.HttpRequest("POST", "/api/sam/events", body=json.dumps(body).encode(), headers={})
        with mock.patch.dict("os.environ", {"SAM_DETAIL_URL_TEMPLATE": TEMPLATE}), \
                mock.patch.object(connector, "queue_sender", fake_sender), \
                mock.patch.object(connector, "publish", lambda queue, payload: sent.append((queue, payload))):
            response = user_function(connector.sam_connector)(request)
        return response, sent

    def test_decision_goes_to_ingress_sam(self):
        response, sent = self.post(decision_event())
        self.assertEqual(response.status_code, 202)
        self.assertEqual(sent[0][0], "ingress-sam")
        self.assertEqual(sent[0][1]["eventType"], "RequestApproved")

    def test_new_request_is_unchanged(self):
        response, sent = self.post(created_event())
        self.assertEqual(response.status_code, 202)
        self.assertEqual(sent[0][0], "ingress-sam")
        queue, expected = prepare_sam_event(created_event(), TEMPLATE)
        self.assertEqual(sent[0][1], expected)  # exactly what the original validation produces

    def test_bad_decision_is_rejected(self):
        response, sent = self.post(decision_event(version=1))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(sent, [])

    def test_unknown_event_type_is_still_rejected(self):
        self.assertEqual(self.post(created_event(eventType="RequestDeleted"))[0].status_code, 400)


class NormalizerTests(unittest.TestCase):
    def run_message(self, body):
        message = SimpleNamespace(message_id="m1", get_body=lambda: json.dumps(body).encode())
        published = []

        @contextmanager
        def fake_sender(queue):
            yield queue

        saved = {"notificationId": "n1", "created": True, "outboxes": [{"outboxId": 5, "outboxStatus": "Pending", "channel": "TeamsActivity"}]}
        with mock.patch.object(normalizer, "save_notification", return_value=saved) as save, \
                mock.patch.object(normalizer, "handle_decision") as handle, \
                mock.patch.object(normalizer, "queue_sender", fake_sender), \
                mock.patch.object(normalizer, "publish", lambda queue, body: published.append((queue, body))):
            user_function(normalizer.sam_normalizer)(message)
        return save, handle, published

    def test_decision_is_handled_and_does_not_use_the_new_request_path(self):
        _, data = prepare_decision_event(decision_event(), TEMPLATE)
        save, handle, published = self.run_message(data)
        handle.assert_called_once_with(data)
        save.assert_not_called()
        self.assertEqual(published, [])

    def test_new_request_still_creates_the_approvers_notification(self):
        _, data = prepare_sam_event(created_event(), TEMPLATE)
        save, handle, published = self.run_message(data)
        handle.assert_not_called()
        kwargs = save.call_args.kwargs
        self.assertEqual(kwargs["recipient_email"], "approver@example.com")
        self.assertEqual(kwargs["source_app"], "SAM")
        self.assertEqual(kwargs["event_id"], data["eventId"])
        self.assertEqual(kwargs["title"], "Request for the sales team approval")
        self.assertEqual(published[0][0], "notify-teams")
        self.assertEqual(published[0][1]["outboxId"], 5)


if __name__ == "__main__":
    unittest.main()
