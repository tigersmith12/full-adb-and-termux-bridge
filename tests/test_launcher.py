from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class LauncherTests(unittest.TestCase):
    def test_launcher_forces_legacy_bearer_mode_off(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            bin_dir = root / "bin"
            home.mkdir()
            bin_dir.mkdir()
            captured_env = root / "bridge-env.txt"

            python_stub = bin_dir / "python"
            python_stub.write_text(
                "#!/bin/sh\n"
                "printf 'legacy=%s\\n' \"${ADB_BRIDGE_ALLOW_LEGACY_TOKEN-UNSET}\" > \"$CAPTURE_FILE\"\n"
                "printf 'token=%s\\n' \"${ADB_BRIDGE_TOKEN-UNSET}\" >> \"$CAPTURE_FILE\"\n"
                "exec sleep 20\n",
                encoding="utf-8",
            )
            cloudflared_stub = bin_dir / "cloudflared"
            cloudflared_stub.write_text(
                "#!/bin/sh\n"
                "echo 'https://unit-test.trycloudflare.com'\n"
                "exec sleep 20\n",
                encoding="utf-8",
            )
            tail_stub = bin_dir / "tail"
            tail_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            for stub in (python_stub, cloudflared_stub, tail_stub):
                stub.chmod(0o755)

            env = os.environ.copy()
            env.update({
                "HOME": str(home),
                "PATH": f"{bin_dir}:{env.get('PATH', '/usr/bin:/bin')}",
                "CAPTURE_FILE": str(captured_env),
                "ADB_BRIDGE_ALLOW_LEGACY_TOKEN": "1",
                "ADB_BRIDGE_TOKEN": "must-not-be-inherited",
            })
            result = subprocess.run(
                ["bash", str(ROOT / "start_bridge.sh")],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            captured = captured_env.read_text(encoding="utf-8")
            self.assertIn("legacy=0", captured)
            self.assertIn("token=UNSET", captured)


if __name__ == "__main__":
    unittest.main()
