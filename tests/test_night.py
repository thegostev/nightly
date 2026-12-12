"""Night tests: a whole Night in-process, with fakes at the edges only.

Fake Linear, a fake engine command, a bare git origin, a fake gh, an injected
clock. Tests assert outcomes only: what reached the origin, which PRs opened,
what the Night log says.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import nightly  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   text=True, env={**os.environ, **GIT_ENV})


def ticket(ident, title="Do the thing", priority=2, labels=("ready-for-agent",),
           state="backlog", children=(), blocked_by=(), delegate=None,
           slug="abc123", created="2026-12-01T00:00:00Z"):
    return {
        "id": ident, "identifier": ident, "title": title,
        "description": "Make it so.", "url": "", "priority": priority,
        "createdAt": created, "state": {"type": state, "name": state},
        "labels": {"nodes": [{"name": name} for name in labels]},
        "project": {"slugId": slug},
        "delegate": delegate,
        "children": {"nodes": [{"identifier": c, "state": {"type": "backlog"}}
                               for c in children]},
        "inverseRelations": {"nodes": [{"type": "blocks",
                                        "issue": {"identifier": b,
                                                  "state": {"type": "backlog"}}}
                                       for b in blocked_by]},
    }


class FakeLinear:
    def __init__(self, tickets):
        self.tickets = tickets
        self.calls = 0

    def issues(self, team):
        self.calls += 1
        return [json.loads(json.dumps(t)) for t in self.tickets]


class AdvancingClock:
    def __init__(self, start, step=timedelta(minutes=10)):
        self.current = start
        self.step = step

    def __call__(self):
        value = self.current
        self.current += self.step
        return value


class FixedClock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


ENGINE = """#!/usr/bin/env python3
import os, re, subprocess, sys
prompt = sys.argv[-1]
match = re.search(r"LAG-\\d+", prompt)
ident = match.group(0) if match else "LAG-0"
cwd = os.getcwd()
with open(os.environ["FAKE_ENGINE_LOG"], "a") as fh:
    fh.write("start %s %s\\n" % (ident, cwd))
if os.environ.get("FAKE_ENGINE_MODE") == "fail":
    print("the model crashed")
    sys.exit(1)
if os.environ.get("FAKE_ENGINE_MODE") == "dirty":
    with open("app.py", "a") as fh:
        fh.write("# left uncommitted\\n")
    sys.exit(0)
with open("impl.txt", "a") as fh:
    fh.write(ident + "\\n")
env = dict(os.environ)
env.update({"GIT_AUTHOR_NAME": "nightly", "GIT_AUTHOR_EMAIL": "nightly@test",
            "GIT_COMMITTER_NAME": "nightly", "GIT_COMMITTER_EMAIL": "nightly@test"})
subprocess.run(["git", "add", "-A"], check=True, env=env)
subprocess.run(["git", "commit", "-m", "feat: " + ident], check=True, env=env)
with open(os.environ["FAKE_ENGINE_LOG"], "a") as fh:
    fh.write("end %s %s\\n" % (ident, cwd))
"""

GH = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
log = os.environ["FAKE_GH_LOG"]
lines = open(log).read().splitlines() if os.path.exists(log) else []
with open(log, "a") as fh:
    fh.write(json.dumps(args) + "\\n")
if args[:2] == ["pr", "create"]:
    number = sum(1 for line in lines if '"pr", "create"' in line) + 1
    print("https://github.com/x/demo/pull/%d" % number)
    sys.exit(0)
if args[:2] == ["pr", "checks"]:
    sys.exit(1 if os.environ.get("FAKE_GH_CHECKS") == "fail" else 0)
sys.exit(0)
"""


class NightCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nightly-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.engine_log = self.tmp / "engine.log"
        self.gh_log = self.tmp / "gh.log"
        self.origin = self.tmp / "origin.git"
        self.src = self.tmp / "demo"
        self.make_repo()
        self.registry_path = self.tmp / "repos.toml"
        self.registry_path.write_text(
            f"""[repos.demo]
path = {json.dumps(str(self.src))}
github = "x/demo"
linear_projects = ["abc123"]
checks = {{ tests = "true" }}
max_changed_lines = 300
require_ci = true
""")
        self.engine_script = self.write_script("fake_engine", ENGINE)
        self.gh_script = self.write_script("gh", GH)
        self.config_path = self.tmp / "nightly.toml"
        self.work_root = self.tmp / "work"
        self.config_path.write_text(
            f"""registry = {json.dumps(str(self.registry_path))}

[night]
start = "00:01"
end = "06:00"
min_start_minutes = 45

[linear]
team = "LAG"
ready_label = "ready-for-agent"
human_label = "ready-for-human"

[engine]
model = "test-model"
launch = {json.dumps(f"{shlex.quote(sys.executable)} {shlex.quote(str(self.engine_script))}")}
time_cap_minutes = 5

[gates]
fix_rounds = 2
max_changed_lines = 300

[github]
ci_timeout_minutes = 5
ci_fix_rounds = 0

[paths]
work_root = {json.dumps(str(self.work_root))}
log_dir = {json.dumps(str(self.tmp / "logs"))}
lock = {json.dumps(str(self.tmp / "lock"))}
""")
        self.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{self.bin}:{self.old_path}"
        os.environ["FAKE_ENGINE_LOG"] = str(self.engine_log)
        os.environ["FAKE_GH_LOG"] = str(self.gh_log)
        os.environ.pop("FAKE_ENGINE_MODE", None)
        os.environ.pop("FAKE_GH_CHECKS", None)
        self.addCleanup(self.restore_env)
        self.logs = []

    def restore_env(self):
        os.environ["PATH"] = self.old_path
        for key in ("FAKE_ENGINE_LOG", "FAKE_GH_LOG", "FAKE_ENGINE_MODE", "FAKE_GH_CHECKS"):
            os.environ.pop(key, None)

    def write_script(self, name, body):
        path = self.bin / name
        path.write_text(body)
        path.chmod(0o755)
        return path

    def make_repo(self):
        git(self.tmp, "init", "--bare", "-b", "main", str(self.origin))
        git(self.tmp, "clone", str(self.origin), str(self.src))
        git(self.src, "checkout", "-b", "main")
        (self.src / "app.py").write_text("print('hi')\n")
        (self.src / "AGENTS.md").write_text("Use pytest.\n")
        (self.src / ".github").mkdir()
        (self.src / ".github" / "ci.yml").write_text("on: push\n")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-m", "init")
        git(self.src, "push", "-u", "origin", "main")
        git(self.src, "remote", "set-head", "origin", "main")

    def make_night(self, tickets, clock, dry_run=False, issue=None):
        self.linear = FakeLinear(tickets)
        config = nightly.load_config(str(self.config_path))
        registry = nightly.Registry(str(self.registry_path))
        queue = nightly.Queue(self.linear, registry, config.get("linear"))
        night = nightly.Night(
            config, queue, nightly.Engine(config.get("engine")),
            nightly.Gates(config.get("gates")), nightly.GitHub(config.get("github")),
            config["paths"]["work_root"], clock=clock, dry_run=dry_run, issue=issue,
            log_fn=self.logs.append)
        return night

    def gh_calls(self):
        if not self.gh_log.exists():
            return []
        return [json.loads(line) for line in self.gh_log.read_text().splitlines() if line]

    def origin_branches(self):
        out = subprocess.run(["git", "--git-dir", str(self.origin), "branch", "--list"],
                             check=True, capture_output=True, text=True).stdout
        return [line.strip().lstrip("* ").strip() for line in out.splitlines() if line.strip()]


class TwoTicketsTest(NightCase):
    def test_two_tickets_become_two_green_prs_one_after_the_other(self):
        tickets = [ticket("LAG-1", "First", priority=2),
                   ticket("LAG-2", "Second", priority=1)]
        night = self.make_night(tickets, AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        creates = [call for call in self.gh_calls() if call[:2] == ["pr", "create"]]
        self.assertEqual(len(creates), 2)
        heads = [call[call.index("--head") + 1] for call in creates]
        self.assertTrue(all(branch.startswith("nightly/lag-") for branch in heads))
        branches = self.origin_branches()
        self.assertEqual(len([b for b in branches if b.startswith("nightly/lag-1-")]), 1)
        self.assertEqual(len([b for b in branches if b.startswith("nightly/lag-2-")]), 1)

        engine_lines = self.engine_log.read_text().splitlines()
        self.assertEqual([line.split()[0] for line in engine_lines],
                         ["start", "end", "start", "end"])
        # Two different Work copies: never the same folder, never in parallel.
        copies = [line.split()[2] for line in engine_lines if line.startswith("start")]
        self.assertEqual(len(set(copies)), 2)
        # Linear is asked again before every Attempt, and once more when dry.
        self.assertEqual(self.linear.calls, 3)

    def test_uncommitted_work_stops_the_attempt(self):
        os.environ["FAKE_ENGINE_MODE"] = "dirty"
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.gh_calls(), [])
        self.assertTrue(any("uncommitted changes" in line for line in self.logs))


