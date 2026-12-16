import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DAEMON_DIR = Path(__file__).resolve().parent.parent / "daemon"


class InstallTest(unittest.TestCase):
    """Roda o install.sh com HOME temporário e um systemctl falso."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.config = self.home / ".config/life360/config.json"
        self.state = self.home / ".local/state/life360"
        self.unit = self.home / ".config/systemd/user/life360d.service"
        self.calls = Path(tmp.name) / "calls"
        self.home.mkdir()

        fake = Path(tmp.name) / "bin/systemctl"
        fake.parent.mkdir()
        fake.write_text('#!/bin/sh\necho "$*" >> "$CALLS"\n')
        fake.chmod(0o755)
        self.env = os.environ | {
            "HOME": str(self.home), "CALLS": str(self.calls),
            "PATH": f"{fake.parent}:{os.environ['PATH']}"}

    def write_config(self, mode=0o600):
        self.config.parent.mkdir(parents=True)
        self.config.write_text('{"token": "x"}')
        self.config.chmod(mode)

    def run_script(self, *args, source=DAEMON_DIR):
        return subprocess.run(["bash", str(source / "install.sh"), *args], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def systemctl_calls(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def verify(self):
        if not shutil.which("systemd-analyze"):
            return
        result = subprocess.run(["systemd-analyze", "--user", "verify", str(self.unit)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("life360d", result.stderr)

    def test_install(self):
        self.write_config()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        unit = self.unit.read_text()
        self.assertNotIn("@DAEMON@", unit)
        self.assertIn(f'ExecStart="{DAEMON_DIR}/life360d.py"\n', unit)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(self.systemctl_calls(), [
            "--user daemon-reload", "--user try-restart life360d.service",
            "--user enable --now life360d.service"])
        self.verify()

    def test_path_with_special_characters(self):
        self.write_config()
        source = self.home / "a b & 100%h"
        shutil.copytree(DAEMON_DIR, source, ignore=shutil.ignore_patterns("__pycache__"))
        result = self.run_script(source=source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'ExecStart="{self.home}/a b & 100%%h/life360d.py"\n', self.unit.read_text())
        self.verify()

    def test_missing_config_does_not_start(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn("config.json", result.stderr)
        self.assertFalse(self.unit.exists())
        self.assertEqual(self.systemctl_calls(), [])

    def test_open_config_permission_is_fixed(self):
        self.write_config(0o644)
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("644", result.stderr)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)

    def test_uninstall_keeps_config_and_state(self):
        self.write_config()
        self.run_script()
        self.calls.unlink()
        result = self.run_script("--uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.unit.exists())
        self.assertTrue(self.config.exists() and self.state.is_dir())
        self.assertIn(str(self.config), result.stdout)
        self.assertIn(str(self.state), result.stdout)
        self.assertEqual(self.systemctl_calls(), [
            "--user disable --now life360d.service", "--user daemon-reload"])
        self.assertEqual(self.run_script("--uninstall").returncode, 0, "repetir não é erro")


if __name__ == "__main__":
    unittest.main()
