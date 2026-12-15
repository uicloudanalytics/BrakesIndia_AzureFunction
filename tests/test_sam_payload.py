import unittest
from pathlib import Path
import json
from sam.payload import prepare_sam_event

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = 'https://sam.example.com/requests/{requestId}'

class SAMTests(unittest.TestCase):
    def setUp(self):
        self.created = json.loads((ROOT/'examples/sam_created.json').read_text())
        self.approved = json.loads((ROOT/'examples/sam_approved.json').read_text())

    def test_created(self):
        queue, payload = prepare_sam_event(self.created, TEMPLATE)
        self.assertEqual(queue, 'ingress-sam')
        self.assertEqual(payload['deepLink'], 'https://sam.example.com/requests/SAM-10001')
        self.assertEqual(payload['amount'], '500000.00')
        self.assertEqual(payload['subject'], 'Machinery purchase')
        self.assertEqual(payload['status'], 'Pending')

    def test_status(self):
        _, created = prepare_sam_event(self.created, TEMPLATE)
        queue, approved = prepare_sam_event(self.approved, TEMPLATE)
        self.assertEqual(queue, 'status-update')
        self.assertEqual(created['actionId'], approved['actionId'])
        self.assertNotEqual(created['eventId'], approved['eventId'])
        self.assertEqual(approved['status'], 'Approved')

    def test_retry_id(self):
        self.assertEqual(prepare_sam_event(self.created, TEMPLATE), prepare_sam_event(self.created, TEMPLATE))

    def test_bad_event(self):
        for field, value in [('eventType','Unknown'), ('recipientId','bad'), ('version',2), ('amount','NaN'), ('amount',5), ('requestId','../abc'), ('occurredAt','2026-12-15'), ('status','Approved')]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                prepare_sam_event(dict(self.created, **{field:value}), TEMPLATE)

    def test_bad_template(self):
        for template in ['http://sam.example.com/{requestId}', 'https://{requestId}.example.com/a', 'https://sam.example.com/requests', 'https://user:pass@sam.example.com/{requestId}']:
            with self.subTest(template=template), self.assertRaises(RuntimeError):
                prepare_sam_event(self.created, template)

if __name__ == '__main__':
    unittest.main()
