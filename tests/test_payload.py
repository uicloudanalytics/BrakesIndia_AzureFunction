import unittest
from outlook.payload import prepare_outlook_payload
from common.helperfunctions import generate_action_id


class PayloadTests(unittest.TestCase):
    def setUp(self):
        self.message = {"id": "test-id", "subject": "Approval Required", "webLink": "https://outlook.office.com/mail/test", "bodyPreview": "x" * 600, "from": {"emailAddress": {"address": "sender@example.com"}}}

    def test_payload(self):
        result = prepare_outlook_payload(self.message, "USER@example.com", "recipient")
        self.assertEqual(result["deepLink"], self.message["webLink"])
        self.assertEqual(result["source"], "Outlook")
        self.assertEqual(result["status"], "Pending")
        self.assertEqual(result["recipientId"], "recipient")
        self.assertEqual(len(result["description"]), 500)
        self.assertEqual(result["actionId"], generate_action_id("user@example.com", "test-id"))

    def test_stable_id(self):
        self.assertEqual(generate_action_id("USER@example.com", "abc"), generate_action_id("user@example.com", "abc"))
        self.assertNotEqual(generate_action_id("a@example.com", "abc"), generate_action_id("b@example.com", "abc"))

    def test_missing_link(self):
        self.message["webLink"] = ""
        with self.assertRaises(ValueError):
            prepare_outlook_payload(self.message, "user@example.com", "recipient")

    def test_invalid_link(self):
        self.message["webLink"] = "javascript:alert(1)"
        with self.assertRaises(ValueError):
            prepare_outlook_payload(self.message, "user@example.com", "recipient")

    def test_missing_id(self):
        del self.message["id"]
        with self.assertRaises(ValueError):
            prepare_outlook_payload(self.message, "user@example.com", "recipient")