class WindowTest(NightCase):
    def test_no_attempt_with_40_minutes_left(self):
        night = self.make_night([ticket("LAG-1")],
                                FixedClock(datetime(2026, 12, 13, 5, 20)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.linear.calls, 0)
        self.assertFalse(self.engine_log.exists())
        self.assertFalse(self.gh_log.exists())
        self.assertTrue(any("only 40 minutes left" in line for line in self.logs))

    def test_the_loop_stops_at_the_end_time(self):
        night = self.make_night([ticket("LAG-1")],
                                FixedClock(datetime(2026, 12, 13, 6, 0)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.linear.calls, 0)
        self.assertFalse(self.engine_log.exists())


class DryRunTest(NightCase):
    def test_dry_run_writes_nothing_to_github(self):
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                dry_run=True)
        self.assertEqual(night.run(), 0)
        self.assertTrue(self.engine_log.exists())
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.origin_branches(), ["main"])


class PickOnlyTest(NightCase):
    def test_pick_only_prints_the_queue_and_every_skip_reason(self):
        tickets = [
            ticket("LAG-1", priority=2),
            ticket("LAG-2", labels=("ready-for-agent", "ready-for-human")),
            ticket("LAG-3", blocked_by=("LAG-9",)),
            ticket("LAG-4", slug="not-registered"),
            ticket("LAG-5", labels=("Bug",)),
        ]
        config = nightly.load_config(str(self.config_path))
        queue = nightly.Queue(FakeLinear(tickets), nightly.Registry(str(self.registry_path)),
                              config.get("linear"))
        lines = []
        self.assertEqual(nightly.pick_only(queue, None, out=lines.append), 0)
        text = "\n".join(lines)
        self.assertIn("Queue (1):", text)
        self.assertIn("LAG-1", text)
        self.assertIn("has ready-for-human", text)
        self.assertIn("blocked by LAG-9", text)
        self.assertIn("not in the Registry", text)
        self.assertIn("no ready-for-agent label", text)
        self.assertFalse(self.engine_log.exists())


class EngineCommandTest(unittest.TestCase):
    def test_the_engine_call_is_claude_code_via_ollama(self):
        engine = nightly.Engine({
            "model": "deepseek-v4.1-flash:cloud",
            "launch": "ollama launch claude --model {model} --yes -- "
                      "--permission-mode bypassPermissions -p",
        })
        argv = engine.build_argv("PROMPT")
        self.assertEqual(argv[:7], ["ollama", "launch", "claude", "--model",
                                    "deepseek-v4.1-flash:cloud", "--yes", "--"])
        self.assertIn("--permission-mode", argv)
        self.assertEqual(argv[argv.index("-p") + 1], "PROMPT")
        self.assertEqual(argv[-1], "PROMPT")


class GatesTest(NightCase):
    def gate(self, entry=None, branch=None):
        wc = nightly.WorkCopy(src=self.src, path=self.src,
                              branch=branch or "nightly/test")
        gates = nightly.Gates({"fix_rounds": 2, "max_changed_lines": 300})
        return gates.check(wc, entry or {"protected": nightly.DEFAULT_PROTECTED,
                                         "checks": {"tests": "true"},
                                         "max_changed_lines": 300})

    def commit(self, content, files=("app.py",)):
        git(self.src, "checkout", "-B", "nightly/test", "origin/main")
        for name in files:
            target = self.src / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        git(self.src, "add", "-A")
        git(self.src, "commit", "-m", "change")

    def test_no_commits_is_refused(self):
        self.assertFalse(self.gate().ok)
        self.assertIn("no commits", self.gate().reason)

    def test_protected_path_is_refused(self):
        self.commit("name: ci\non: push\n", files=(".github/ci.yml",))
        result = self.gate()
        self.assertFalse(result.ok)
        self.assertIn("protected paths", result.reason)

    def test_pr_size_is_refused(self):
        self.commit("\n".join(["line"] * 50) + "\n")
        result = self.gate({"protected": nightly.DEFAULT_PROTECTED,
                            "checks": {"tests": "true"}, "max_changed_lines": 10})
        self.assertFalse(result.ok)
        self.assertIn("changed lines", result.reason)

    def test_failing_checks_are_refused(self):
        self.commit("print('changed')\n")
        result = self.gate({"protected": nightly.DEFAULT_PROTECTED,
                            "checks": {"tests": "false"}, "max_changed_lines": 300})
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "checks failed")
        self.assertIn("[FAIL] tests", result.output)

    def test_a_small_checked_change_passes(self):
        self.commit("print('bye')\n")
        result = self.gate()
        self.assertTrue(result.ok, result.reason)


if __name__ == "__main__":
    unittest.main()
