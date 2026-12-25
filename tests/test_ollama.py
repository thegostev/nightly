from contextlib import chdir
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import nightly
import ollama_worker as worker


class OllamaTest(unittest.TestCase):
    def test_only_local_chat_even_with_proxy_and_redirect(self):
        with patch("http.client.HTTPConnection") as connect:
            conn = connect.return_value
            conn.getresponse.return_value.status = 307
            with self.assertRaises(RuntimeError):
                worker.chat("test", [], [])
            connect.assert_called_once_with("127.0.0.1", 11434, timeout=600)
            self.assertEqual(conn.request.call_args.args[:2], ("POST", "/api/chat"))
            self.assertEqual(conn.request.call_count, 1)

    def test_no_legacy_launch_or_fallback(self):
        for config in [{"launch": "codex"}, {"meta_fallback": True}]:
            with self.assertRaises(ValueError):
                nightly.Engine(config)

    def test_error_and_quota_never_spawn_another_provider(self):
        for output, status in [("HTTP 503", "error"), ("HTTP 429 quota exceeded", "quota-out")]:
            with patch("subprocess.Popen") as popen:
                popen.return_value.communicate.return_value = (output, None)
                popen.return_value.returncode = 1
                self.assertEqual(nightly.Engine().run("task", ".").status, status)
                self.assertEqual(popen.call_count, 1)
                self.assertEqual(popen.call_args.args[0][1], "-I")
                self.assertTrue(popen.call_args.args[0][2].endswith("/ollama_worker.py"))

    def test_tools_are_scoped(self):
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            Path("link").symlink_to("/tmp")
            tools = worker.repo_tools([".env", ".git/"], False)
            for path in ["../escape", "/tmp/file", "link/file", ".git/config", ".GIT/config", ".env"]:
                with self.assertRaises(ValueError):
                    tools["write_file"][1](path=path, text="x")
            self.assertEqual(set(worker.repo_tools([], True)), {"read_file", "list_files"})
            self.assertNotIn("shell", tools)

    def test_tool_loop_commits_only_in_scratch(self):
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            subprocess.run(["git", "init", "-q"], check=True)
            for k, v in [("user.name", "Test"), ("user.email", "test@example.org")]:
                subprocess.run(["git", "config", k, v], check=True)
            calls = [{"function": {"name": name, "arguments": args}} for name, args in [
                ("write_file", {"path": "a", "text": "OK"}),
                ("commit", {"message": "test"})]]
            with patch.object(worker, "chat", side_effect=[
                    {"role": "assistant", "tool_calls": calls}, {"content": "done"}]):
                self.assertEqual(worker.solve(dict(model="test", system="", prompt="test",
                    turns=2), worker.repo_tools([], False)), "done")
            self.assertEqual(subprocess.check_output(["git", "show", "HEAD:a"]), b"OK")

    def test_errand_dispatch_only_allows_web_tools(self):
        from unittest.mock import Mock
        client = Mock()
        client.list_tools.return_value = [dict(name=name, description="", inputSchema={})
            for name in ("web_search", "web_fetch", "linear_comment")]
        tools = worker.web_tools(client)
        self.assertEqual(set(tools), {"web_search", "web_fetch"})
        tools["web_search"][1](query="example")
        client.call_tool.assert_called_once_with("web_search", {"query": "example"})

    def test_credentials_and_routing_overrides_are_not_inherited(self):
        keys = ["OPENAI_API_KEY", "ANTHROPIC_API_KEY", "META_API_KEY", "OLLAMA_HOST",
                "HTTPS_PROXY", "LINEAR_API_KEY", "PYTHONPATH", "OLLAMA_API_KEY"]
        with patch.dict("os.environ", dict.fromkeys(keys, "test")):
            engine = nightly.Engine()
            self.assertFalse(set(keys).intersection(engine.worker_env(False)))
            self.assertEqual(set(keys).intersection(engine.worker_env(True)), {"OLLAMA_API_KEY"})

    def test_exhausted_session_does_not_start_worker(self):
        from unittest.mock import Mock
        engine = nightly.Engine()
        engine.night_budget = Mock()
        engine.night_budget.check.return_value = False
        engine.night_budget.quota.session_exhausted.return_value = True
        with patch("subprocess.Popen") as popen:
            self.assertEqual(engine.run("task", ".").status, "quota-out")
            popen.assert_not_called()
