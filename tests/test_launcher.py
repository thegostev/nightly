"""Launcher tests: host, lock, one Rex session, args passed through."""

import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
START = ROOT / "bin" / "start.sh"

REX = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_REX_LOG"], "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
sys.exit(0)
"""


def local_host():
    out = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True)
    return out.stdout.strip() or "localhost"


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nightly-launcher-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        rex = self.bin / "rex"
        rex.write_text(REX)
        rex.chmod(0o755)
        self.rex_log = self.tmp / "rex.log"
        self.env_file = self.tmp / "nightly.env"
        self.env_file.write_text(f"NIGHTLY_HOST={local_host()}\nLINEAR_API_KEY=test\n")
        self.lock = self.tmp / "lock"
        self.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{self.bin}:{self.old_path}"
        os.environ["FAKE_REX_LOG"] = str(self.rex_log)
        self.addCleanup(self.restore)

    def restore(self):
        os.environ["PATH"] = self.old_path
        os.environ.pop("FAKE_REX_LOG", None)

    def run_start(self, *args):
        env = dict(os.environ, NIGHTLY_ENV=str(self.env_file),
                   NIGHTLY_LOCK=str(self.lock), NIGHTLY_LOG_DIR=str(self.tmp / "logs"),
                   NIGHTLY_CONFIG=str(ROOT / "nightly.toml"))
        return subprocess.run([str(START), *args], capture_output=True, text=True,
                              env=env, timeout=30)

    def rex_calls(self):
        if not self.rex_log.exists():
            return []
        return [json.loads(line) for line in self.rex_log.read_text().splitlines() if line]

    def test_wrong_host_exits_2_and_does_nothing(self):
        self.env_file.write_text("NIGHTLY_HOST=Some-Other-Mac\n")
        result = self.run_start()
        self.assertEqual(result.returncode, 2)
        self.assertIn("Nothing done", result.stderr)
        self.assertEqual(self.rex_calls(), [])

    def test_second_night_exits_2_and_does_nothing(self):
        handle = open(self.lock, "a+")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            result = self.run_start()
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()
        self.assertEqual(result.returncode, 2)
        self.assertIn("another Night", result.stderr)
        self.assertEqual(self.rex_calls(), [])

    def test_opens_one_rex_session_that_stays_open(self):
        result = self.run_start()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.rex_calls()
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call[0], "new")
        self.assertRegex(call[1], r"^nightly-\d{4}$")
        self.assertIn("--keep-open", call)
        self.assertIn("--", call)
        command = call[call.index("--") + 1:]
        self.assertTrue(command[-1].endswith("nightly.py") or
                        any(part.endswith("nightly.py") for part in command))

    def test_extra_args_pass_through(self):
        result = self.run_start("--dry-run", "--issue", "LAG-1")
        self.assertEqual(result.returncode, 0, result.stderr)
        call = self.rex_calls()[0]
        self.assertEqual(call[-3:], ["--dry-run", "--issue", "LAG-1"])

    def test_finds_rex_in_app_bundle_when_not_on_path(self):
        bundle = (self.tmp / "Library" / "Application Support"
                  / "com.superlogical.rex" / "RexServer" / "Versions" / "Current"
                  / "Rex Server.app" / "Contents" / "MacOS")
        bundle.mkdir(parents=True)
        rex = bundle / "rex"
        rex.write_text(REX)
        rex.chmod(0o755)
        env = dict(os.environ, HOME=str(self.tmp),
                   PATH="/usr/bin:/bin:/usr/sbin:/sbin",
                   FAKE_REX_LOG=str(self.rex_log),
                   NIGHTLY_ENV=str(self.env_file),
                   NIGHTLY_LOCK=str(self.lock),
                   NIGHTLY_LOG_DIR=str(self.tmp / "logs"),
                   NIGHTLY_CONFIG=str(ROOT / "nightly.toml"))
        env.pop("REX", None)
        result = subprocess.run([str(START)], capture_output=True, text=True,
                                env=env, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.rex_calls()[0][0], "new")


if __name__ == "__main__":
    unittest.main()
