"""Night tests: a whole Night in-process, with fakes at the edges only.

Fake Linear (including writes), a fake engine command, a bare git origin, a fake
gh, an injected clock. Tests assert outcomes only: what reached the origin, which
PRs opened, what Linear holds, what the Night log says.
"""

import copy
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
LABEL_IDS = {"ready-for-agent": "lbl-ready", "ready-for-human": "lbl-human",
             "repo:demo": "lbl-repo"}


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   text=True, env={**os.environ, **GIT_ENV})


def ticket(ident, title="Do the thing", priority=2, labels=("ready-for-agent",),
           state="backlog", children=(), children_done=(), blocked_by=(), delegate=None,
           slug="abc123", created="2026-12-01T00:00:00Z",
           project_name="Other", project_status="started", initiatives=()):
    return {
        "id": ident, "identifier": ident, "title": title,
        "description": "Make it so.", "url": "", "priority": priority,
        "createdAt": created, "state": {"type": state, "name": state},
        "labels": {"nodes": [{"id": LABEL_IDS.get(name, name), "name": name}
                             for name in labels]},
        "project": {
            "slugId": slug, "name": project_name,
            "status": {"type": project_status},
            "initiatives": {"nodes": [{"name": name} for name in initiatives]},
        },
        "delegate": delegate,
        "children": {"nodes": [
            *({"identifier": c, "state": {"type": "backlog"}} for c in children),
            *({"identifier": c, "state": {"type": "completed"}} for c in children_done),
        ]},
        "inverseRelations": {"nodes": [{"type": "blocks",
                                        "issue": {"identifier": b,
                                                  "state": {"type": "backlog"}}}
                                       for b in blocked_by]},
    }


class FakeLinear:
    """In-memory Linear: reads, plus the writes Tracker makes."""

    def __init__(self, tickets):
        self.tickets = tickets
        self.calls = 0
        self.comment_bodies = {}
        self.writes = []
        self._labels = {"ready-for-agent": "lbl-ready", "ready-for-human": "lbl-human"}
        self._states = {"Backlog": "st-backlog", "Todo": "st-todo",
                        "In Progress": "st-progress", "Done": "st-done"}

    def issues(self, team):
        self.calls += 1
        return copy.deepcopy(self.tickets)

    def comments(self, issue_id):
        return list(self.comment_bodies.get(issue_id, []))

    def create_comment(self, issue_id, body):
        self.comment_bodies.setdefault(issue_id, []).append(body)
        self.writes.append(("comment", issue_id, body))

    def team_meta(self, team):
        return {"labels": dict(self._labels), "states": dict(self._states)}

    def update_issue(self, issue_id, state_id=None, label_ids=None):
        self.writes.append(("update", issue_id, state_id, label_ids))
        state_name = next((name for name, value in self._states.items()
                           if value == state_id), None)
        for issue in self.tickets:
            if issue_id not in (issue["id"], issue["identifier"]):
                continue
            if state_name:
                kind = {"Todo": "unstarted", "Done": "completed"}.get(
                    state_name, "started")
                issue["state"] = {"type": kind, "name": state_name}
            if label_ids is not None:
                issue["labels"] = {"nodes": [
                    {"id": value, "name": name}
                    for name, value in self._labels.items() if value in label_ids]}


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
import os, re, subprocess, sys, time
argv = sys.argv[1:]
prompt = argv[-1]
match = re.search(r"LAG-\\d+", prompt)
ident = match.group(0) if match else "LAG-0"
log = os.environ["FAKE_ENGINE_LOG"]
def note(text):
    with open(log, "a") as fh:
        fh.write(text + "\\n")
def write(path, text):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)
note("start %s %s" % (ident, os.getcwd()))
if "--settings" in argv:
    settings = open(argv[argv.index("--settings") + 1]).read()
    with open(os.environ["FAKE_ENGINE_SETTINGS_LOG"], "w") as fh:
        fh.write(settings)
    note("settings " + ("deny" if '"deny"' in settings else "open"))
