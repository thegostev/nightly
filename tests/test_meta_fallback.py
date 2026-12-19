"""Fake provider tests: no network or credentials."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import nightly

class MetaTests(unittest.TestCase):
    def setUp(self):
        self.engine = nightly.Engine({"meta_fallback": True, "meta_max_calls": 1})
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.engine.meta_launch = "/bin/sh"

    def test_quota_failover_same_guards(self):
        with patch.object(self.engine, "_run_provider", side_effect=[
            nightly.EngineResult("quota-out"), nightly.EngineResult("finished", "ok")]) as run:
            result = self.engine.run("task", self.root, "rules", "settings",
                                     read_only=True, mcp_config="tools", turn_cap=7)
        self.assertEqual(result.status, "finished")
        self.assertEqual(run.call_count, 2)
        fallback = run.call_args
        self.assertEqual(fallback.args[:4], ("task", self.root, "rules", "settings"))
        self.assertTrue(fallback.kwargs["meta"])
        self.assertEqual(fallback.kwargs["mcp_config"], "tools")
        self.assertTrue(fallback.kwargs["read_only"])
        self.assertFalse(self.engine.can_fallback())

    def test_non_provider_error_no_retry(self):
        with patch.object(self.engine, "_run_provider", return_value=nightly.EngineResult(
                "error", "Tests failed")) as run:
            self.assertEqual(self.engine.run("task", self.root).status, "error")
            self.assertEqual(run.call_count, 1)
        self.assertEqual(self.engine.meta_calls, 0)

    def test_hard_budget_stop(self):
        self.engine.night_budget = Mock(reason="Night budget exhausted")
        self.engine.night_budget.check.return_value = True
        with patch.object(self.engine, "_run_provider") as run:
            self.assertEqual(self.engine.run("task", self.root).status, "budget")
            run.assert_not_called()

    def test_session_exhausted_select_meta_and_persist_reservation(self):
        budget = Mock(path=self.root / "budget.json")
        budget.check.return_value = False
        budget.quota.session_exhausted.return_value = True
        self.engine.night_budget = budget
        with patch.object(self.engine, "_run_provider", return_value=nightly.EngineResult(
                "finished", "ok")) as run:
            self.assertEqual(self.engine.run("task", self.root).status, "finished")
            self.assertTrue(run.call_args.kwargs["meta"])
            self.assertEqual(run.call_count, 1)
        restarted = nightly.Engine({"meta_fallback": True, "meta_max_calls": 1})
        restarted.night_budget = budget
        restarted.meta_launch = "/bin/sh"
        self.assertFalse(restarted.can_fallback())

    def test_actual_argv_keeps_restrictions_and_caps(self):
        args = self.engine.build_argv("task", "rules", "settings", read_only=True,
                                      turn_cap=100, mcp_config="tools", meta=True)
        for flag in ("--settings", "--mcp-config", "--strict-mcp-config",
                     "--disallowedTools", "--no-session-persistence"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--max-turns") + 1], "20")
        self.assertEqual(args[-1], "task")

if __name__ == "__main__":
    unittest.main()
