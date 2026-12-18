from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import bridge_client
import termux_full_adb_bridge as bridge


class PairingFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.admin_file = Path(self.temp.name) / "admin.key"
        self.admin_file.write_text("test-admin-secret\n", encoding="ascii")
        self.audit_file = Path(self.temp.name) / "audit.log"
        self.jobs_dir = Path(self.temp.name) / "jobs"
        self.patches = [
            patch.object(bridge, "ADMIN_FILE", self.admin_file),
            patch.object(bridge, "AUDIT_FILE", self.audit_file),
            patch.object(bridge, "JOB_DIR", self.jobs_dir),
            patch.object(bridge, "JOBS", {}),
            patch.object(bridge, "TOKEN", ""),
            patch.object(bridge, "PAIRINGS", {}),
            patch.object(bridge, "NONCES", {}),
        ]
        for item in self.patches:
            item.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def admin(self, path: str, payload: dict | None = None) -> dict:
        raw = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            self.base_url + path, data=raw, method="POST" if raw else "GET",
            headers={"X-Bridge-Admin": "test-admin-secret", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=3) as response:
            return json.loads(response.read())

    def test_pair_requires_local_approval_then_hmac_authenticates(self) -> None:
        client = bridge_client.BridgeClient.pair(self.base_url, "unit-test", wait=False)
        pending = self.admin("/pair/pending")["pending"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["request_id"], client.request_id)
        self.assertEqual(pending[0]["client_name"], "unit-test")
        with self.assertRaises(RuntimeError):
            client.request("POST", "/termux/run", {"command": "printf must-not-run"})

        self.admin("/pair/approve",  {"request_id": client.request_id})
        status = client.request("GET", f"/pair/status/{client.request_id}")
        self.assertEqual(status["state"], "approved")
        result = client.request("POST", "/termux/run", {"command": "printf unit-ok"})
        self.assertEqual(result["stdout"], "unit-ok")
        self.assertEqual(result["returncode"], 0)
        audit = self.audit_file.read_text(encoding="utf-8")
        self.assertIn('"endpoint":"termux/run"', audit)
        self.assertIn(f'"session":"{client.request_id}"', audit)
        self.assertIn('"status":"http=200,returncode=0"', audit)
        self.assertNotIn("printf unit-ok", audit)
        self.assertNotIn("unit-ok", audit)
        self.assertEqual(self.audit_file.stat().st_mode & 0o777, 0o600)
        self.admin("/pair/revoke",  {"request_id": client.request_id})
        with self.assertRaises(RuntimeError):
            client.request("POST", "/termux/run", {"command": "printf should-not-run"})

    def test_long_job_streams_output_and_completes(self) -> None:
        client = bridge_client.BridgeClient.pair(self.base_url, "job-test", wait=False)
        self.admin("/pair/approve", {"request_id": client.request_id})
        started = client.request("POST", "/termux/start", {"command": "printf job-output-ok"})
        deadline = time.monotonic() + 5
        result = None
        while time.monotonic() < deadline:
            result = client.request("GET", f"/termux/job/{started['job_id']}")
            if not result["running"]:
                break
            time.sleep(0.05)
        self.assertIsNotNone(result)
        self.assertFalse(result["running"], "job did not finish before the test timeout")
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["output"], "job-output-ok")
        audit = self.audit_file.read_text(encoding="utf-8")
        accepted_at = audit.index('"status":"http=202,accepted"')
        completed_at = audit.index('"status":"job_returncode=0"')
        self.assertLess(accepted_at, completed_at)
        self.assertIn('"endpoint":"termux/start"', audit)

    def test_replayed_signature_is_rejected(self) -> None:
        client = bridge_client.BridgeClient.pair(self.base_url, "replay-test", wait=False)
        self.admin("/pair/approve", {"request_id": client.request_id})
        path = f"/pair/status/{client.request_id}"
        auth = client._authorization("GET", path, b"")
        req = urllib.request.Request(self.base_url + path, headers={"Authorization": auth})
        with urllib.request.urlopen(req, timeout=3) as response:
            self.assertEqual(json.loads(response.read())["state"], "approved")
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(req, timeout=3)
        self.assertEqual(error.exception.code, 401)

    def test_remote_pairing_requires_https(self) -> None:
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            bridge_client.BridgeClient.pair("http://example.invalid", wait=False)

    def test_pairing_key_must_be_exactly_32_bytes(self) -> None:
        payload = json.dumps({"client_name": "bad", "session_key": "short"}).encode()
        req = urllib.request.Request(self.base_url + "/pair/request", data=payload,
                                     headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(req, timeout=3)
        self.assertEqual(error.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