if "--append-system-prompt" in argv:
    extra = argv[argv.index("--append-system-prompt") + 1]
    note("system " + ("rules" if "keep changes small" in extra else "no-rules") +
         " " + ("python" if "Use pytest" in extra else "no-stack"))
if "--max-turns" in argv:
    note("turns " + argv[argv.index("--max-turns") + 1])
modes = dict(part.split(":", 1) for part in
             os.environ.get("FAKE_ENGINE_MODES", "").split(",") if part)
mode = modes.get(ident, os.environ.get("FAKE_ENGINE_MODE", ""))
if mode == "fail":
    print("the model crashed")
    sys.exit(1)
if mode == "empty":
    sys.exit(0)
if mode == "dirty":
    with open("app.py", "a") as fh:
        fh.write("# left uncommitted\\n")
    sys.exit(0)
if mode == "docs":
    write("docs/note.md", "# Note\\n")
elif mode == "protected":
    write(".github/ci.yml", "name: ci\\non: push\\n")
    write("tests/test_impl.py", "def test_ok(): pass\\n")
elif mode == "notest":
    write("app.py", "print('changed')\\n")
elif mode == "bigcommit":
    write("app.py", "".join("line_%d = %d\\n" % (n, n) for n in range(210)))
    write("tests/test_impl.py", "def test_ok(): pass\\n")
elif mode == "bigsoft":
    write("app.py", "".join("line_%d = %d\\n" % (n, n) for n in range(120)))
    write("tests/test_impl.py", "def test_ok(): pass\\n")
elif mode == "bigpr":
    write("app.py", "".join("line_%d = %d\\n" % (n, n) for n in range(40)))
    write("tests/test_impl.py", "def test_ok(): pass\\n")
else:
    write("app.py", "print('changed')\\n")
    write("tests/test_impl.py", "def test_ok(): pass\\n")
env = dict(os.environ)
env.update({"GIT_AUTHOR_NAME": "nightly", "GIT_AUTHOR_EMAIL": "nightly@test",
            "GIT_COMMITTER_NAME": "nightly", "GIT_COMMITTER_EMAIL": "nightly@test"})
subprocess.run(["git", "add", "-A"], check=True, env=env)
subprocess.run(["git", "commit", "-m", "feat: " + ident], check=True, env=env)
if mode == "turncap":
    print("Error: Reached max turns (150)")
    sys.exit(1)
if mode == "timeout":
    time.sleep(10)
