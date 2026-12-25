import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import nightly


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.engine = nightly.Engine(nightly.load_config(nightly.DEFAULT_CONFIG)["engine"])

    def test_scheduled_launcher_and_profiles(self):
        for mode in ({}, {"plan": True}, {"read_only": True}):
            for meta in (False, True):
                argv = self.engine.build_argv("task", meta=meta, **mode)
                if meta:
                    self.assertTrue(argv[0].endswith("/claude-meta"))
                else:
                    self.assertEqual(argv[:5], ["ollama", "launch", "claude", "--model",
                                                "deepseek-v4.1-flash:1214-cloud"])
                for flag in ("--strict-mcp-config", "--disable-slash-commands",
                             "--no-session-persistence", "--setting-sources"):
                    self.assertIn(flag, argv)
                self.assertEqual(argv[argv.index("--setting-sources")+1], "")

    def test_stale_launcher_rejected(self):
        with self.assertRaises(ValueError):
            nightly.Engine({"launch": "codex"})

    def test_temporary_profile_and_clean_json(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {
                "ANTHROPIC_API_KEY": "test", "CLAUDE_CONFIG_DIR": "/old",
                "OPENAI_API_KEY": "test"}), patch("subprocess.Popen") as popen:
            popen.return_value.communicate.return_value = (
                '{"ok":true}', '[claude-code:unrecognized_model] {"model":"test"}')
            popen.return_value.returncode = 0
            result = self.engine.run("task", root)
            self.assertEqual(result.output, '{"ok":true}')
            env = popen.call_args.kwargs["env"]
            self.assertNotIn("ANTHROPIC_API_KEY", env)
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotEqual(env["CLAUDE_CONFIG_DIR"], "/old")
            self.assertFalse(Path(env["CLAUDE_CONFIG_DIR"]).exists())
