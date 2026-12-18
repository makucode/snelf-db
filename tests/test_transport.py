import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch, MagicMock

from snelf_db.api import DBError, request_board, HOST, BASE
from snelf_db.watch import monitor_health, record_heartbeat


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        (self.path / "db_client_id").write_text("test-client")
        (self.path / "db_api_key").write_text("test-secret")
        self.env = patch.dict(os.environ, {"SNELF_DB_SECRETS": str(self.path), "HERMES_HOME": str(self.path)})
        self.env.start()
        self.now = datetime(2026, 12, 18, 11, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_exact_headers_and_payload(self):
        with patch("snelf_db.api.http.client.HTTPSConnection") as https:
            conn = https.return_value
            conn.getresponse.return_value.status = 200
            conn.getresponse.return_value.read.return_value = b'{"departures":[]}'
            self.assertEqual(request_board("departures", "8000152", self.now, self.now + timedelta(minutes=30)), [])
            self.assertEqual(https.call_args.args[0], HOST)
            method, url, body, headers = conn.request.call_args.args
            self.assertEqual((method, url), ("POST", BASE + "/departures"))
            self.assertEqual(headers["DB-Client-Id"], "test-client")
            self.assertEqual(headers["DB-Api-Key"], "test-secret")
            payload = json.loads(body)
            self.assertFalse(payload["noCancellations"])
            self.assertEqual(payload["stopPlaceOrStation"]["evaNumbers"], ["8000152"])
            self.assertIn("timeEnd", payload["timeWindow"])
            conn.close.assert_called_once()

    def test_auth_failure_does_not_expose_secrets(self):
        with patch("snelf_db.api.http.client.HTTPSConnection") as https:
            conn = https.return_value
            conn.getresponse.return_value.status = 401
            with self.assertRaisesRegex(DBError, "OpenBoards HTTP 401") as err:
                request_board("departures", "8000152", self.now, self.now + timedelta(minutes=30))
            self.assertNotIn("test-secret", str(err.exception))
            self.assertNotIn("test-client", str(err.exception))
            conn.close.assert_called_once()

    def test_missing_secret(self):
        (self.path / "db_api_key").unlink()
        with self.assertRaisesRegex(DBError, "DB-Secrets fehlen"):
            request_board("departures", "8000152", self.now, self.now + timedelta(minutes=30))

    def test_heartbeat(self):
        self.assertFalse(monitor_health()["recent"])
        record_heartbeat()
        self.assertTrue(monitor_health()["recent"])


if __name__ == "__main__":
    unittest.main()
