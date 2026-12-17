try:
    import fcntl
except ImportError:  # Windows does not provide POSIX file locking.
    fcntl = None
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import codex_watchdog as watchdog


@unittest.skipUnless(os.name == "posix", "POSIX watchdog")
class WatchdogTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "codex home"
        self.home.mkdir()
        self.state_root = self.root / "state"
        self.binary = self.root / "fake codex"
        self.binary.write_text("""#!/usr/bin/env python3
import json, os, pathlib, sys, time
root = pathlib.Path(os.environ["CODEX_HOME"])
with (root / "calls").open("a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
behavior = (root / "behavior").read_text()
if sys.argv[1:] == ["app-server", "daemon", "restart"]:
    sys.exit(1 if behavior == "restart-fails" else 0)
if behavior == "hang":
    time.sleep(30)
elif behavior == "invalid":
    print("bad json")
elif behavior == "exit":
    sys.exit(2)
else:
    print(json.dumps({"mode": "daemon", "status": "connected" if behavior == "healthy" else "connecting", "timedOut": behavior != "healthy"}))
""")
        self.binary.chmod(0o755)
        self.directory = watchdog.profile_dir(self.state_root, self.home)
        self.args = [sys.executable, str(Path(watchdog.__file__).resolve()),
                     "--codex", str(self.binary), "--codex-home", str(self.home),
                     "--state-dir", str(self.state_root), "--check-timeout", "1",
                     "--restart-timeout", "2"]

    def run_watchdog(self, behavior, *extra):
        (self.home / "behavior").write_text(behavior)
        return subprocess.run([*self.args, *extra], capture_output=True, text=True, timeout=10)

    def state(self):
        return json.loads((self.directory / "state.json").read_text())

    def calls(self):
        return (self.home / "calls").read_text().splitlines()

    def test_healthy(self):
        result = self.run_watchdog("healthy")
        self.assertEqual(result.returncode, 0)
        self.assertIn("healthy", result.stdout)
        self.assertEqual(self.state()["failures"], 0)
        self.assertTrue((self.directory / "watchdog.log").exists())
        self.assertEqual(self.calls(), ["remote-control start --json"])

    def test_threshold_cooldown_and_recovery(self):
        for _ in range(4):
            self.assertEqual(self.run_watchdog("connecting").returncode, 1)
        self.assertEqual(self.calls().count("app-server daemon restart"), 1)
        self.assertGreater(self.state()["last_restart"], 0)
        self.assertEqual(self.run_watchdog("healthy").returncode, 0)
        self.assertEqual(self.state()["failures"], 0)
        self.assertEqual(self.run_watchdog("connecting").returncode, 1)
        self.assertEqual(self.calls().count("app-server daemon restart"), 1)

    def test_failed_restart_preserves_cooldown(self):
        for _ in range(2):
            result = self.run_watchdog("restart-fails", "--failures", "1")
            self.assertEqual(result.returncode, 1)
        self.assertEqual(self.calls().count("app-server daemon restart"), 1)
        self.assertGreater(self.state()["last_restart"], 0)

    def test_timeout_and_invalid_json(self):
        for behavior in ("hang", "invalid", "exit"):
            result = self.run_watchdog(behavior, "--failures", "9")
            self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.state()["failures"], 3)
        self.assertNotIn("app-server daemon restart", self.calls())

    def test_lock_skips_overlapping_check(self):
        self.directory.mkdir(parents=True)
        with (self.directory / "watchdog.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.run_watchdog("healthy")
        self.assertEqual(result.returncode, 0)
        self.assertIn("skipping", result.stdout)
        self.assertFalse((self.home / "calls").exists())

    def test_cron_line_has_no_side_effects(self):
        result = self.run_watchdog("healthy", "--cron-line")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith("* * * * * "))
        self.assertIn(str(self.home), result.stdout)
        self.assertFalse(self.directory.exists())
        self.assertFalse((self.home / "calls").exists())

    def test_profile_isolation(self):
        self.assertNotEqual(self.directory,
                            watchdog.profile_dir(self.state_root, self.root / "other"))

    def test_corrupt_state_fails_closed(self):
        self.directory.mkdir(parents=True)
        (self.directory / "state.json").write_text("garbage")
        self.assertEqual(self.run_watchdog("healthy").returncode, 2)
        self.assertFalse((self.home / "calls").exists())


if __name__ == "__main__":
    unittest.main()
