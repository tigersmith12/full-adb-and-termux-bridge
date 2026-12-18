from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import termux_full_adb_bridge as bridge


class JobRetentionTests(unittest.TestCase):
    def test_job_output_keeps_a_bounded_tail(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log_path = Path(temporary) / "job.log"
            data = b"x" * (bridge.MAX_JOB_LOG_BYTES + 40_000) + b"FINAL-MARKER"
            with patch.object(bridge, "JOBS", {}):
                bridge._stream_job_output("test-job", io.BytesIO(data), log_path)

            saved = log_path.read_bytes()
            self.assertLessEqual(len(saved), bridge.MAX_JOB_LOG_BYTES)
            self.assertTrue(saved.startswith(b"[older output omitted;"))
            self.assertTrue(saved.endswith(b"FINAL-MARKER"))

    def test_completed_job_expires_and_its_log_is_removed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log_path = Path(temporary) / "expired.log"
            log_path.write_text("old output", encoding="utf-8")
            finished = 1_000.0
            fake_process = SimpleNamespace(poll=lambda: 0)
            jobs = {"expired": {
                "process": fake_process,
                "log_path": str(log_path),
                "completed_at": finished,
            }}
            with patch.object(bridge, "JOBS", jobs):
                bridge.cleanup_jobs(now=finished + bridge.JOB_RETENTION_SECONDS + 1)
                self.assertEqual(jobs, {})
                self.assertFalse(log_path.exists())

    def test_startup_removes_orphaned_temporary_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            job_dir = Path(temporary) / "jobs"
            job_dir.mkdir()
            orphan = job_dir / "interrupted.tmp"
            orphan.write_text("partial log", encoding="utf-8")
            with patch.object(bridge, "JOB_DIR", job_dir):
                bridge.cleanup_stale_job_files()
            self.assertFalse(orphan.exists())

    def test_retained_completed_job_count_is_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            jobs = {}
            for index in range(bridge.MAX_RETAINED_JOBS + 3):
                log_path = Path(temporary) / f"{index}.log"
                log_path.write_text(str(index), encoding="utf-8")
                jobs[str(index)] = {
                    "process": SimpleNamespace(poll=lambda: 0),
                    "log_path": str(log_path),
                    "completed_at": 10_000.0 + index,
                }
            with patch.object(bridge, "JOBS", jobs):
                bridge.cleanup_jobs(now=20_000.0)
                self.assertEqual(len(jobs), bridge.MAX_RETAINED_JOBS)
                self.assertNotIn("0", jobs)
                self.assertNotIn("1", jobs)
                self.assertNotIn("2", jobs)


if __name__ == "__main__":
    unittest.main()