note("end %s %s" % (ident, os.getcwd()))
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
        self.settings_log = self.tmp / "engine-settings.json"
        self.gh_log = self.tmp / "gh.log"
        self.origin = self.tmp / "origin.git"
        self.src = self.tmp / "demo"
        self.guides = self.tmp / "guides"
        self.guides.mkdir()
        (self.guides / "rules.md").write_text("- keep changes small\n")
        (self.guides / "python.md").write_text("# Python\nUse pytest.\n")
        (self.guides / "go.md").write_text("# Go\nUse %w.\n")
        self.make_repo()
        self.registry_path = self.tmp / "repos.toml"
        self.write_registry()
        self.engine_script = self.write_script("fake_engine", ENGINE)
        self.gh_script = self.write_script("gh", GH)
        self.config_path = self.tmp / "nightly.toml"
        self.work_root = self.tmp / "work"
        self.write_config()
        self.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{self.bin}:{self.old_path}"
        os.environ["FAKE_ENGINE_LOG"] = str(self.engine_log)
        os.environ["FAKE_ENGINE_SETTINGS_LOG"] = str(self.settings_log)
        os.environ["FAKE_GH_LOG"] = str(self.gh_log)
        for key in ("FAKE_ENGINE_MODE", "FAKE_ENGINE_MODES", "FAKE_GH_CHECKS"):
            os.environ.pop(key, None)
        self.addCleanup(self.restore_env)
        self.logs = []

    def restore_env(self):
        os.environ["PATH"] = self.old_path
        for key in ("FAKE_ENGINE_LOG", "FAKE_ENGINE_SETTINGS_LOG", "FAKE_GH_LOG",
                    "FAKE_ENGINE_MODE", "FAKE_ENGINE_MODES", "FAKE_GH_CHECKS"):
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
        (self.src / "pyproject.toml").write_text("[project]\nname='demo'\n")
        (self.src / ".github").mkdir()
        (self.src / ".github" / "ci.yml").write_text("on: push\n")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-m", "init")
        git(self.src, "push", "-u", "origin", "main")
        git(self.src, "remote", "set-head", "origin", "main")

    def write_registry(self, limit=300):
        self.registry_path.write_text(
            f"""[repos.demo]
path = {json.dumps(str(self.src))}
github = "x/demo"
linear_projects = ["abc123"]
checks = {{ tests = "true" }}
max_changed_lines = {limit}
require_ci = true
""")

    def write_config(self, brake=3, time_cap=0.05):
        self.config_path.write_text(
            f"""registry = {json.dumps(str(self.registry_path))}

[night]
start = "00:01"
end = "06:00"
min_start_minutes = 45
brake_count = {brake}

[linear]
team = "LAG"
ready_label = "ready-for-agent"
human_label = "ready-for-human"
todo_state = "Todo"
maintenance_project = "Maintenance & Enablement"
initiative = "Making"

[engine]
model = "test-model"
launch = {json.dumps(f"{shlex.quote(sys.executable)} {shlex.quote(str(self.engine_script))}")}
time_cap_minutes = {time_cap}
turn_cap = 150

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
guides = {json.dumps(str(self.guides))}
claude_settings = {json.dumps(str(self.tmp / "claude-settings.json"))}
""")

    def make_night(self, tickets, clock, dry_run=False, issue=None):
        self.linear = FakeLinear(tickets)
        config = nightly.load_config(str(self.config_path))
        registry = nightly.Registry(str(self.registry_path))
        queue = nightly.Queue(self.linear, registry, config.get("linear"))
        tracker = nightly.Tracker(self.linear, config.get("linear"), dry_run=dry_run)
        night = nightly.Night(
            config, queue, nightly.Engine(config.get("engine")),
            nightly.Gates(config.get("gates")), nightly.GitHub(config.get("github")),
            config["paths"]["work_root"], tracker=tracker, clock=clock,
            dry_run=dry_run, issue=issue, log_fn=self.logs.append)
        return night

    def gh_calls(self):
        if not self.gh_log.exists():
            return []
        return [json.loads(line) for line in self.gh_log.read_text().splitlines() if line]

    def pr_creates(self):
        return [call for call in self.gh_calls() if call[:2] == ["pr", "create"]]

    def origin_branches(self):
        out = subprocess.run(["git", "--git-dir", str(self.origin), "branch", "--list"],
                             check=True, capture_output=True, text=True).stdout
        return [line.strip().lstrip("* ").strip() for line in out.splitlines() if line.strip()]

    def engine_lines(self):
        if not self.engine_log.exists():
            return []
        return self.engine_log.read_text().splitlines()

    def comments_on(self, ident):
        return self.linear.comment_bodies.get(ident, [])


