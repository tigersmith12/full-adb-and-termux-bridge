from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import termux_full_adb_bridge as bridge


class AuditLogTests(unittest.TestCase):
    def test_metadata_only_log_rotates_and_is_private(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            audit_file = Path(temporary) / "private" / "audit.log"
            with patch.object(bridge, "AUDIT_FILE", audit_file), \
                 patch.object(bridge, "MAX_AUDIT_BYTES", 180), \
                 patch.object(bridge, "AUDIT_BACKUPS", 2):
                for index in range(5):
                    bridge.audit_event("request", "termux/run", "session-id", f"http=200,returncode={index}")

            files = sorted(audit_file.parent.glob("audit.log*"))
            self.assertLessEqual(len(files), 3)
            self.assertTrue(audit_file.exists())
            for path in files:
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            content = audit_file.read_text(encoding="utf-8")
            self.assertIn('"endpoint":"termux/run"', content)
            self.assertIn('"session":"session-id"', content)
            self.assertNotIn("command", content)
            self.assertNotIn("arguments", content)
            self.assertNotIn("output", content)


if __name__ == "__main__":
    unittest.main()
