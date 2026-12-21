"""sam-actions consumer: calls SAM's decision API and records the outcome."""
import json
import unittest
from types import SimpleNamespace
from unittest import mock

import requests

from sam import action_consumer as ac

MESSAGE = {
    "actionRequestId": "a1", "notificationId": "n1", "sourceRecordId": "req-1",
    "action": "Approve", "performedBy": "approver@example.com", "comments": "ok",
}
ENV = {"SAM_API_URL": "https://sam.example.com/", "SAM_ACTION_KEY": "secret"}


def reply(code, body=None):
    return SimpleNamespace(status_code=code, json=lambda: body if body is not None else {})


class ProcessActionTests(unittest.TestCase):
    def setUp(self):
        self.statuses = []
        patches = [
            mock.patch.dict("os.environ", ENV),
            mock.patch.object(ac, "set_action_status", lambda *a, **k: self.statuses.append((a, k)) or True),
            mock.patch.object(ac, "mark_decided"),
        ]
        self.env, _, self.mark = [p.start() for p in patches]
        self.addCleanup(mock.patch.stopall)

    def run_with(self, response, delivery=1):
        with mock.patch.object(ac.requests, "post", return_value=response) as post:
            try:
                ac.process_action(dict(MESSAGE), delivery)
                error = None
            except ac.RetryableError as exc:
                error = exc
        return post, error

    def final_status(self):
        return self.statuses[-1][0][1]

    def test_success_calls_sam_and_marks_notification(self):
        post, error = self.run_with(reply(200, {"status": "Approved"}))
        self.assertIsNone(error)
        self.assertEqual(post.call_args.args[0], "https://sam.example.com/api/sam/integration/requests/req-1/decision")
        self.assertEqual(post.call_args.kwargs["json"], {
            "action": "Approve", "performedBy": "approver@example.com", "comments": "ok", "actionRequestId": "a1"})
        self.assertEqual(post.call_args.kwargs["headers"], {"X-API-Key": "secret"})
        self.mark.assert_called_once()
        self.assertEqual(self.mark.call_args.args[:5], ("req-1", "approver@example.com", "a1", "Approved", "ok"))
        self.assertEqual(self.final_status(), "Completed")

    def test_refusal_is_failed_without_retry(self):
        for code in (400, 403, 404, 409):
            self.statuses.clear()
            _, error = self.run_with(reply(code, {"message": "Not the approver"}))
            self.assertIsNone(error)
            self.assertEqual(self.final_status(), "Failed")
            self.assertEqual(self.statuses[-1][1]["error"], "Not the approver")
        self.mark.assert_not_called()

    def test_server_error_is_retried_then_failed_on_last_delivery(self):
        _, error = self.run_with(reply(503))
        self.assertIsInstance(error, ac.RetryableError)
        self.assertEqual(self.statuses[-1][0][1], "Processing")
        _, error = self.run_with(reply(503), delivery=ac.MAX_DELIVERY)
        self.assertIsInstance(error, ac.RetryableError)
        self.assertEqual(self.final_status(), "Failed")

    def test_timeout_is_retried(self):
        with mock.patch.object(ac.requests, "post", side_effect=requests.Timeout()):
            with self.assertRaises(ac.RetryableError):
                ac.process_action(dict(MESSAGE))

    def test_already_completed_action_is_not_sent_again(self):
        with mock.patch.object(ac, "set_action_status", return_value=False), \
                mock.patch.object(ac.requests, "post") as post:
            ac.process_action(dict(MESSAGE))
        post.assert_not_called()

    def test_bad_messages(self):
        for change in ({"action": "Delete"}, {"actionRequestId": ""}, {"sourceRecordId": "../x"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                ac.validate({**MESSAGE, **change})


class TriggerTests(unittest.TestCase):
    def call(self, body):
        message = SimpleNamespace(message_id="m1", delivery_count=1, get_body=lambda: body)
        with mock.patch.object(ac, "process_action") as process:
            ac.sam_action_consumer._function.get_user_function()(message)
        return process

    def test_valid_message_is_processed(self):
        self.call(json.dumps(MESSAGE).encode()).assert_called_once_with(MESSAGE, 1)

    def test_malformed_message_is_dropped_not_retried(self):
        self.call(b"not json").assert_not_called()


if __name__ == "__main__":
    unittest.main()