class TwoTicketsTest(NightCase):
    def test_two_tickets_become_two_green_prs_one_after_the_other(self):
        tickets = [ticket("LAG-1", "First", priority=2),
                   ticket("LAG-2", "Second", priority=1)]
        night = self.make_night(tickets, AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        creates = self.pr_creates()
        self.assertEqual(len(creates), 2)
        heads = [call[call.index("--head") + 1] for call in creates]
        self.assertTrue(all(branch.startswith("nightly/lag-") for branch in heads))
        branches = self.origin_branches()
        self.assertEqual(len([b for b in branches if b.startswith("nightly/lag-1-")]), 1)
        self.assertEqual(len([b for b in branches if b.startswith("nightly/lag-2-")]), 1)

        starts = [line for line in self.engine_lines() if line.startswith("start ")]
        self.assertEqual([line.split()[1] for line in starts], ["LAG-2", "LAG-1"])
        copies = [line.split()[2] for line in starts]
        self.assertEqual(len(set(copies)), 2)
        self.assertEqual(self.linear.calls, 3)

    def test_no_commit_stops_the_attempt_without_a_push(self):
        os.environ["FAKE_ENGINE_MODE"] = "empty"
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.pr_creates(), [])
        self.assertEqual(self.origin_branches(), ["main"])
        self.assertTrue(any("no commits" in line for line in self.logs))
        self.assertTrue(any("No change was pushed" in body
                            for body in self.comments_on("LAG-1")))

    def test_uncommitted_work_stops_the_attempt(self):
        os.environ["FAKE_ENGINE_MODE"] = "dirty"
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.pr_creates(), [])
        self.assertTrue(any("uncommitted changes" in line for line in self.logs))


class QueueOrderTest(NightCase):
    def green_night(self, tickets):
        night = self.make_night(tickets, AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        return [line.split()[1] for line in self.engine_lines() if line.startswith("start ")]

    def test_tickets_are_worked_in_tier_order(self):
        tickets = [
            ticket("LAG-4", project_name="Elsewhere"),
            ticket("LAG-3", project_name="Old Making", project_status="completed",
                   initiatives=("Making",)),
            ticket("LAG-2", project_name="Live Making", project_status="started",
                   initiatives=("Making",)),
            ticket("LAG-1", project_name="Maintenance & Enablement"),
        ]
        self.assertEqual(self.green_night(tickets), ["LAG-1", "LAG-2", "LAG-3", "LAG-4"])

    def test_priority_then_oldest_inside_a_tier(self):
        tickets = [
            ticket("LAG-3", priority=0, created="2026-11-01T00:00:00Z"),
            ticket("LAG-2", priority=1, created="2026-12-01T00:00:00Z"),
            ticket("LAG-1", priority=1, created="2026-11-01T00:00:00Z"),
            ticket("LAG-4", priority=4, created="2026-10-01T00:00:00Z"),
        ]
        self.assertEqual(self.green_night(tickets), ["LAG-1", "LAG-2", "LAG-4", "LAG-3"])

    def test_parent_waits_for_its_children(self):
        parent = ticket("LAG-1", children=("LAG-2",))
        night = self.make_night([parent], FixedClock(datetime(2026, 12, 13, 0, 1)))
        ranked, skipped = night.queue.collect()
        self.assertEqual(ranked, [])
        self.assertIn("open children LAG-2", skipped[0][1])

    def test_parent_qualifies_once_all_children_are_closed(self):
        parent = ticket("LAG-1", children_done=("LAG-2", "LAG-3"))
        night = self.make_night([parent], FixedClock(datetime(2026, 12, 13, 0, 1)))
        ranked, skipped = night.queue.collect()
        self.assertEqual([t.identifier for t in ranked], ["LAG-1"])
        self.assertEqual(skipped, [])

    def test_pick_only_shows_the_tier(self):
        config = nightly.load_config(str(self.config_path))
        queue = nightly.Queue(FakeLinear([ticket("LAG-1", project_name="Maintenance & Enablement")]),
                              nightly.Registry(str(self.registry_path)), config.get("linear"))
        lines = []
        self.assertEqual(nightly.pick_only(queue, None, out=lines.append), 0)
        self.assertIn("Tier 1", "\n".join(lines))


class UnroutableTest(NightCase):
    def test_one_comment_across_two_nights(self):
        tickets = [ticket("LAG-1", slug="not-registered")]
        first = self.make_night(tickets, AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(first.run(), 0)
        self.assertEqual(len(self.comments_on("LAG-1")), 1)
        self.assertIn("repo:", self.comments_on("LAG-1")[0])
        second = self.make_night(tickets, AdvancingClock(datetime(2026, 12, 14, 0, 1)))
        self.assertEqual(second.run(), 0)
        self.assertEqual(len(self.comments_on("LAG-1")), 1)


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
    def test_dry_run_writes_nothing_to_github_or_linear(self):
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                dry_run=True)
        self.assertEqual(night.run(), 0)
        self.assertTrue(self.engine_log.exists())
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.origin_branches(), ["main"])
        self.assertEqual(self.linear.writes, [])


