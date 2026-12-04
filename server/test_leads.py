import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import leads


class IntakeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(leads, "DB", os.path.join(self.tmp.name, "leads.sqlite3"))
        p.start()
        self.addCleanup(p.stop)
        self.data = dict(request_id=str(uuid4()), phone="+7 (000) 000-00-00",
                         name="Тестовая заявка", volume="1", category="reagent", consent=True)

    def submit(self, data, origin="https://iceforcerus.com", content_type="application/json"):
        raw = json.dumps(data).encode()
        result = []
        response = leads.application({
            "PATH_INFO": "/api/leads", "REQUEST_METHOD": "POST", "HTTP_ORIGIN": origin,
            "CONTENT_TYPE": content_type, "CONTENT_LENGTH": str(len(raw)), "wsgi.input": io.BytesIO(raw),
        }, lambda status, _headers: result.append(status))
        return result[0].split()[0], json.loads(b"".join(response))["accepted"]

    def test_accept_duplicate_and_conflict(self):
        self.assertEqual(self.submit(self.data), ("202", True))
        self.assertEqual(self.submit(self.data), ("202", True))
        self.assertEqual(self.submit({**self.data, "volume": "2"}), ("409", False))
        with leads.database() as conn:
            rows = conn.execute("SELECT id, payload FROM lead").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0][1])["category"], "reagent")

    def test_validation(self):
        self.assertEqual(self.submit({**self.data, "consent": False}), ("400", False))
        self.assertEqual(self.submit({**self.data, "phone": "123"}), ("400", False))
        self.assertEqual(self.submit({**self.data, "category": "invalid"}), ("400", False))
        self.assertEqual(self.submit(self.data, origin="https://example.com"), ("403", False))
        self.assertEqual(self.submit(self.data, content_type="text/plain"), ("415", False))
        self.assertEqual(self.submit({**self.data, "name": "A" * 5000}), ("413", False))

    def test_notification_retry_no_pii(self):
        self.assertEqual(self.submit(self.data), ("202", True))
        def fail(_uid):
            raise RuntimeError("test SMTP failure")
        with self.assertRaises(RuntimeError):
            leads.notify_pending(fail)
        received = []
        with patch.dict(os.environ, {"ICEF_SMTP_FROM": "site@example.com", "ICEF_NOTIFY_TO": "owner@example.com"}):
            leads.notify_pending(lambda uid: received.append(leads.notification(uid)))
            leads.notify_pending(lambda uid: self.fail("sent already"))
        self.assertEqual(len(received), 1)
        self.assertIn(self.data["request_id"], received[0].get_content())
        self.assertNotIn(self.data["phone"], received[0].get_content())
        self.assertNotIn(self.data["name"], received[0].get_content())


if __name__ == "__main__":
    unittest.main()