class PickOnlyTest(NightCase):
    def test_pick_only_prints_the_queue_and_every_skip_reason(self):
        tickets = [
            ticket("LAG-1", priority=2),
            ticket("LAG-2", labels=("ready-for-agent", "ready-for-human")),
            ticket("LAG-3", blocked_by=("LAG-9",)),
            ticket("LAG-4", slug="not-registered"),
            ticket("LAG-5", labels=("Bug",)),
            ticket("LAG-6", state="started"),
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
        self.assertIn("state started is not Backlog or Todo", text)
        self.assertFalse(self.engine_log.exists())


class EngineCommandTest(unittest.TestCase):
    def test_the_engine_call_is_claude_code_via_ollama(self):
        engine = nightly.Engine({
            "model": "deepseek-v4.1-flash:cloud",
            "launch": "ollama launch claude --model {model} --yes -- "
                      "--permission-mode bypassPermissions -p",
        })
        argv = engine.build_argv("PROMPT", "RULES", "/tmp/settings.json")
        self.assertEqual(argv[:7], ["ollama", "launch", "claude", "--model",
                                    "deepseek-v4.1-flash:cloud", "--yes", "--"])
        self.assertIn("--permission-mode", argv)
        self.assertEqual(argv[argv.index("--settings") + 1], "/tmp/settings.json")
        self.assertEqual(argv[argv.index("--append-system-prompt") + 1], "RULES")
        self.assertEqual(argv[argv.index("--max-turns") + 1], "150")
        self.assertLess(argv.index("--settings"), argv.index("-p"))
        self.assertEqual(argv[-1], "PROMPT")


class DenyListTest(NightCase):
    def test_each_attempt_gets_guides_and_a_deny_list(self):
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        lines = self.engine_lines()
        self.assertIn("settings deny", lines)
        self.assertIn("system rules python", lines)
        self.assertIn("turns 150", lines)
        settings = self.settings_log.read_text()
        for rule in ("Bash(git push:*)", "Bash(gh:*)", "WebFetch",
                     "Edit(.github/**)", "Write(.env)"):
            self.assertIn(rule, settings)


class GuidesTest(unittest.TestCase):
    def test_the_stack_guide_follows_the_repo_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guides = root / "guides"
            guides.mkdir()
            (guides / "rules.md").write_text("- shared rule\n")
            for stack, marker in (("go", "go.mod"), ("python", "pyproject.toml"),
                                  ("typescript", "package.json")):
                (guides / f"{stack}.md").write_text(f"# {stack} guide\n")
                (root / marker).write_text("x\n")
                extra = nightly.shared_system_prompt(guides, root)
                self.assertIn(f"# {stack} guide", extra)
                self.assertIn("- shared rule", extra)
                self.assertIn("## Nightly rules", extra)
                (root / marker).unlink()

    def test_no_guide_is_written_into_the_work_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guides = root / "guides"
            guides.mkdir()
            (guides / "rules.md").write_text("- shared rule\n")
            work = root / "work"
            work.mkdir()
            nightly.shared_system_prompt(guides, work)
            self.assertEqual(list(work.iterdir()), [])


class CapTest(NightCase):
    def test_a_timed_out_attempt_pushes_its_branch(self):
        os.environ["FAKE_ENGINE_MODE"] = "timeout"
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertTrue(any("time cap" in line for line in self.logs))
        self.assertTrue(any(b.startswith("nightly/lag-1-") for b in self.origin_branches()))
        creates = self.pr_creates()
        self.assertEqual(len(creates), 1)
        self.assertIn("--draft", creates[0])

    def test_a_turn_cap_attempt_pushes_and_stops(self):
        os.environ["FAKE_ENGINE_MODE"] = "turncap"
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertTrue(any("turn cap" in line for line in self.logs))
        self.assertTrue(any(b.startswith("nightly/lag-1-") for b in self.origin_branches()))


class StoppedTest(NightCase):
    def test_a_stopped_ticket_gets_a_draft_pr_and_linear_writes(self):
        os.environ["FAKE_ENGINE_MODE"] = "notest"
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        creates = self.pr_creates()
        self.assertEqual(len(creates), 1)
        self.assertIn("--draft", creates[0])
        self.assertTrue(any(b.startswith("nightly/lag-1-") for b in self.origin_branches()))
        updates = [write for write in self.linear.writes if write[0] == "update"]
        self.assertEqual(updates[0][2], "st-todo")
        self.assertIn("lbl-human", updates[0][3])
        self.assertTrue(any("no test file changed" in body
                            for body in self.comments_on("LAG-1")))

    def test_a_ci_failure_stops_with_the_same_linear_writes(self):
        os.environ["FAKE_GH_CHECKS"] = "fail"
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertTrue(any("CI failed" in body for body in self.comments_on("LAG-1")))
        updates = [write for write in self.linear.writes if write[0] == "update"]
        self.assertEqual(updates[0][2], "st-todo")
        self.assertIn("lbl-human", updates[0][3])

    def test_a_stopped_ticket_is_not_picked_again(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-1:notest"
        night = self.make_night([ticket("LAG-1"), ticket("LAG-2")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        starts = [line.split()[1] for line in self.engine_lines()
                  if line.startswith("start ")]
        self.assertEqual(starts, ["LAG-1", "LAG-2"])

    def test_three_stopped_in_a_row_end_the_night(self):
        os.environ["FAKE_ENGINE_MODE"] = "notest"
        tickets = [ticket(f"LAG-{n}") for n in range(1, 5)]
        night = self.make_night(tickets, AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 1)
        starts = [line for line in self.engine_lines() if line.startswith("start ")]
        self.assertEqual(len(starts), 3)
        self.assertTrue(any("Brake" in line for line in self.logs))

    def test_a_green_pr_resets_the_brake(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-1:notest,LAG-2:notest,LAG-4:notest"
        tickets = [ticket(f"LAG-{n}") for n in range(1, 5)]
        night = self.make_night(tickets, AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        starts = [line.split()[1] for line in self.engine_lines()
                  if line.startswith("start ")]
        self.assertEqual(starts, ["LAG-1", "LAG-2", "LAG-3", "LAG-4"])

    def test_the_brake_count_is_config(self):
        os.environ["FAKE_ENGINE_MODE"] = "notest"
        self.write_config(brake=2)
        tickets = [ticket(f"LAG-{n}") for n in range(1, 4)]
        night = self.make_night(tickets, AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 1)
        starts = [line for line in self.engine_lines() if line.startswith("start ")]
        self.assertEqual(len(starts), 2)


class GatesTest(NightCase):
    def gate(self, entry=None):
        wc = nightly.WorkCopy(src=self.src, path=self.src, branch="nightly/test")
        gates = nightly.Gates({"fix_rounds": 2, "max_changed_lines": 300})
        return gates.check(wc, entry or {"protected": nightly.DEFAULT_PROTECTED,
                                         "checks": {"tests": "true"},
                                         "max_changed_lines": 300})

    def commit(self, content, files=("app.py",), with_test=True):
        git(self.src, "checkout", "-B", "nightly/test", "origin/main")
        for name in files:
            target = self.src / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        if with_test:
            test = self.src / "tests" / "test_app.py"
            test.parent.mkdir(parents=True, exist_ok=True)
            test.write_text("def test_ok(): pass\n")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-m", "change")

    def test_no_commits_is_refused(self):
        result = self.gate()
        self.assertFalse(result.ok)
        self.assertIn("no commits", result.reason)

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

    def test_one_commit_over_200_lines_is_refused(self):
        self.commit("\n".join([f"line_{n} = {n}" for n in range(210)]) + "\n")
        result = self.gate()
        self.assertFalse(result.ok)
        self.assertIn("200", result.reason)

    def test_a_commit_over_100_lines_is_listed_but_allowed(self):
        self.commit("\n".join([f"line_{n} = {n}" for n in range(120)]) + "\n")
        result = self.gate()
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(len(result.oversized), 1)
        self.assertGreater(result.oversized[0][1], 100)

    def test_a_change_without_a_test_is_refused(self):
        self.commit("print('changed')\n", with_test=False)
        result = self.gate()
        self.assertFalse(result.ok)
        self.assertIn("no test file changed", result.reason)

    def test_a_docs_only_change_needs_no_test(self):
        self.commit("# Note\n", files=("docs/note.md",), with_test=False)
        result = self.gate()
        self.assertTrue(result.ok, result.reason)

    def test_markdown_and_lock_files_do_not_count(self):
        self.commit("print('changed')\n")
        (self.src / "README.md").write_text("\n".join(["x"] * 500) + "\n")
        (self.src / "package-lock.json").write_text(
            json.dumps({"fill": ["x"] * 500}) + "\n")
        (self.src / "fixtures").mkdir()
        (self.src / "fixtures" / "data.json").write_text(
            json.dumps({"fill": ["x"] * 500}) + "\n")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-m", "docs and lock")
        result = self.gate({"protected": nightly.DEFAULT_PROTECTED,
                            "checks": {"tests": "true"}, "max_changed_lines": 30})
        self.assertTrue(result.ok, result.reason)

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


class GateNightTest(NightCase):
    """Each Gate refusal ends the whole Night as Stopped with the same Linear writes."""

    def run_with(self, mode, limit=300):
        os.environ["FAKE_ENGINE_MODE"] = mode
        self.write_registry(limit=limit)
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        return night.run()

    def assert_stopped_with_reason(self, reason):
        self.assertTrue(any(reason in line for line in self.logs), self.logs)
        creates = self.pr_creates()
        self.assertEqual(len(creates), 1)
        self.assertIn("--draft", creates[0])
        self.assertTrue(any(reason in body for body in self.comments_on("LAG-1")))

    def test_protected_path_stops_the_attempt(self):
        self.assertEqual(self.run_with("protected"), 0)
        self.assert_stopped_with_reason("protected paths changed")

    def test_a_hard_sized_commit_stops_the_attempt(self):
        self.assertEqual(self.run_with("bigcommit"), 0)
        self.assert_stopped_with_reason("limit 200")

    def test_a_too_big_pr_stops_the_attempt(self):
        self.assertEqual(self.run_with("bigpr", limit=10), 0)
        self.assert_stopped_with_reason("changed lines (limit 10)")

    def test_a_docs_only_change_ships_a_green_pr(self):
        self.assertEqual(self.run_with("docs"), 0)
        creates = self.pr_creates()
        self.assertEqual(len(creates), 1)
        self.assertNotIn("--draft", creates[0])


class OversizedCommitBodyTest(NightCase):
    def test_an_oversized_commit_is_named_in_the_pr_body(self):
        os.environ["FAKE_ENGINE_MODE"] = "bigsoft"
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        creates = self.pr_creates()
        self.assertEqual(len(creates), 1)
        body = creates[0][creates[0].index("--body") + 1]
        self.assertIn("Oversized commits", body)


if __name__ == "__main__":
    unittest.main()
