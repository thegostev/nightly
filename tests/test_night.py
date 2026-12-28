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
from unittest.mock import patch
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parents[1]))

import nightly  # noqa: E402
import kindslib  # noqa: E402

REAL_KINDS = ROOT.parents[1] / "kinds.yaml"
REAL_GUARDRAILS = ROOT.parents[2] / "guardrails"

JOB_OPENING_KINDS = """
version: 1
queue_order: [agent:job-opening]
defaults:
  guardrails: [core]
  budget: {max_turns: 4, timeout_min: 2}
kinds:
  agent:job-opening:
    description: A job opening Alex might apply to.
    default_blocks: [decode, reputation, extras]
    blocks:
      decode:
        mode: recipe
        steps:
          - Archetype.
          - Must-haves vs nice-to-haves.
      reputation:
        mode: outcome
        goal: Verdict on the company.
        done_when:
          - At least 3 dated sources.
      interview:
        mode: outcome
        goal: Top 10 likely questions.
        done_when:
          - Every question maps to a story.
      extras:
        mode: explore
        question: What else would change the call?
    refs: [jobbjakt/targets.md]
"""

MULTI_KINDS = """
version: 1
queue_order: [agent:summarize, agent:freestyle]
defaults:
  guardrails: [core]
  budget: {max_turns: 4, timeout_min: 2}
kinds:
  agent:summarize:
    description: Notes.
    default_blocks: [notes]
    blocks:
      notes:
        mode: recipe
        steps:
          - 5-7 key ideas.
  agent:freestyle:
    description: Anything useful.
    default_blocks: [choose]
    blocks:
      choose:
        mode: explore
        question: What would help Alex most?
        ideas: [risks, next_3_actions]
"""

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_NOSYSTEM": "1",
}
LABEL_IDS = {"agent:dev": "lbl-ready", "ready-for-human": "lbl-human",
             "repo:demo": "lbl-repo", "agent:summarize": "lbl-summarize",
             "agent:done": "lbl-done"}


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   text=True, env={**os.environ, **GIT_ENV})


def ticket(ident, title="Do the thing", priority=2, labels=("agent:dev",),
           state="backlog", children=(), children_done=(), blocked_by=(), delegate=None,
           slug="abc123", created="2026-12-01T00:00:00Z", url="",
           project_name="Other", project_status="started", initiatives=(),
           project_id="proj-abc", parent=None, description="Make it so."):
    return {
        "id": ident, "identifier": ident, "title": title,
        "description": description, "url": url or f"https://linear.app/lage/issue/{ident}",
        "priority": priority,
        "createdAt": created, "state": {"type": state, "name": state},
        "labels": {"nodes": [{"id": LABEL_IDS.get(name, name), "name": name}
                             for name in labels]},
        "project": {
            "id": project_id, "slugId": slug, "name": project_name,
            "status": {"type": project_status},
            "initiatives": {"nodes": [{"name": name} for name in initiatives]},
        },
        "parent": parent,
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
        self.created = []
        self.relations = []
        self.documents = []
        self.project_updates = []
        self.fail_comment_marker = None
        self.failed_comments = []
        self._labels = {"agent:dev": "lbl-ready", "ready-for-human": "lbl-human",
                        "agent:summarize": "lbl-summarize", "agent:done": "lbl-done"}
        self._states = {"Backlog": "st-backlog", "Todo": "st-todo",
                        "In Progress": "st-progress", "Done": "st-done"}

    def issues(self, team):
        self.calls += 1
        return copy.deepcopy(self.tickets)

    def comments(self, issue_id):
        return list(self.comment_bodies.get(issue_id, []))

    def create_comment(self, issue_id, body):
        if self.fail_comment_marker and self.fail_comment_marker in body:
            self.failed_comments.append(body)
            raise RuntimeError("simulated Linear 500")
        self.comment_bodies.setdefault(issue_id, []).append(body)
        self.writes.append(("comment", issue_id, body))

    def team_meta(self, team):
        return {"id": "team-lag", "labels": dict(self._labels),
                "states": dict(self._states)}

    def sub_issues(self, parent_id):
        children = [issue for issue in self.tickets
                    if (issue.get("parent") or {}).get("id") == parent_id]
        return [{"id": issue["id"], "identifier": issue["identifier"],
                 "title": issue.get("title", ""),
                 "description": issue.get("description", ""),
                 "inverseRelations": copy.deepcopy(issue.get("inverseRelations")
                                                   or {"nodes": []}),
                 "state": copy.deepcopy(issue["state"]),
                 "comments": {"nodes": [
                     {"body": body}
                     for body in self.comment_bodies.get(issue["id"], [])]}}
                for issue in children]

    def create_issue(self, inputs):
        parent_id = inputs.get("parentId")
        parent = next((issue for issue in self.tickets
                       if issue["id"] == parent_id), None)
        number = 100 + len(self.created)
        ident = f"LAG-{number}"
        project = copy.deepcopy(parent["project"]) if parent else {
            "id": inputs.get("projectId", "proj-abc"), "slugId": "abc123",
            "name": "Other", "status": {"type": "started"}, "initiatives": {"nodes": []}}
        issue = ticket(
            ident, title=inputs.get("title", ""),
            priority=inputs.get("priority", 0), state="backlog",
            url=f"https://linear.app/lage/issue/{ident}",
            project_name=project.get("name", "Other"),
            project_id=project.get("id", "proj-abc"),
            parent={"id": parent_id, "identifier": parent["identifier"]}
            if parent else None)
        issue["description"] = inputs.get("description", "")
        self.tickets.append(issue)
        if parent is not None:
            parent["children"]["nodes"].append(
                {"identifier": ident, "state": {"type": "backlog"}})
        self.created.append(ident)
        self.writes.append(("create", ident, inputs))
        return {"id": ident, "identifier": ident}

    def create_label(self, team_id, name):
        value = "lbl-" + name.split(":")[-1]
        self._labels[name] = value
        self.writes.append(("label", name))
        return value

    def create_relation(self, blocker_id, blocked_id):
        self.relations.append((blocker_id, blocked_id))
        blocker = next(issue for issue in self.tickets
                       if blocker_id in (issue["id"], issue["identifier"]))
        blocked = next(issue for issue in self.tickets
                       if blocked_id in (issue["id"], issue["identifier"]))
        blocked["inverseRelations"]["nodes"].append({
            "type": "blocks",
            "issue": {"identifier": blocker["identifier"],
                      "state": copy.deepcopy(blocker["state"])}})
        self.writes.append(("relation", blocker_id, blocked_id))

    def create_document(self, issue_id, title, content):
        url = f"https://linear.app/lage/document/doc-{len(self.documents) + 1}"
        self.documents.append({"issue": issue_id, "title": title,
                               "content": content, "url": url})
        self.writes.append(("document", issue_id, title, content))
        return url

    def project_update(self, project_id, body, health="onTrack"):
        self.health = health
        self.project_updates.append((project_id, body))
        self.writes.append(("project-update", project_id, body))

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
            if state_name:
                for other in self.tickets:
                    for relation in (other.get("inverseRelations") or {}).get("nodes") or []:
                        related = relation.get("issue") or {}
                        if related.get("identifier") == issue["identifier"]:
                            related["state"] = copy.deepcopy(issue["state"])


class FakeToolClient:
    """The shared tool server's interface, applied to the fake Linear (LAG-1290).

    Nightly talks to the server through this seam; the server's own tests prove
    the Gates. Here the writes land in FakeLinear, so the Night's outcomes are
    still asserted where every other test asserts them.
    """

    TOOLS = [
        ("web_search", "Search the web read-only and return results with source and date."),
        ("web_fetch", "Fetch one URL read-only and return its text and links."),
        ("linear_comment", "Post one comment on this Errand's own issue."),
        ("linear_document", "Create one Linear Document on this Errand's own issue."),
        ("linear_label_add", "Add one label to this Errand's own issue."),
        ("result_comment", "Post the one Result comment and add agent:done."),
    ]

    def __init__(self, linear):
        self.linear = linear
        self.calls = []

    def list_tools(self):
        return [{"name": name, "description": description,
                 "inputSchema": {"type": "object", "properties": {}}}
                for name, description in self.TOOLS]

    def call_tool(self, name, arguments=None):
        arguments = arguments or {}
        self.calls.append((name, dict(arguments)))
        issue = self._issue()
        if name == "linear_comment":
            self.linear.create_comment(issue["id"], arguments["body"])
            return "posted"
        if name == "linear_label_add":
            self._add_label(issue, arguments["label"])
            return "added"
        if name == "linear_document":
            return self.linear.create_document(
                issue["id"], arguments["title"], arguments["content"])
        if name == "result_comment":
            if any(nightly.RESULT_MARKER in body
                   for body in self.linear.comments(issue["id"])):
                return "already posted"
            self.linear.create_comment(
                issue["id"], f"{nightly.RESULT_MARKER}\n{arguments['body']}")
            self._add_label(issue, nightly.ERRAND_DONE_LABEL)
            return "posted"
        if name in ("web_search", "web_fetch"):
            return "web result (2026-03-14, example.com)"
        raise AssertionError(f"unexpected tool call {name}")

    def _issue(self):
        for issue in self.linear.tickets:
            names = {node["name"] for node in issue["labels"]["nodes"]}
            if any(name.startswith("agent:")
                   and name not in ("agent:dev", "agent:done") for name in names):
                return issue
        raise AssertionError("no Errand issue")

    def _add_label(self, issue, name):
        label_id = self.linear._labels.get(name)
        if not label_id:
            label_id = self.linear.create_label("team-lag", name)
        current = [node["id"] for node in issue["labels"]["nodes"]]
        if label_id not in current:
            current.append(label_id)
        self.linear.update_issue(issue["id"], label_ids=current)

    def close(self):
        pass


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


class SleepClock:
    """A clock whose sleep moves time forward and records the wait."""

    def __init__(self, start, step=timedelta(0)):
        self.current = start
        self.step = step
        self.slept = []

    def __call__(self):
        value = self.current + self.step
        self.current += self.step
        return value

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.current += timedelta(seconds=seconds)


class FakeQuota:
    """Session/weekly balance with scripted session readings."""

    def __init__(self, session=None, reset=None, weekly=None,
                 retry_seconds=600, cap=70.0):
        self.sessions = list(session or [])
        self.reset = reset
        self.weekly_seq = list(weekly) if isinstance(weekly, list) else None
        self.weekly_index = -1
        self.weekly_remaining = (self.weekly_seq[0] if self.weekly_seq else weekly)
        self.retry_seconds = retry_seconds
        self.weekly_cap_pct = cap

    def refresh(self):
        if self.weekly_seq is not None:
            self.weekly_index = min(self.weekly_index + 1, len(self.weekly_seq) - 1)
            self.weekly_remaining = self.weekly_seq[self.weekly_index]

    def session_remaining(self):
        if self.sessions:
            return self.sessions.pop(0)
        return 100.0

    def session_reset(self):
        return self.reset

    def weekly_remaining(self):
        return self.weekly_remaining

    def weekly_used(self):
        return None if self.weekly_remaining is None else 100.0 - self.weekly_remaining

    def over_weekly_cap(self):
        used = self.weekly_used()
        return used is not None and used > self.weekly_cap_pct


ENGINE = """#!/usr/bin/env python3
import json, os, re, subprocess, sys, time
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
if "NIGHTLY_PLAN" in prompt:
    note("plan %s" % ident)
    if "--max-turns" in argv:
        note("plan-turns " + argv[argv.index("--max-turns") + 1])
    if "--disallowedTools" in argv:
        note("plan-disallowed " + argv[argv.index("--disallowedTools") + 1])
    if os.environ.get("FAKE_PLAN_WRITES"):
        write("stray_from_plan.py", "x = 1\\n")
    found = re.search(r"(\\d+)-line PR limit", prompt)
    limit = int(found.group(1)) if found else 300
    est = max(1, int(limit * 0.5))
    seq = os.environ.get("FAKE_PLAN_SEQ")
    if seq:
        items = json.loads(seq)
        counter = log + ".plan"
        n = int(open(counter).read()) if os.path.exists(counter) else 0
        with open(counter, "w") as fh:
            fh.write(str(n + 1))
        print(items[min(n, len(items) - 1)])
    elif os.environ.get("FAKE_PLAN_JSON"):
        print(os.environ["FAKE_PLAN_JSON"])
    else:
        print(json.dumps({"units": [{
            "title": ident + " slice", "delivers": "the change",
            "files": ["app.py", "tests/test_impl.py"], "est_lines": est,
            "depends_on": [], "test_target": "tests/test_impl.py"}]}))
    sys.exit(0)
if "Split Ticket" in prompt and "Reply with only JSON" in prompt:
    note("split %s" % ident)
    found = re.search(r"(\\d+)-line PR limit", prompt)
    est = max(1, int(int(found.group(1)) * 0.5)) if found else 100
    print(os.environ.get("FAKE_SPLIT_JSON") or json.dumps({"units": [
        {"title": "First slice", "delivers": "the first thing", "files": ["first.py"],
         "est_lines": est, "depends_on": [], "test_target": "tests/test_first.py"},
        {"title": "Second slice", "delivers": "the second thing", "files": ["second.py"],
         "est_lines": est, "depends_on": [], "test_target": "tests/test_second.py"}]}))
    sys.exit(0)
note("start %s %s" % (ident, os.getcwd()))
if "--settings" in argv:
    settings = open(argv[argv.index("--settings") + 1]).read()
    with open(os.environ["FAKE_ENGINE_SETTINGS_LOG"], "w") as fh:
        fh.write(settings)
    note("settings " + ("deny" if '"deny"' in settings else "open"))
if "--mcp-config" in argv and not argv[argv.index("--mcp-config") + 1].startswith("{"):
    config = open(argv[argv.index("--mcp-config") + 1]).read()
    note("mcp " + ("heim-tools" if "heim-tools" in config else "other")
         + " " + ("server.py" if "server.py" in config else "no-server")
         + " " + ("LAG-2" if "LAG-2" in config else "no-issue"))
    note("web only" if "--web-only" in config and "--strict-mcp-config" in argv
         and "--tools" in argv and not argv[argv.index("--tools") + 1] else "not isolated")
    note("mcpkeys " + ("linearkey yes" if os.environ.get("LINEAR_API_KEY")
                       else "linearkey no"))
if "--append-system-prompt" in argv:
    extra = argv[argv.index("--append-system-prompt") + 1]
    note("system " + ("rules" if "keep changes small" in extra else "no-rules") +
         " " + ("python" if "Use pytest" in extra else "no-stack"))
if "--max-turns" in argv:
    note("turns " + argv[argv.index("--max-turns") + 1])
modes = dict(part.split(":", 1) for part in
             os.environ.get("FAKE_ENGINE_MODES", "").split(",") if part)
mode = modes.get(ident, os.environ.get("FAKE_ENGINE_MODE", ""))
resumed = "Resume this Paused Ticket" in prompt
if resumed:
    note("handoff %s" % ident)
if resumed and mode in ("", "quota"):
    mode = "resume"
if mode == "" and "is not ready to ship:" in prompt:
    mode = "fix"
if mode == "fail":
    print("the model crashed")
    sys.exit(1)
if mode == "empty":
    sys.exit(0)
if mode == "errand":
    print("**Verdict:** Worth doing.\\n"
          "- The core idea is explained clearly (2026-03-14, example.com).\\n"
          "- It gives three concrete actions.\\n"
          "- The advanced part needs a paid account.\\n\\n"
          "**Gaps / assumptions:**\\n"
          "- Not verified: the current price.\\n"
          "- Assumed: Alex wants the notes for work.")
    sys.exit(0)
if mode == "errand-sections":
    found = re.search(r"## Kind (agent:\\S+)", prompt)
    label = found.group(1) if found else "agent:unknown"
    print("**Verdict:** Worked %s.\\n"
          "- Fact one for %s (2026-03-14, example.com).\\n"
          "- Fact two.\\n"
          "- Fact three.\\n\\n"
          "**Gaps / assumptions:**\\n"
          "- Not verified: the current price.\\n"
          "- Assumed: Alex wants this." % (label, label))
    sys.exit(0)
if mode == "errand-blocks":
    blocks = re.findall(r"### Block (\\w+)", prompt)
    print("**Verdict:** Blocks: %s.\\n"
          "- Fact one (2026-03-14, example.com).\\n"
          "- Fact two.\\n"
          "- Fact three.\\n\\n"
          "**Gaps / assumptions:**\\n"
          "- Not verified: one.\\n"
          "- Assumed: two." % ", ".join(blocks))
    sys.exit(0)
if mode == "needs-info":
    print("NIGHTLY_NEEDS_INFO:\\n"
          "- Which course URL should I use?\\n"
          "- Do you want notes or an outline?")
    sys.exit(0)
if mode == "document":
    print("**Verdict:** Worth doing.\\n"
          "- The core idea is explained clearly (2026-03-14, example.com).\\n"
          "- It gives three concrete actions.\\n"
          "- The advanced part needs a paid account.\\n\\n"
          "**Gaps / assumptions:**\\n"
          "- Not verified: the current price.\\n"
          "- Assumed: Alex wants the notes for work.\\n\\n"
          "NIGHTLY_DOCUMENT:\\n"
          "# Long notes\\n\\n"
          "A long section that does not fit in the comment.")
    sys.exit(0)
if mode == "split":
    print("NIGHTLY_SPLIT: the whole feature is too big for one PR")
    sys.exit(0)
if mode == "dirty":
    with open("app.py", "a") as fh:
        fh.write("# left uncommitted\\n")
    sys.exit(0)
if mode == "docs":
    write("docs/note.md", "# Note\\n")
elif mode == "fix":
    write("fix_%d.py" % time.time_ns(), "print('fixed')\\n")
elif mode == "resume":
    write("app.py", "print('continued')\\n")
    write("tests/test_impl.py", "def test_ok(): pass\\n")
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
if mode == "quota":
    fixture = os.environ.get("FAKE_QUOTA_OUT", "")
    print(open(fixture).read() if fixture and os.path.exists(fixture)
          else "API Error: 429 usage limit exceeded")
    sys.exit(1)
if mode == "slow":
    time.sleep(30)
if mode == "turncap":
    print("Error: Reached max turns (150)")
    sys.exit(1)
if mode == "timeout":
    time.sleep(10)
note("end %s %s" % (ident, os.getcwd()))
"""

GH = """#!/usr/bin/env python3
import json, os, subprocess, sys, tempfile, time
args = sys.argv[1:]
log = os.environ["FAKE_GH_LOG"]
lines = open(log).read().splitlines() if os.path.exists(log) else []
with open(log, "a") as fh:
    fh.write(json.dumps(args) + "\\n")

def run_git(cwd, *cmd):
    env = dict(os.environ)
    env.update({"GIT_AUTHOR_NAME": "gh", "GIT_AUTHOR_EMAIL": "gh@test",
                "GIT_COMMITTER_NAME": "gh", "GIT_COMMITTER_EMAIL": "gh@test"})
    subprocess.run(["git", *cmd], cwd=cwd, check=True, capture_output=True,
                   text=True, env=env)

def push_main(path, content, message):
    origin = os.environ["FAKE_ORIGIN"]
    folder = tempfile.mkdtemp(prefix="gh-main-")
    target = os.path.join(folder, "repo")
    run_git(folder, "clone", "-q", origin, target)
    run_git(target, "checkout", "main")
    full = os.path.join(target, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as fh:
        fh.write(content)
    run_git(target, "add", "-A")
    run_git(target, "commit", "-m", message)
    run_git(target, "push", "origin", "main")

if args[:2] == ["pr", "create"]:
    number = sum(1 for line in lines if '"pr", "create"' in line) + 1
    print("https://github.com/x/demo/pull/%d" % number)
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    existing = os.environ.get("FAKE_GH_EXISTING")
    if existing:
        print(existing)
        sys.exit(0)
    sys.exit(1)
if args[:2] == ["pr", "list"]:
    count = int(os.environ.get("FAKE_GH_OPEN_NIGHTLY", "0"))
    rows = [{"headRefName": "nightly/lag-open-%d" % n, "isDraft": False,
             "files": [], "changedFiles": 0} for n in range(count)]
    for line in lines:
        args0 = json.loads(line)
        if args0[:2] == ["pr", "create"] and "--head" in args0:
            rows.append({"headRefName": args0[args0.index("--head") + 1],
                         "isDraft": "--draft" in args0, "files": [], "changedFiles": 0})
    print(json.dumps(rows))
    sys.exit(0)
if args[:2] == ["pr", "checks"]:
    move = os.environ.get("FAKE_GH_MOVE_MAIN")
    flag = log + ".moved"
    if move and not os.path.exists(flag):
        open(flag, "w").write("1")
        if move == "conflict":
            push_main("app.py", "print('main moved')\\n", "main moved")
        else:
            push_main("main.txt", "moved\\n", "main moved")
    pause = os.environ.get("FAKE_GH_CHECKS_SLEEP")
    if pause:
        time.sleep(float(pause))
    state = os.environ.get("FAKE_GH_CHECKS", "pass")
    print(json.dumps([] if state == "absent" else [{"bucket": state}]))
    sys.exit(1 if state == "fail" else 0)
if args[:2] == ["pr", "merge"]:
    branch = args[2]
    origin = os.environ["FAKE_ORIGIN"]
    folder = tempfile.mkdtemp(prefix="gh-merge-")
    target = os.path.join(folder, "repo")
    run_git(folder, "clone", "-q", origin, target)
    run_git(target, "checkout", "main")
    run_git(target, "merge", "--squash", "origin/" + branch)
    run_git(target, "commit", "-m", "squash " + branch)
    run_git(target, "push", "origin", "main")
    if "--delete-branch" in args:
        subprocess.run(["git", "--git-dir", origin, "branch", "-D", branch],
                       capture_output=True, text=True)
    print("merged " + branch)
    sys.exit(0)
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
        # Test remotes are real local bare repositories, never production URLs.
        local = patch.object(nightly, "matches_remote",
                             side_effect=lambda url, repo: url == str(self.origin))
        local.start()
        self.addCleanup(local.stop)
        self.src = self.tmp / "demo"
        self.guides = self.tmp / "guides"
        self.guides.mkdir()
        (self.guides / "python.md").write_text("# Python\nUse pytest.\n")
        (self.guides / "go.md").write_text("# Go\nUse %w.\n")
        self.make_repo()
        self.registry_path = self.tmp / "repos.toml"
        self.write_registry()
        self.write_script("ollama", ENGINE)
        self.gh_script = self.write_script("gh", GH)
        self.config_path = self.tmp / "nightly.toml"
        self.work_root = self.tmp / "work"
        self.write_config()
        self.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{self.bin}:{self.old_path}"
        os.environ["FAKE_ENGINE_LOG"] = str(self.engine_log)
        os.environ["FAKE_ENGINE_SETTINGS_LOG"] = str(self.settings_log)
        os.environ["FAKE_GH_LOG"] = str(self.gh_log)
        os.environ["FAKE_ORIGIN"] = str(self.origin)
        os.environ["FAKE_QUOTA_OUT"] = str(ROOT / "tests" / "fixtures" / "quota_out.txt")
        for key in ("FAKE_ENGINE_MODE", "FAKE_ENGINE_MODES", "FAKE_GH_CHECKS",
                    "FAKE_SPLIT_JSON", "FAKE_GH_EXISTING", "FAKE_GH_MOVE_MAIN",
                    "FAKE_GH_CHECKS_SLEEP", "FAKE_PLAN_JSON", "FAKE_PLAN_SEQ",
                    "FAKE_GH_OPEN_NIGHTLY", "FAKE_PLAN_WRITES", "NIGHTLY_KINDS"):
            os.environ.pop(key, None)
        self.addCleanup(self.restore_env)
        self.logs = []

    def restore_env(self):
        os.environ["PATH"] = self.old_path
        for key in ("FAKE_ENGINE_LOG", "FAKE_ENGINE_SETTINGS_LOG", "FAKE_GH_LOG",
                    "FAKE_ENGINE_MODE", "FAKE_ENGINE_MODES", "FAKE_GH_CHECKS",
                    "FAKE_QUOTA_OUT", "FAKE_SPLIT_JSON", "FAKE_GH_EXISTING",
                    "FAKE_GH_MOVE_MAIN", "FAKE_GH_CHECKS_SLEEP", "FAKE_PLAN_JSON",
                    "FAKE_PLAN_SEQ", "FAKE_GH_OPEN_NIGHTLY", "FAKE_PLAN_WRITES",
                    "FAKE_ORIGIN", "NIGHTLY_KINDS"):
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

    def write_registry(self, limit=300, path=None, auto_merge=False, smoke=(),
                       deploy="", acceptance="", smoke_retries=2,
                       smoke_wait_s=0, require_ci=True, extra=""):
        smoke_value = "[" + ", ".join(json.dumps(item) for item in smoke) + "]"
        self.registry_path.write_text(
            f"""[repos.demo]
path = {json.dumps(path or str(self.src))}
github = "x/demo"
linear_projects = ["abc123"]
checks = {{ tests = "true" }}
max_changed_lines = {limit}
require_ci = {json.dumps(bool(require_ci))}
auto_merge = {json.dumps(bool(auto_merge))}
deploy = {json.dumps(deploy)}
smoke = {smoke_value}
smoke_retries = {smoke_retries}
smoke_wait_s = {smoke_wait_s}
acceptance = {json.dumps(acceptance)}
{extra}
""")

    def write_config(self, brake=3, time_cap=0.05, min_start=45, end="06:00",
                     max_subs=5, ci_fix_rounds=0, ci_timeout=5):
        self.config_path.write_text(
            f"""registry = {json.dumps(str(self.registry_path))}

[night]
start = "00:01"
end = {json.dumps(end)}
min_start_minutes = {min_start}
brake_count = {brake}

[linear]
team = "LAG"
ready_label = "agent:dev"
human_label = "ready-for-human"
todo_state = "Todo"
done_state = "Done"
maintenance_project = "Maintenance & Enablement"
initiative = "Making"

[quota]
url = "http://localhost:11434/api/balance"
weekly_cap_pct = 70
retry_minutes = 10
balance_poll_seconds = 0
balance_retry_seconds = 0

[splitting]
max_subtickets = {max_subs}

[report]
project_id = "proj-nightly"

[engine]
model = "test-model"
time_cap_minutes = {time_cap}
turn_cap = 150

[gates]
max_open_prs = 10
fix_rounds = 2
max_changed_lines = 300

[github]
ci_timeout_minutes = {ci_timeout}
ci_fix_rounds = {ci_fix_rounds}

[paths]
work_root = {json.dumps(str(self.work_root))}
log_dir = {json.dumps(str(self.tmp / "logs"))}
lock = {json.dumps(str(self.tmp / "lock"))}
guides = {json.dumps(str(self.guides))}
claude_settings = {json.dumps(str(self.tmp / "claude-settings.json"))}
""")

    def make_night(self, tickets, clock, dry_run=False, issue=None, quota=None,
                   linear=None, kinds=None, guardrails=None, tool_client=None):
        self.linear = linear or FakeLinear(tickets)
        config = nightly.load_config(str(self.config_path))
        registry = nightly.Registry(str(self.registry_path))
        queue = nightly.Queue(self.linear, registry, config.get("linear"))
        tracker = nightly.Tracker(self.linear, config.get("linear"), dry_run=dry_run)
        night = nightly.Night(
            config, queue, nightly.Engine(config.get("engine")),
            nightly.Gates(config.get("gates")), nightly.GitHub(config.get("github")),
            config["paths"]["work_root"], tracker=tracker, clock=clock,
            dry_run=dry_run, issue=issue, log_fn=self.logs.append,
            quota=quota, sleep_fn=getattr(clock, "sleep", None),
            kinds=kinds if kinds is not None else kindslib.Kinds.from_file(REAL_KINDS),
            kindslib=kindslib,
            guardrails_dir=guardrails or REAL_GUARDRAILS,
            tool_client=tool_client or FakeToolClient(self.linear))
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

    def project_updates(self):
        return self.linear.project_updates

    def engine_starts(self):
        return [line.split()[1] for line in self.engine_lines()
                if line.startswith("start ")]

    def origin_file(self, path, ref="main"):
        return subprocess.run(
            ["git", "--git-dir", str(self.origin), "show", f"{ref}:{path}"],
            check=True, capture_output=True, text=True).stdout

    def origin_has(self, path, ref="main"):
        result = subprocess.run(
            ["git", "--git-dir", str(self.origin), "cat-file", "-e", f"{ref}:{path}"],
            capture_output=True, text=True)
        return result.returncode == 0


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

    def queue_for(self, tickets):
        config = nightly.load_config(str(self.config_path))
        return nightly.Queue(FakeLinear(tickets), nightly.Registry(str(self.registry_path)),
                             config.get("linear"))

    def test_agent_dev_selects_the_ticket(self):
        ranked, skipped = self.queue_for(
            [ticket("LAG-1", labels=("agent:dev",))]).collect()
        self.assertEqual([t.identifier for t in ranked], ["LAG-1"])
        self.assertEqual(skipped, [])

    def test_agent_infra_is_not_a_ready_label(self):
        ranked, skipped = self.queue_for(
            [ticket("LAG-1", labels=("agent-infra",))]).collect()
        self.assertEqual(ranked, [])
        self.assertIn("no agent:dev label", skipped[0][1])

    def test_a_label_merely_containing_agent_dev_is_not_a_ready_label(self):
        ranked, skipped = self.queue_for(
            [ticket("LAG-1", labels=("my-agent:dev",))]).collect()
        self.assertEqual(ranked, [])
        self.assertIn("no agent:dev label", skipped[0][1])

    def test_dev_respects_all_hold_labels_even_when_named(self):
        for label in ("needs-info", "wontfix", "agent:done"):
            queue = self.queue_for([ticket("LAG-1", labels=("agent:dev", label))])
            for issue_filter in (None, "LAG-1"):
                ranked, skipped = queue.collect(issue_filter)
                self.assertFalse(ranked)
                self.assertIn(label, skipped[0][1])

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
        updates = self.project_updates()
        self.assertEqual(len(updates), 1)
        self.assertIn("had already ended", updates[0][1])


class DryRunTest(NightCase):
    def test_dry_run_writes_nothing_to_github_or_linear(self):
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                dry_run=True)
        self.assertEqual(night.run(), 0)
        self.assertTrue(self.engine_log.exists())
        self.assertTrue(all(c[:2] == ["pr", "list"] for c in self.gh_calls()))
        self.assertEqual(self.origin_branches(), ["main"])
        self.assertEqual(self.linear.writes, [])


class PickOnlyTest(NightCase):
    def test_pick_only_prints_the_queue_and_every_skip_reason(self):
        tickets = [
            ticket("LAG-1", priority=2),
            ticket("LAG-2", labels=("agent:dev", "ready-for-human")),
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
        self.assertIn("no agent:dev label", text)
        self.assertIn("state started is not Backlog or Todo", text)
        self.assertFalse(self.engine_log.exists())


class EngineCommandTest(unittest.TestCase):
    def test_the_engine_call_is_claude_code_via_ollama(self):
        engine = nightly.Engine({
            "model": "deepseek-v4.1-flash:1214-cloud",
            "launch": "ollama launch claude --model {model} --yes -- "
                      "--permission-mode bypassPermissions -p",
        })
        argv = engine.build_argv("PROMPT", "RULES", "/tmp/settings.json")
        self.assertEqual(argv[:7], ["ollama", "launch", "claude", "--model",
                                    "deepseek-v4.1-flash:1214-cloud", "--yes", "--"])
        self.assertIn("--permission-mode", argv)
        self.assertEqual(argv[argv.index("--settings") + 1], "/tmp/settings.json")
        self.assertEqual(argv[argv.index("--append-system-prompt") + 1], "RULES")
        self.assertEqual(argv[argv.index("--max-turns") + 1], "150")
        self.assertLess(argv.index("--settings"), argv.index("-p"))
        self.assertEqual(argv[-1], "PROMPT")


class DenyListTest(NightCase):
    def test_each_attempt_gets_guides_and_a_deny_list(self):
        guardrails = self.tmp / "guardrails"
        guardrails.mkdir()
        (guardrails / "dev.md").write_text("- keep changes small\n")
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                guardrails=guardrails)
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
            guardrails = root / "guardrails"
            guardrails.mkdir()
            (guardrails / "dev.md").write_text("- shared rule\n")
            for stack, marker in (("go", "go.mod"), ("python", "pyproject.toml"),
                                  ("typescript", "package.json")):
                (guides / f"{stack}.md").write_text(f"# {stack} guide\n")
                (root / marker).write_text("x\n")
                extra = nightly.shared_system_prompt(guides, root, guardrails)
                self.assertIn(f"# {stack} guide", extra)
                self.assertIn("- shared rule", extra)
                self.assertIn("## Nightly rules", extra)
                (root / marker).unlink()

    def test_dev_rules_are_read_only_from_the_guardrails_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guides = root / "guides"
            guides.mkdir()
            guardrails = root / "guardrails"
            guardrails.mkdir()
            (guides / "rules.md").write_text("- old copy\n")
            (guardrails / "dev.md").write_text("- new dev rule\n")
            work = root / "work"
            work.mkdir()
            extra = nightly.shared_system_prompt(guides, work, guardrails)
            self.assertIn("- new dev rule", extra)
            self.assertNotIn("old copy", extra)

    def test_no_guide_is_written_into_the_work_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guides = root / "guides"
            guides.mkdir()
            guardrails = root / "guardrails"
            guardrails.mkdir()
            (guardrails / "dev.md").write_text("- shared rule\n")
            work = root / "work"
            work.mkdir()
            nightly.shared_system_prompt(guides, work, guardrails)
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
        self.assertFalse(self.pr_creates())
        self.assertEqual(self.origin_branches(), ["main"])
        self.assertIn("protected paths changed", self.comments_on("LAG-1")[-1])

    def test_a_hard_sized_commit_stops_the_attempt(self):
        self.assertEqual(self.run_with("bigcommit"), 0)
        self.assert_stopped_with_reason("limit 200")

    def test_a_too_big_pr_is_split_instead_of_stopped(self):
        self.assertEqual(self.run_with("bigpr", limit=10), 0)
        self.assertEqual(self.linear.created, ["LAG-100", "LAG-101"])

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


class QuotaTest(unittest.TestCase):
    def test_the_real_balance_fixture_is_parsed(self):
        data = json.loads((ROOT / "tests" / "fixtures" / "balance-legacy.json").read_text())
        quota = nightly.Quota({"url": "http://test/balance"}, fetch=lambda: data)
        self.assertAlmostEqual(quota.session_remaining(), 96.85, delta=0.01)
        self.assertAlmostEqual(quota.weekly_used(), 51.98, delta=0.01)
        self.assertIsNotNone(quota.session_reset())
        self.assertFalse(quota.session_exhausted())
        self.assertFalse(quota.over_weekly_cap())

    def test_exhausted_session_and_weekly_cap(self):
        data = {"included": {"session": {"remaining_percent": 0,
                                         "resets_at": "2026-12-13T05:00:00Z"},
                             "weekly": {"remaining_percent": 20,
                                        "resets_at": "2026-12-14T00:00:00Z"}}}
        quota = nightly.Quota({}, fetch=lambda: data)
        self.assertTrue(quota.session_exhausted())
        self.assertTrue(quota.over_weekly_cap())
        self.assertAlmostEqual(quota.weekly_used(), 80.0)

    def test_an_unreachable_balance_endpoint_is_not_an_error(self):
        quota = nightly.Quota({}, fetch=lambda: None)
        self.assertIsNone(quota.session_remaining())
        self.assertIsNone(quota.weekly_used())
        self.assertFalse(quota.session_exhausted())
        self.assertFalse(quota.over_weekly_cap())


class InfraFailureTest(NightCase):
    def test_a_transient_work_copy_error_does_not_mark_the_ticket_human(self):
        self.write_registry(path=str(self.tmp / "missing-repo"))
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertFalse([write for write in self.linear.writes
                          if write[0] == "update"])
        self.assertTrue(any("could not prepare the work copy" in line
                            for line in self.logs))
        self.assertEqual(night.outcomes, [])
        self.assertIn("absent path", self.project_updates()[0][1])

    def test_a_linear_write_failure_does_not_abort_the_night_or_the_report(self):
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.linear.fail_comment_marker = nightly.SHIPPED_MARKER
        self.assertEqual(night.run(), 0)
        self.assertEqual(len(self.pr_creates()), 1)
        self.assertTrue(any(nightly.SHIPPED_MARKER in body
                            for body in self.linear.failed_comments))
        self.assertEqual(len(self.project_updates()), 1)


class PausedQueueTest(NightCase):
    def test_a_paused_ticket_is_first_and_found_only_by_the_marker(self):
        tickets = [ticket("LAG-1", project_name="Elsewhere"),
                   ticket("LAG-2", project_name="Maintenance & Enablement")]
        linear = FakeLinear(tickets)
        linear.comment_bodies["LAG-1"] = [
            nightly.PAUSE_MARKER + "\nBranch: nightly/lag-1-do-the-thing\n"
            "Stopped at: abc123 feat\nResets at: unknown; retrying every 10 minutes"]
        config = nightly.load_config(str(self.config_path))
        queue = nightly.Queue(linear, nightly.Registry(str(self.registry_path)),
                              config.get("linear"))
        ranked, skipped = queue.collect()
        self.assertEqual(ranked[0].identifier, "LAG-1")
        self.assertTrue(ranked[0].paused)
        self.assertEqual(ranked[0].pause["branch"], "nightly/lag-1-do-the-thing")
        self.assertEqual(skipped, [])
        self.assertFalse(self.work_root.exists())


class PauseResumeTest(NightCase):
    def test_quota_out_pauses_and_the_same_ticket_resumes_first(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-1:quota"
        clock = SleepClock(datetime(2026, 12, 13, 0, 1))
        quota = FakeQuota(session=[0.0, 0.0, 100.0],
                          reset=datetime(2026, 12, 13, 0, 11), weekly=40.0)
        night = self.make_night([ticket("LAG-1", "First"), ticket("LAG-2", "Second")],
                                clock, quota=quota)
        self.assertEqual(night.run(), 0)

        self.assertEqual(self.engine_starts(), ["LAG-1", "LAG-1", "LAG-2"])
        self.assertEqual(len(self.pr_creates()), 2)
        self.assertTrue(any(b.startswith("nightly/lag-1-")
                            for b in self.origin_branches()))
        pauses = [body for body in self.comments_on("LAG-1")
                  if nightly.PAUSE_MARKER in body]
        self.assertEqual(len(pauses), 1)
        self.assertIn("Branch: nightly/lag-1-", pauses[0])
        self.assertEqual(clock.slept, [600])
        starts = [line for line in self.engine_lines() if line.startswith("start ")]
        self.assertNotEqual(starts[0].split()[2], starts[1].split()[2])  # new work copy
        self.assertTrue(any("resumed from a Pause" in line for line in self.logs))
        report = self.project_updates()[0][1]
        self.assertIn("**Awaiting review (2)**", report)
        self.assertNotIn("**Paused (1)**", report)   # it resumed and shipped
        self.assertIn("Quota waits: 1", report)

    def test_without_a_reset_time_it_retries_every_ten_minutes(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-1:quota"
        clock = SleepClock(datetime(2026, 12, 13, 0, 1))
        quota = FakeQuota(session=[0.0, 0.0, 0.0, 100.0], reset=None, weekly=40.0)
        night = self.make_night([ticket("LAG-1")], clock, quota=quota)
        self.assertEqual(night.run(), 0)
        self.assertEqual(clock.slept, [600, 600])
        self.assertTrue(any("retry in 10 minutes" in line for line in self.logs))

    def test_the_end_of_the_night_pauses_the_running_attempt(self):
        self.write_config(time_cap=120, min_start=0, end="00:01:02")
        os.environ["FAKE_ENGINE_MODE"] = "slow"
        clock = FixedClock(datetime(2026, 12, 13, 0, 1))
        night = self.make_night([ticket("LAG-1")], clock,
                                quota=FakeQuota(weekly=40.0))
        self.assertEqual(night.run(), 0)

        self.assertEqual(self.pr_creates(), [])
        self.assertTrue(any(b.startswith("nightly/lag-1-")
                            for b in self.origin_branches()))
        self.assertTrue(any(nightly.PAUSE_MARKER in body
                            for body in self.comments_on("LAG-1")))
        self.assertIn("the Night window ended", self.comments_on("LAG-1")[0])
        report = self.project_updates()[0][1]
        self.assertIn("a Ticket Paused at the end of the Night", report)

    def test_weekly_usage_over_the_cap_ends_the_night_before_any_attempt(self):
        clock = FixedClock(datetime(2026, 12, 13, 0, 1))
        night = self.make_night([ticket("LAG-1")], clock,
                                quota=FakeQuota(weekly=20.0))
        self.assertEqual(night.run(), 1)
        self.assertFalse(self.engine_log.exists())
        self.assertTrue(any("weekly Ollama usage (80.0%) passed the 70% cap" in line
                            for line in self.logs))
        report = self.project_updates()[0][1]
        self.assertIn("weekly Ollama usage (80.0%) passed the 70% cap", report)
        self.assertIn("Brake", "\n".join(self.logs))

    def test_a_pause_does_not_count_toward_the_brake(self):
        self.write_config(brake=1)
        os.environ["FAKE_ENGINE_MODES"] = "LAG-1:quota"
        clock = SleepClock(datetime(2026, 12, 13, 0, 1))
        quota = FakeQuota(session=[0.0, 0.0, 100.0],
                          reset=datetime(2026, 12, 13, 0, 11), weekly=40.0)
        night = self.make_night([ticket("LAG-1"), ticket("LAG-2")], clock, quota=quota)
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.engine_starts(), ["LAG-1", "LAG-1", "LAG-2"])
        self.assertFalse(any(line.startswith("Brake:") for line in self.logs))

    def test_the_next_night_resumes_the_ticket_that_paused_at_0600(self):
        self.write_config(time_cap=120, min_start=0, end="00:01:02")
        os.environ["FAKE_ENGINE_MODE"] = "slow"
        first = self.make_night([ticket("LAG-1")],
                                FixedClock(datetime(2026, 12, 13, 0, 1)),
                                quota=FakeQuota(weekly=40.0))
        self.assertEqual(first.run(), 0)
        self.assertTrue(any(nightly.PAUSE_MARKER in body
                            for body in self.comments_on("LAG-1")))
        linear = self.linear

        self.write_config(time_cap=90, min_start=45, end="06:00")
        os.environ.pop("FAKE_ENGINE_MODE", None)
        before = len([line for line in self.engine_lines()
                      if line.startswith("start LAG-1")])
        second = self.make_night([ticket("LAG-1")],
                                 AdvancingClock(datetime(2026, 12, 14, 0, 1)),
                                 quota=FakeQuota(weekly=40.0), linear=linear)
        self.assertEqual(second.run(), 0)
        self.assertTrue(any("resumed from a Pause" in line for line in self.logs))
        after = len([line for line in self.engine_lines()
                     if line.startswith("start LAG-1")])
        self.assertEqual(after, before + 1)
        self.assertEqual(len(self.pr_creates()), 1)

    def test_a_pause_breaks_the_stopped_in_a_row_streak(self):
        self.write_config(brake=2)
        os.environ["FAKE_ENGINE_MODES"] = "LAG-1:notest,LAG-2:quota,LAG-3:notest"
        clock = SleepClock(datetime(2026, 12, 13, 0, 1))
        quota = FakeQuota(session=[0.0, 0.0, 100.0],
                          reset=datetime(2026, 12, 13, 0, 11), weekly=40.0)
        tickets = [ticket(f"LAG-{n}") for n in range(1, 6)]
        night = self.make_night(tickets, clock, quota=quota)
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.engine_starts(),
                         ["LAG-1", "LAG-2", "LAG-2", "LAG-3", "LAG-4", "LAG-5"])

    def test_a_finished_engine_after_0600_pauses_before_pushing(self):
        self.write_config(time_cap=90, min_start=0, end="00:31")
        night = self.make_night(
            [ticket("LAG-1")],
            AdvancingClock(datetime(2026, 12, 13, 0, 1), timedelta(minutes=10)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.pr_creates(), [])
        self.assertTrue(any(b.startswith("nightly/lag-1-")
                            for b in self.origin_branches()))
        pauses = [body for body in self.comments_on("LAG-1")
                  if nightly.PAUSE_MARKER in body]
        self.assertEqual(len(pauses), 1)
        self.assertIn("before shipping", pauses[0])

    def test_a_rate_limit_with_quota_left_stops_instead_of_pausing(self):
        os.environ["FAKE_ENGINE_MODE"] = "quota"
        quota = FakeQuota(session=[50.0], weekly=40.0)
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                quota=quota)
        self.assertEqual(night.run(), 0)
        self.assertFalse(any(nightly.PAUSE_MARKER in body
                             for body in self.comments_on("LAG-1")))
        self.assertTrue(any("rate-limit error while quota remains" in line
                            for line in self.logs))
        updates = [write for write in self.linear.writes if write[0] == "update"]
        self.assertEqual(updates[0][2], "st-todo")
        self.assertIn("lbl-human", updates[0][3])

    def test_a_pause_whose_branch_is_gone_starts_fresh(self):
        linear = FakeLinear([ticket("LAG-1")])
        linear.comment_bodies["LAG-1"] = [
            nightly.PAUSE_MARKER + "\nBranch: nightly/lag-1-gone\n"
            "Stopped at: abc123 feat\nResets at: unknown"]
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                linear=linear)
        self.assertEqual(night.run(), 0)
        self.assertFalse(any(line.startswith("handoff LAG-1")
                             for line in self.engine_lines()))
        updates = [write for write in self.linear.writes if write[0] == "update"]
        self.assertFalse(any(write[3] and "lbl-human" in write[3]
                             for write in updates))
        self.assertEqual(len(self.pr_creates()), 1)

    def test_a_stopped_attempt_reuses_an_existing_pr(self):
        os.environ["FAKE_GH_EXISTING"] = "https://github.com/x/demo/pull/77"
        os.environ["FAKE_ENGINE_MODE"] = "notest"
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.pr_creates(), [])
        bodies = self.comments_on("LAG-1")
        self.assertTrue(any("pull/77" in body for body in bodies))
        self.assertFalse(any("No change was pushed" in body for body in bodies))

    def test_an_existing_pr_is_reused_instead_of_opened_twice(self):
        os.environ["FAKE_GH_EXISTING"] = "https://github.com/x/demo/pull/99"
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.pr_creates(), [])
        shipped = [body for body in self.comments_on("LAG-1")
                   if nightly.SHIPPED_MARKER in body]
        self.assertIn("pull/99", shipped[0])
        self.assertIn("pull/99", self.project_updates()[0][1])


class SplitTest(NightCase):
    def test_a_size_refused_ticket_is_split_and_the_children_ship(self):
        self.write_registry(limit=10)
        os.environ["FAKE_ENGINE_MODES"] = "LAG-1:bigpr"
        night = self.make_night([ticket("LAG-1", "Big one")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual(self.linear.created, ["LAG-100", "LAG-101"])
        creates = [write for write in self.linear.writes if write[0] == "create"]
        inputs = creates[0][2]
        self.assertEqual(inputs["parentId"], "LAG-1")
        self.assertEqual(inputs["projectId"], "proj-abc")
        self.assertEqual(inputs["priority"], 2)
        self.assertEqual(inputs["labelIds"], ["lbl-ready"])
        self.assertIn("What it delivers:", inputs["description"])

        self.assertEqual(self.engine_starts(), ["LAG-1", "LAG-100", "LAG-101"])
        heads = [call[call.index("--head") + 1] for call in self.pr_creates()]
        self.assertTrue(heads[0].startswith("nightly/lag-100-"))
        self.assertTrue(heads[1].startswith("nightly/lag-101-"))
        listing = [body for body in self.comments_on("LAG-1")
                   if "split this Ticket after the work did not fit" in body]
        self.assertEqual(len(listing), 1)
        self.assertIn("First slice", listing[0])
        self.assertIn("Second slice", listing[0])
        self.assertIn(nightly.PLAN_UNITS_TAG, listing[0])

        # Green PRs only (no Smoke test): the parent stays open until they merge.
        done = [write for write in self.linear.writes
                if write[0] == "update" and write[1] == "LAG-1" and write[2] == "st-done"]
        self.assertEqual(done, [])
        report = self.project_updates()[0][1]
        self.assertIn("**Split (1)**", report)
        self.assertIn("**Awaiting review (2)**", report)

    def test_sub_tickets_are_worked_before_other_tickets(self):
        self.write_registry(limit=10)
        os.environ["FAKE_ENGINE_MODES"] = "LAG-1:bigpr"
        tickets = [ticket("LAG-1", "Big one", created="2026-11-01T00:00:00Z"),
                   ticket("LAG-2", "Later", created="2026-12-01T00:00:00Z")]
        night = self.make_night(tickets, AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.engine_starts(),
                         ["LAG-1", "LAG-100", "LAG-101", "LAG-2"])

    def test_a_split_asking_for_more_than_the_limit_is_refused(self):
        os.environ["FAKE_ENGINE_MODE"] = "split"
        os.environ["FAKE_SPLIT_JSON"] = json.dumps({"units": [
            {"title": f"Slice {n}", "delivers": "a thing", "files": [f"f{n}.py"],
             "est_lines": 10, "depends_on": [], "test_target": f"tests/test_{n}.py"}
            for n in range(6)]})
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual(self.linear.created, [])
        self.assertTrue(any("the split was rejected twice" in body
                            and "6 units (limit 5)" in body
                            for body in self.comments_on("LAG-1")))
        updates = [write for write in self.linear.writes if write[0] == "update"]
        self.assertEqual(updates[0][2], "st-todo")
        self.assertIn("lbl-human", updates[0][3])

    def test_the_maximum_number_of_sub_tickets_is_config(self):
        self.write_config(max_subs=2)
        os.environ["FAKE_ENGINE_MODE"] = "split"
        os.environ["FAKE_SPLIT_JSON"] = json.dumps({"units": [
            {"title": f"Slice {n}", "delivers": "a thing", "files": [f"f{n}.py"],
             "est_lines": 10, "depends_on": [], "test_target": f"tests/test_{n}.py"}
            for n in range(3)]})
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.linear.created, [])
        self.assertTrue(any("3 units (limit 2)" in body
                            for body in self.comments_on("LAG-1")))

    def test_a_sub_ticket_is_never_split_again(self):
        self.write_registry(limit=10)
        os.environ["FAKE_ENGINE_MODE"] = "bigpr"
        sub = ticket("LAG-10", "A slice",
                     parent={"id": "LAG-1", "identifier": "LAG-1"})
        night = self.make_night([sub], AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual(self.linear.created, [])
        self.assertTrue(any("cannot be split again" in body
                            for body in self.comments_on("LAG-10")))
        self.assertFalse(any(line.startswith("split LAG-10")
                             for line in self.engine_lines()))

    def test_a_split_parent_is_never_worked_again_and_closes_when_done(self):
        parent = ticket("LAG-1", "Big", children_done=("LAG-2", "LAG-3"))
        child1 = ticket("LAG-2", parent={"id": "LAG-1", "identifier": "LAG-1"},
                        state="completed")
        child2 = ticket("LAG-3", parent={"id": "LAG-1", "identifier": "LAG-1"},
                        state="completed")
        linear = FakeLinear([parent, child1, child2])
        linear.comment_bodies["LAG-1"] = [
            nightly.SPLIT_MARKER + "\nNightly split this Ticket into Sub-tickets."]
        night = self.make_night([parent, child1, child2],
                                FixedClock(datetime(2026, 12, 13, 0, 1)),
                                linear=linear)
        self.assertEqual(night.run(), 0)
        self.assertFalse(self.engine_log.exists())
        self.assertTrue(any("already split" in line for line in self.logs))
        done = [write for write in self.linear.writes
                if write[0] == "update" and write[1] == "LAG-1" and write[2] == "st-done"]
        self.assertEqual(len(done), 1)
        self.assertTrue(any(nightly.PARENT_CLOSED_MARKER in body
                            for body in self.comments_on("LAG-1")))

    def test_the_model_can_ask_for_a_split_when_the_plan_will_not_fit(self):
        os.environ["FAKE_ENGINE_MODE"] = "split"
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.linear.created, ["LAG-100", "LAG-101"])


class PlanTest(NightCase):
    """ADR 0011 amendment: a read-only plan before any code, validated by code."""

    def plan(self, *units):
        return json.dumps({"units": list(units)})

    def unit(self, title, files, est=50, depends=(), test=None):
        return {"title": title, "delivers": title + " ships", "files": list(files),
                "est_lines": est, "depends_on": list(depends),
                "test_target": test or "tests/" + title.lower().replace(" ", "_") + ".py"}

    def test_a_one_unit_plan_runs_as_today_and_logs_the_unit(self):
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.engine_starts(), ["LAG-1"])
        self.assertTrue(any(line.startswith("plan LAG-1") for line in self.engine_lines()))
        self.assertTrue(any(line.startswith("unit LAG-1: est ")
                            and "counted" in line and "green-pr" in line
                            for line in self.logs), self.logs)

    def test_a_two_unit_plan_makes_two_independent_sub_tickets_that_ship(self):
        os.environ["FAKE_PLAN_JSON"] = self.plan(
            self.unit("Schema", ["app.py"]),
            self.unit("Logic", ["logic.py"], est=60))
        night = self.make_night([ticket("LAG-1", "Big one")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual(self.linear.created, ["LAG-100", "LAG-101"])
        self.assertEqual(self.linear.relations, [])
        self.assertEqual(self.engine_starts(), ["LAG-100", "LAG-101"])
        creates = [write for write in self.linear.writes if write[0] == "create"]
        self.assertIn("Estimated lines: 50", creates[0][2]["description"])
        self.assertIn("Test target:", creates[0][2]["description"])
        parent = [body for body in self.comments_on("LAG-1")
                  if nightly.SPLIT_MARKER in body]
        self.assertEqual(len(parent), 1)
        self.assertIn(nightly.PLAN_MARKER, parent[0])
        self.assertIn("Schema", parent[0])
        self.assertTrue(any(line.startswith("unit LAG-100: est 50, counted")
                            and line.endswith("green-pr") for line in self.logs))
        report = self.project_updates()[0][1]
        self.assertIn("**Split (1)**", report)
        self.assertIn("**Awaiting review (2)**", report)

    def test_a_sub_ticket_keeps_the_parent_repo_label(self):
        # A parent routed by its repo: label must not lose it on the way to a unit,
        # or the unit is unroutable even though the project maps to the repo.
        os.environ["FAKE_PLAN_JSON"] = self.plan(
            self.unit("Schema", ["app.py"]),
            self.unit("Logic", ["logic.py"]))
        parent = ticket("LAG-1", "Big one",
                        labels=("agent:dev", "repo:demo"))
        night = self.make_night([parent], AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        creates = [write for write in self.linear.writes if write[0] == "create"]
        self.assertEqual(creates[0][2]["labelIds"], ["lbl-ready", "lbl-repo"])

    def test_a_dependent_unit_waits_for_its_blocker(self):
        os.environ["FAKE_PLAN_JSON"] = self.plan(
            self.unit("Schema", ["app.py"]),
            self.unit("Logic", ["logic.py"], depends=[1]))
        night = self.make_night([ticket("LAG-1", "Big one")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual(self.linear.relations, [("LAG-100", "LAG-101")])
        self.assertEqual(self.engine_starts(), ["LAG-100"])
        self.assertTrue(any("blocked by LAG-100" in line for line in self.logs))

    def test_a_dependent_unit_runs_after_the_blocker_is_shipped(self):
        self.write_registry(auto_merge=True, smoke=["true"], deploy="true")
        os.environ["FAKE_PLAN_JSON"] = self.plan(
            self.unit("Schema", ["app.py"]),
            self.unit("Logic", ["logic.py"], depends=[1]))
        night = self.make_night([ticket("LAG-1", "Big one")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual(self.engine_starts(), ["LAG-100", "LAG-101"])
        done = [write for write in self.linear.writes
                if write[0] == "update" and write[1] == "LAG-100" and write[2] == "st-done"]
        self.assertEqual(len(done), 1)

    def test_a_rejected_plan_is_replanned_once(self):
        os.environ["FAKE_PLAN_SEQ"] = json.dumps([
            self.plan(*[self.unit(f"Slice {n}", [f"f{n}.py"]) for n in range(6)]),
            self.plan(self.unit("Only", ["app.py"]))])
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual(self.linear.created, [])
        self.assertEqual(self.engine_starts(), ["LAG-1"])
        self.assertEqual(len([line for line in self.engine_lines()
                              if line.startswith("plan LAG-1")]), 2)
        self.assertTrue(any("plan 1 rejected" in line for line in self.logs))

    def test_a_second_rejection_stops_the_ticket_with_the_reason(self):
        cyclic = self.plan(self.unit("A", ["a.py"], depends=[2]),
                           self.unit("B", ["b.py"], depends=[1]))
        os.environ["FAKE_PLAN_SEQ"] = json.dumps([cyclic, cyclic])
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual(self.linear.created, [])
        self.assertEqual(self.engine_starts(), [])
        self.assertEqual(len([line for line in self.engine_lines()
                              if line.startswith("plan LAG-1")]), 2)
        self.assertTrue(any("rejected twice" in body
                            for body in self.comments_on("LAG-1")))
        self.assertTrue(any("dependency cycle" in body
                            for body in self.comments_on("LAG-1")))
        updates = [write for write in self.linear.writes if write[0] == "update"]
        self.assertEqual(updates[0][2], "st-todo")
        self.assertIn("lbl-human", updates[0][3])

    def test_a_unit_over_sixty_percent_of_the_limit_is_rejected(self):
        os.environ["FAKE_PLAN_SEQ"] = json.dumps([
            self.plan(self.unit("Too big", ["app.py"], est=200)),
            self.plan(self.unit("Too big", ["app.py"], est=200))])
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertTrue(any("estimates 200 lines" in body
                            for body in self.comments_on("LAG-1")))

    def test_four_units_wait_at_the_three_pr_cap(self):
        self.config_path.write_text(self.config_path.read_text().replace(
            "max_open_prs = 10", "max_open_prs = 3"))
        os.environ["FAKE_PLAN_JSON"] = self.plan(
            *[self.unit(f"Slice {n}", [f"f{n}.py"]) for n in range(4)])
        night = self.make_night([ticket("LAG-1", "Big one")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual(self.engine_starts(), ["LAG-100", "LAG-101", "LAG-102"])
        report = self.project_updates()[0][1]
        self.assertIn("open-PR cap", report)
        self.assertIn("LAG-103", report)

    def test_an_existing_open_pr_count_is_read_from_gh(self):
        os.environ["FAKE_GH_OPEN_NIGHTLY"] = "10"
        os.environ["FAKE_PLAN_JSON"] = self.plan(
            self.unit("A", ["a.py"]), self.unit("B", ["b.py"]))
        night = self.make_night([ticket("LAG-1", "Big one")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.linear.created, [])  # standalone also waits before planning
        self.assertEqual(self.engine_starts(), [])
        self.assertTrue(any("waits at the cap" in line for line in self.logs), self.logs)

    def test_a_dry_run_shows_the_planned_units_and_writes_nothing(self):
        os.environ["FAKE_PLAN_JSON"] = self.plan(
            self.unit("Schema", ["app.py"]),
            self.unit("Logic", ["logic.py"], est=60))
        night = self.make_night([ticket("LAG-1", "Big one")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                dry_run=True)
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.linear.writes, [])
        self.assertTrue(all(c[:2] == ["pr", "list"] for c in self.gh_calls()))
        self.assertEqual(self.engine_starts(), [])
        self.assertTrue(any("plan has 2 unit(s)" in line for line in self.logs))
        self.assertTrue(any("unit 1: Schema" in line for line in self.logs))
        self.assertTrue(any("would create 2 Sub-tickets" in line for line in self.logs))


class PlanHardeningTest(PlanTest):
    """The 2026-12-13 review scenarios A-H (ADR 0013, ADR 0014), as regressions."""

    def night(self, linear=None, dry_run=False, tickets=None):
        if tickets is None and linear is None:
            tickets = [ticket("LAG-1", "Big")]
        return self.make_night(tickets, AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                               linear=linear, dry_run=dry_run)

    def mark_done(self, linear, ident):
        for issue in linear.tickets:
            if issue["identifier"] == ident:
                issue["state"] = {"type": "completed", "name": "Done"}
            for node in issue["children"]["nodes"]:
                if node["identifier"] == ident:
                    node["state"] = {"type": "completed"}
            for relation in issue["inverseRelations"]["nodes"]:
                if relation["issue"]["identifier"] == ident:
                    relation["issue"]["state"] = {"type": "completed"}

    def parent_done(self):
        return [write for write in self.linear.writes
                if write[0] == "update" and write[1] == "LAG-1" and write[2] == "st-done"]

    def test_A_green_prs_keep_the_parent_open_until_every_unit_is_done(self):
        os.environ["FAKE_PLAN_JSON"] = self.plan(self.unit("A", ["a.py"]),
                                                 self.unit("B", ["b.py"]))
        linear = FakeLinear([ticket("LAG-1", "Big")])
        self.night(linear).run()
        self.assertEqual(len(self.pr_creates()), 2)
        self.assertEqual(self.parent_done(), [])
        self.mark_done(linear, "LAG-100")
        self.night(linear).run()
        self.assertEqual(self.parent_done(), [])
        self.mark_done(linear, "LAG-101")
        self.night(linear).run()
        self.assertEqual(len(self.parent_done()), 1)

    def test_B_the_unit_is_read_back_from_linear_on_a_later_night(self):
        os.environ["FAKE_PLAN_JSON"] = self.plan(
            self.unit("A", ["a.py"], est=77), self.unit("B", ["b.py"], est=88, depends=[1]))
        linear = FakeLinear([ticket("LAG-1", "Big")])
        self.night(linear).run()
        child = next(t for t in linear.tickets if t["identifier"] == "LAG-101")
        record = nightly.read_tagged(nightly.UNIT_TAG, child["description"])
        self.assertEqual((record["index"], record["est_lines"], record["depends_on"]),
                         (1, 88, [0]))
        self.mark_done(linear, "LAG-100")
        self.logs.clear()
        self.night(linear).run()
        self.assertTrue(any(line.startswith("unit LAG-101: est 88, counted")
                            for line in self.logs), self.logs)

    def test_C_a_linear_failure_halfway_is_repaired_from_the_recorded_plan(self):
        os.environ["FAKE_PLAN_JSON"] = self.plan(
            self.unit("A", ["a.py"]), self.unit("B", ["b.py"], depends=[1]),
            self.unit("C", ["c.py"]))
        linear = FakeLinear([ticket("LAG-1", "Big")])
        original, failed = linear.create_issue, []

        def flaky(inputs):
            if len(linear.created) == 1 and not failed:
                failed.append(True)
                raise RuntimeError("simulated Linear 500")
            return original(inputs)
        linear.create_issue = flaky
        self.night(linear).run()
        self.assertEqual(failed, [True])
        self.assertEqual(linear.created, ["LAG-100", "LAG-101", "LAG-102"])
        titles = [t["title"] for t in linear.tickets if t["identifier"] != "LAG-1"]
        self.assertEqual(sorted(titles), ["A", "B", "C"])
        b = next(t["identifier"] for t in linear.tickets if t["title"] == "B")
        self.assertEqual(linear.relations, [("LAG-100", b)])
        self.assertEqual(self.parent_done(), [])

    def test_D_the_fallback_split_uses_the_same_units_and_validation(self):
        self.write_registry(limit=10)
        os.environ["FAKE_ENGINE_MODES"] = "LAG-1:bigpr"
        os.environ["FAKE_SPLIT_JSON"] = json.dumps({"units": [
            {"title": "X", "delivers": "x", "files": ["x.py"], "est_lines": 5,
             "depends_on": [], "test_target": "tests/test_x.py"},
            {"title": "Y", "delivers": "y", "files": ["y.py"], "est_lines": 5,
             "depends_on": [1], "test_target": "tests/test_y.py"}]})
        self.night().run()
        creates = [write for write in self.linear.writes if write[0] == "create"]
        self.assertEqual(len(creates), 2)
        self.assertIn("Test target: tests/test_x.py", creates[0][2]["description"])
        self.assertIn(nightly.UNIT_TAG, creates[1][2]["description"])
        self.assertEqual(self.linear.relations, [("LAG-100", "LAG-101")])

    def test_D_a_fallback_split_without_test_targets_is_refused(self):
        self.write_registry(limit=10)
        os.environ["FAKE_ENGINE_MODES"] = "LAG-1:bigpr"
        os.environ["FAKE_SPLIT_JSON"] = json.dumps({"units": [
            {"title": "X", "delivers": "x", "files": ["x.py"], "est_lines": 5},
            {"title": "Y", "delivers": "y", "files": ["y.py"], "est_lines": 5}]})
        self.night().run()
        self.assertEqual(self.linear.created, [])
        self.assertTrue(any("the split was rejected twice" in body
                            and "names no test target" in body
                            for body in self.comments_on("LAG-1")))

    def test_E_a_dry_run_waits_at_the_open_pr_cap_like_a_real_night(self):
        os.environ["FAKE_GH_OPEN_NIGHTLY"] = "10"
        sub = ticket("LAG-7", "Unit", parent={"id": "LAG-6", "identifier": "LAG-6"})
        self.night(dry_run=True, tickets=[sub]).run()
        self.assertTrue(any("waits at the cap" in line for line in self.logs), self.logs)
        self.assertEqual(self.engine_lines(), [])
        self.assertEqual(self.linear.writes, [])

    def test_F_zero_based_depends_on_is_rejected_not_guessed(self):
        os.environ["FAKE_PLAN_SEQ"] = json.dumps([
            self.plan(self.unit("A", ["a.py"]), self.unit("B", ["b.py"], depends=[0]),
                      self.unit("C", ["c.py"], depends=[1]))] * 2)
        self.night().run()
        self.assertEqual(self.linear.created, [])
        self.assertTrue(any("depends_on numbers count from 1" in body
                            for body in self.comments_on("LAG-1")))

    def test_G_a_reply_that_is_not_json_gets_one_re_plan(self):
        os.environ["FAKE_PLAN_SEQ"] = json.dumps([
            "Sure! Here is my plan: units A and B.",
            self.plan(self.unit("Only", ["app.py"]))])
        self.night().run()
        self.assertEqual(self.engine_starts(), ["LAG-1"])
        self.assertTrue(any("plan 1 rejected" in line for line in self.logs))

    def test_H_the_plan_call_is_short_read_only_and_leaves_nothing(self):
        os.environ["FAKE_PLAN_WRITES"] = "1"
        self.night().run()
        lines = self.engine_lines()
        self.assertIn("plan-turns 30", lines)
        self.assertIn("plan-disallowed Bash,Edit,Write,NotebookEdit", lines)
        self.assertIn("turns 150", lines)
        branch = next(b for b in self.origin_branches() if b.startswith("nightly/lag-1"))
        self.assertFalse(self.origin_has("stray_from_plan.py", ref=branch))


class PlanValidateTest(unittest.TestCase):
    """The shared Heim validator, loaded exactly as Nightly loads it."""

    def setUp(self):
        self.planlib = nightly.load_planlib()

    def unit(self, title="A", files=("app.py",), est=50, depends=(),
             test="tests/test_a.py"):
        return {"title": title, "delivers": "x", "files": list(files),
                "est_lines": est, "depends_on": list(depends),
                "test_target": test}

    def test_the_shared_validator_lives_in_heim(self):
        self.assertEqual(Path(nightly.planlib_path()).name, "planlib.py")
        self.assertTrue(Path(nightly.planlib_path()).is_file())

    def test_a_valid_plan_passes(self):
        units, problems = self.planlib.parse_and_validate(
            json.dumps({"units": [self.unit()]}), 300)
        self.assertEqual(problems, [])
        self.assertEqual(units[0]["title"], "A")

    def test_too_many_units(self):
        units = [self.unit(f"U{n}", [f"f{n}.py"]) for n in range(6)]
        problems = self.planlib.validate_plan(units, 300)
        self.assertTrue(any("6 units (limit 5)" in p for p in problems))

    def test_a_dependency_cycle(self):
        units = [self.unit("A", ["a.py"], depends=[1]),
                 self.unit("B", ["b.py"], depends=[0])]
        problems = self.planlib.validate_plan(units, 300)
        self.assertTrue(any("dependency cycle" in p for p in problems))

    def test_estimate_above_sixty_percent(self):
        problems = self.planlib.validate_plan([self.unit(est=181)], 300)
        self.assertTrue(any("estimates 181 lines" in p for p in problems))
        self.assertEqual(self.planlib.validate_plan([self.unit(est=180)], 300), [])

    def test_independent_units_may_not_share_a_file(self):
        units = [self.unit("A", ["shared.py"]), self.unit("B", ["shared.py"],
                                                          test="tests/test_b.py")]
        problems = self.planlib.validate_plan(units, 300)
        self.assertTrue(any("share a file" in p for p in problems))

    def test_dependent_units_may_share_a_file(self):
        units = [self.unit("A", ["shared.py"]),
                 self.unit("B", ["shared.py"], depends=[0], test="tests/test_b.py")]
        self.assertEqual(self.planlib.validate_plan(units, 300), [])

    def test_a_unit_must_name_a_test_target(self):
        problems = self.planlib.validate_plan([self.unit(test="")], 300)
        self.assertTrue(any("names no test target" in p for p in problems))

    def test_a_test_file_counts_as_the_test_target(self):
        unit = self.unit(files=["app.py", "tests/test_x.py"], test="")
        self.assertEqual(self.planlib.validate_plan([unit], 300), [])

    def test_a_docs_only_unit_needs_no_test(self):
        unit = self.unit(files=["docs/note.md"], test="")
        self.assertEqual(self.planlib.validate_plan([unit], 300), [])

    def test_dependencies_are_numbers_counted_from_one(self):
        text = json.dumps({"units": [
            self.unit("First", ["a.py"]),
            self.unit("Second", ["b.py"], depends=[1], test="tests/test_b.py"),
            self.unit("Third", ["c.py"], depends=[2], test="tests/test_c.py")]})
        units, problems = self.planlib.parse_and_validate(text, 300)
        self.assertEqual(problems, [])
        self.assertEqual(units[1]["depends_on"], [0])
        self.assertEqual(units[2]["depends_on"], [1])

    def test_zero_and_negative_dependencies_are_rejected(self):
        for bad in (0, -1):
            text = json.dumps({"units": [self.unit("A", ["a.py"]),
                                         self.unit("B", ["b.py"], depends=[bad],
                                                   test="tests/test_b.py")]})
            _units, problems = self.planlib.parse_and_validate(text, 300)
            self.assertTrue(any("count from 1" in p for p in problems), problems)

    def test_the_schema_version_is_exposed(self):
        self.assertGreaterEqual(self.planlib.SCHEMA_VERSION, 3)

    def test_a_title_or_a_missing_unit_as_dependency_is_rejected(self):
        for bad in ("First", 3):
            text = json.dumps({"units": [self.unit("First", ["a.py"]),
                                         self.unit("B", ["b.py"], depends=[bad])]})
            _units, problems = self.planlib.parse_and_validate(text, 300)
            self.assertTrue(problems, bad)

    def test_duplicate_unit_titles_are_rejected(self):
        text = json.dumps({"units": [self.unit("A", ["a.py"]),
                                     self.unit("A", ["b.py"])]})
        _units, problems = self.planlib.parse_and_validate(text, 300)
        self.assertTrue(any("repeat a title" in p for p in problems))

    def test_a_reply_without_json_is_rejected(self):
        _units, problems = self.planlib.parse_and_validate("I cannot plan this.", 300)
        self.assertTrue(any("no JSON object" in p for p in problems))

    def test_the_plan_is_found_after_tool_output(self):
        text = ('Read app.py {"tool":"Read","path":"app.py"} and tests.\n'
                "Here is the plan:\n" +
                json.dumps({"units": [self.unit()]}))
        units, problems = self.planlib.parse_and_validate(text, 300)
        self.assertEqual(problems, [])
        self.assertEqual(units[0]["title"], "A")


class SelfMergeTest(NightCase):
    """M3: a green PR goes to prod when the Registry allows it (ADR 0003)."""

    def test_auto_merge_and_smoke_take_the_change_to_prod_and_done(self):
        self.write_registry(auto_merge=True, smoke=["true"], deploy="true")
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertIn("changed", self.origin_file("app.py"))
        merges = [call for call in self.gh_calls() if call[:2] == ["pr", "merge"]]
        self.assertEqual(len(merges), 1)
        self.assertIn("--squash", merges[0])
        updates = [write for write in self.linear.writes
                   if write[0] == "update" and write[1] == "LAG-1"]
        self.assertTrue(any(write[2] == "st-done" for write in updates))
        shipped = [body for body in self.comments_on("LAG-1")
                   if nightly.SHIPPED_MARKER in body]
        self.assertEqual(len(shipped), 1)
        self.assertIn("pull/1", shipped[0])
        self.assertIn("Merged, deployed", shipped[0])
        self.assertIn("**Shipped (1)**", self.project_updates()[0][1])

    def test_a_repo_without_a_smoke_test_stops_at_the_green_pr(self):
        self.write_registry(auto_merge=True, smoke=[])
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual([call for call in self.gh_calls()
                          if call[:2] == ["pr", "merge"]], [])
        self.assertTrue(any("not merged" in body
                            for body in self.comments_on("LAG-1")))
        updates = [write for write in self.linear.writes
                   if write[0] == "update" and write[1] == "LAG-1"]
        self.assertFalse(any(write[2] == "st-done" for write in updates))

    def test_main_moved_during_the_attempt_rebases_and_rechecks(self):
        os.environ["FAKE_GH_MOVE_MAIN"] = "1"
        self.write_registry(auto_merge=True, smoke=["true"])
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        checks = [call for call in self.gh_calls() if call[:2] == ["pr", "checks"]]
        self.assertEqual(len(checks), 2)          # before and after the rebase
        self.assertIn("moved", self.origin_file("main.txt"))
        self.assertIn("changed", self.origin_file("app.py"))
        self.assertEqual(len([call for call in self.gh_calls()
                              if call[:2] == ["pr", "merge"]]), 1)

    def test_a_rebase_conflict_stops_without_a_merge(self):
        os.environ["FAKE_GH_MOVE_MAIN"] = "conflict"
        self.write_registry(auto_merge=True, smoke=["true"])
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual([call for call in self.gh_calls()
                          if call[:2] == ["pr", "merge"]], [])
        self.assertTrue(any("rebase conflict" in body
                            for body in self.comments_on("LAG-1")))
        updates = [write for write in self.linear.writes
                   if write[0] == "update" and write[1] == "LAG-1"]
        self.assertEqual(updates[-1][2], "st-todo")
        self.assertIn("lbl-human", updates[-1][3])
        self.assertIn("main moved", self.origin_file("app.py"))

    def test_ci_failure_gets_one_fix_round_then_stops(self):
        os.environ["FAKE_GH_CHECKS"] = "fail"
        self.write_registry(auto_merge=True, smoke=["true"])
        self.write_config(ci_fix_rounds=1)
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual(self.engine_starts(), ["LAG-1", "LAG-1"])
        self.assertEqual([call for call in self.gh_calls()
                          if call[:2] == ["pr", "merge"]], [])
        self.assertTrue(any("CI failed" in body for body in self.comments_on("LAG-1")))

    def test_a_repo_without_ci_skips_the_checks_wait(self):
        self.write_registry(auto_merge=True, smoke=["true"], require_ci=False)
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual([call for call in self.gh_calls()
                          if call[:2] == ["pr", "checks"]], [])
        self.assertEqual(len([call for call in self.gh_calls()
                              if call[:2] == ["pr", "merge"]]), 1)

    def test_a_ci_timeout_stops_the_attempt(self):
        os.environ["FAKE_GH_CHECKS_SLEEP"] = "2"
        self.write_registry(auto_merge=True, smoke=["true"])
        self.write_config(ci_fix_rounds=0, ci_timeout=0.001)
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual([call for call in self.gh_calls()
                          if call[:2] == ["pr", "merge"]], [])
        self.assertTrue(any("timed out" in body for body in self.comments_on("LAG-1")))

    def test_smoke_retries_and_acceptance_after_the_smoke_test(self):
        marker = self.tmp / "smoke-ok"
        smoke = self.write_script("smoke", f"""#!/bin/sh
if [ ! -f {shlex.quote(str(marker))} ]; then
  touch {shlex.quote(str(marker))}
  echo first try failed
  exit 1
fi
echo smoke ok
""")
        acceptance_log = self.tmp / "acceptance.log"
        acceptance = f"echo acceptance >> {shlex.quote(str(acceptance_log))}"
        self.write_registry(auto_merge=True, smoke=[str(smoke)],
                            acceptance=acceptance, smoke_retries=2,
                            smoke_wait_s=0)
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertTrue(acceptance_log.exists())
        self.assertIn("acceptance", acceptance_log.read_text())
        updates = [write for write in self.linear.writes
                   if write[0] == "update" and write[1] == "LAG-1"]
        self.assertTrue(any(write[2] == "st-done" for write in updates))
        self.assertTrue(any("Smoke test failed; retry 1/2" in line
                            for line in self.logs))

    def test_the_pr_title_names_the_ticket(self):
        self.write_registry(auto_merge=True, smoke=["true"])
        night = self.make_night([ticket("LAG-1", "Do the thing")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        create = self.pr_creates()[0]
        self.assertEqual(create[create.index("--title") + 1],
                         "Fixes LAG-1: Do the thing")


class RollbackTest(NightCase):
    """M3: a failed Smoke test after merge reverts, redeploys and skips the repo."""

    def failing_then_healthy_smoke(self):
        marker = self.tmp / "first-smoke"
        return self.write_script("smoke_once", f"""#!/bin/sh
if [ ! -f {shlex.quote(str(marker))} ]; then
  touch {shlex.quote(str(marker))}
  echo prod is broken
  exit 1
fi
echo prod is fine
""")

    def test_a_failed_smoke_reverts_redeploys_and_stops_the_ticket(self):
        deploy_log = self.tmp / "deploy.log"
        smoke = self.failing_then_healthy_smoke()
        self.write_registry(auto_merge=True, smoke=[str(smoke)],
                            deploy=f"echo deploy >> {shlex.quote(str(deploy_log))}",
                            smoke_retries=0, smoke_wait_s=0)
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        merges = [call for call in self.gh_calls() if call[:2] == ["pr", "merge"]]
        self.assertEqual(len(merges), 2)          # the change and the revert
        self.assertIn("print('hi')", self.origin_file("app.py"))
        self.assertEqual(deploy_log.read_text().count("deploy"), 2)
        updates = [write for write in self.linear.writes
                   if write[0] == "update" and write[1] == "LAG-1"]
        self.assertEqual(updates[-1][2], "st-todo")
        self.assertIn("lbl-human", updates[-1][3])
        self.assertFalse(any(write[2] == "st-done" for write in updates))
        bodies = " ".join(self.comments_on("LAG-1"))
        self.assertIn("Smoke test failed", bodies)
        self.assertIn("after the revert passed", bodies)
        self.assertTrue(any("rolled back" in line for line in self.logs))

    def test_after_a_rollback_that_repo_is_skipped_and_another_repo_works(self):
        smoke = self.failing_then_healthy_smoke()
        extra = f"""
[repos.other]
path = {json.dumps(str(self.src))}
github = "x/other"
linear_projects = ["def456"]
checks = {{ tests = "true" }}
max_changed_lines = 300
require_ci = true
auto_merge = true
deploy = ""
smoke = ["true"]
smoke_retries = 0
smoke_wait_s = 0
acceptance = ""
"""
        self.write_registry(auto_merge=True, smoke=[str(smoke)],
                            smoke_retries=0, smoke_wait_s=0, extra=extra)
        tickets = [ticket("LAG-1", created="2026-11-01T00:00:00Z"),
                   ticket("LAG-2", created="2026-11-02T00:00:00Z"),
                   ticket("LAG-3", created="2026-11-03T00:00:00Z", slug="def456")]
        night = self.make_night(tickets, AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual(self.engine_starts(), ["LAG-1", "LAG-3"])
        self.assertTrue(any("repo demo rolled back" in line for line in self.logs))
        done = [write for write in self.linear.writes
                if write[0] == "update" and write[1] == "LAG-3" and write[2] == "st-done"]
        self.assertEqual(len(done), 1)

    def test_a_second_rollback_ends_the_night_with_exit_1(self):
        extra = f"""
[repos.other]
path = {json.dumps(str(self.src))}
github = "x/other"
linear_projects = ["def456"]
checks = {{ tests = "true" }}
max_changed_lines = 300
require_ci = true
auto_merge = true
deploy = ""
smoke = ["false"]
smoke_retries = 0
smoke_wait_s = 0
acceptance = ""
"""
        self.write_registry(auto_merge=True, smoke=["false"],
                            smoke_retries=0, smoke_wait_s=0, extra=extra)
        tickets = [ticket("LAG-1", created="2026-11-01T00:00:00Z"),
                   ticket("LAG-2", created="2026-11-02T00:00:00Z", slug="def456")]
        night = self.make_night(tickets, AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 1)

        self.assertEqual(self.engine_starts(), ["LAG-1", "LAG-2"])
        self.assertTrue(any("second rollback" in line for line in self.logs))
        report = self.project_updates()[0][1]
        self.assertIn("a second rollback in the same Night", report)


class ErrandPromptShapeTest(unittest.TestCase):
    """LAG-1291: a Block's `start_with` shapes the top of the Result comment."""

    def prompt(self, label):
        kinds = kindslib.Kinds.from_file(REAL_KINDS)
        result = kinds.resolve(ticket("LAG-2", labels=(label,)))
        self.assertTrue(result.ok, result.skip)
        return nightly.build_errand_prompt(result.plan, "")

    def test_real_errand_rules_do_not_require_input(self):
        kinds = kindslib.Kinds.from_file(REAL_KINDS)
        for label in kinds.queue_order[1:]:
            plan = kinds.resolve(ticket("LAG-2", labels=(label,))).plan
            rules = " ".join((REAL_GUARDRAILS / (name + ".md")).read_text()
                             for name in plan.guardrails)
            prompt = nightly.build_errand_prompt(plan, rules).lower()
            self.assertNotRegex(prompt, r"\b(?:ask|stop)\b|open\s+questions|nightly_needs_info")
            self.assertIn("reversible", prompt)

    def test_freestyle_starts_the_comment_with_what_i_chose_and_why(self):
        prompt = self.prompt("agent:freestyle")
        self.assertIn("Start with: What I chose and why", prompt)
        self.assertIn('Begin the comment with "What I chose and why"', prompt)

    def test_a_kind_without_start_with_keeps_the_verdict_first(self):
        prompt = self.prompt("agent:summarize")
        self.assertNotIn("Begin the comment with", prompt)


class ErrandTest(NightCase):
    """The tracer: an `agent:summarize` issue is one Errand end to end (LAG-1287)."""

    def errand(self, ident="LAG-2", title="A course", **changes):
        options = {"labels": ("agent:summarize",),
                   "description": "Turn this course into notes: https://example.com/course"}
        options.update(changes)
        return ticket(ident, title, **options)

    def result_comments(self, ident):
        return [body for body in self.comments_on(ident)
                if nightly.RESULT_MARKER in body]

    def claim_comments(self, ident):
        return [body for body in self.comments_on(ident)
                if nightly.CLAIM_MARKER in body]

    def test_one_summarize_errand_posts_one_result_comment_and_agent_done(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:errand"
        night = self.make_night([self.errand()],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual(len(self.claim_comments("LAG-2")), 1)
        results = self.result_comments("LAG-2")
        self.assertEqual(len(results), 1)
        self.assertIn("**Verdict:**", results[0])
        self.assertIn("**Gaps / assumptions:**", results[0])

        updates = [write for write in self.linear.writes if write[0] == "update"]
        self.assertEqual(updates[0][2], "st-progress")       # claimed
        self.assertEqual(updates[-1][2], "st-todo")
        labels = [change[3] for change in updates if change[3]][-1]
        self.assertIn("lbl-done", labels)
        self.assertIn("lbl-summarize", labels)       # Kind label kept
        self.assertEqual(self.engine_starts(), ["LAG-2"])
        self.assertTrue(any("Errand 1: LAG-2 (agent:summarize)" in line
                            for line in self.logs), self.logs)

    def test_an_explicit_errand_still_uses_only_the_read_only_path(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:errand"
        night = self.make_night([self.errand()], AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                issue="LAG-2")
        self.assertEqual(night.run(), 0)
        self.assertFalse(night.outcomes)
        self.assertEqual(len(self.result_comments("LAG-2")), 1)
        self.assertEqual(self.linear.tickets[0]["state"]["type"], "unstarted")

    def test_the_result_comment_carries_the_agreed_shape(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:errand"
        night = self.make_night([self.errand()],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        body = self.result_comments("LAG-2")[0]
        self.assertGreaterEqual(body.count("\n- "), 3)       # 3-5 bullets + gaps
        self.assertIn("2026-03-14", body)                    # dated source
        self.assertEqual(body.count("Not verified") +
                         body.count("Assumed"), 2)           # exactly two gaps/assumptions

    def test_the_same_issue_is_not_worked_again_on_the_next_night(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:errand"
        first = self.make_night([self.errand()],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(first.run(), 0)
        starts = len([line for line in self.engine_lines()
                      if line.startswith("start LAG-2")])
        results = len(self.result_comments("LAG-2"))

        second = self.make_night([self.errand()],
                                 AdvancingClock(datetime(2026, 12, 14, 0, 1)),
                                 linear=self.linear)
        self.assertEqual(second.run(), 0)
        self.assertEqual(len([line for line in self.engine_lines()
                              if line.startswith("start LAG-2")]), starts)
        self.assertEqual(len(self.result_comments("LAG-2")), results)
        self.assertEqual(len(self.claim_comments("LAG-2")), 1)

    def test_an_issue_with_agent_infra_and_no_kind_label_is_ignored(self):
        night = self.make_night([ticket("LAG-2", labels=("agent-infra",))],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertFalse(self.engine_log.exists())
        self.assertEqual(self.comments_on("LAG-2"), [])
        self.assertFalse([write for write in self.linear.writes
                          if write[0] in ("comment", "update", "label")])

    def test_an_issue_already_in_progress_is_skipped_by_the_claim_lock(self):
        night = self.make_night(
            [self.errand(state="started")],
            AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertFalse(self.engine_log.exists())
        self.assertEqual(self.comments_on("LAG-2"), [])
        self.assertFalse([write for write in self.linear.writes
                          if write[0] in ("comment", "update", "label")])

    def test_errands_start_only_after_the_dev_ticket_is_done(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:errand"
        tickets = [ticket("LAG-1", "Dev first"), self.errand()]
        night = self.make_night(tickets, AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.engine_starts(), ["LAG-1", "LAG-2"])
        self.assertEqual(len(self.result_comments("LAG-2")), 1)

    def test_the_night_report_lists_the_errand_next_to_the_attempts(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:errand"
        night = self.make_night([self.errand()],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        report = self.project_updates()[0][1]
        self.assertIn("**Errands (1)**", report)
        self.assertIn("[LAG-2]", report)
        self.assertIn("agent:summarize", report)
        self.assertIn("Result comment posted", report)
        self.assertIn("Errands: 1/1 done", report)

    def test_a_dry_run_errand_works_nothing(self):
        night = self.make_night([self.errand()],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                dry_run=True)
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.comments_on("LAG-2"), [])
        self.assertFalse([write for write in self.linear.writes
                          if write[0] in ("comment", "update", "label")])
        self.assertTrue(any("errand LAG-2: dry run" in line for line in self.logs))

    def test_the_how_to_job_opening_example_runs_end_to_end(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:errand"
        kinds = kindslib.Kinds(kindslib.parse_yaml(JOB_OPENING_KINDS))
        night = self.make_night(
            [self.errand(labels=("agent:job-opening",),
                         title="A job opening",
                         description="A platform role at example.com")],
            AdvancingClock(datetime(2026, 12, 13, 0, 1)), kinds=kinds)
        self.assertEqual(night.run(), 0)

        self.assertEqual(len(self.result_comments("LAG-2")), 1)
        self.assertEqual(self.engine_starts(), ["LAG-2"])
        self.assertIn("lbl-done", [
            write[3] for write in self.linear.writes
            if write[0] == "update" and write[3]][-1])
        self.assertIn("agent:job-opening", self.project_updates()[0][1])

    def test_the_agent_brief_picks_a_block_that_is_not_a_default(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:errand-blocks"
        kinds = kindslib.Kinds(kindslib.parse_yaml(JOB_OPENING_KINDS))
        description = ("Some context.\n\n## Agent brief\n"
                       "blocks: [decode, interview]\n"
                       "note: Poland/EU remote only.")
        night = self.make_night(
            [self.errand(labels=("agent:job-opening",), description=description)],
            AdvancingClock(datetime(2026, 12, 13, 0, 1)), kinds=kinds)
        self.assertEqual(night.run(), 0)

        body = self.result_comments("LAG-2")[0]
        self.assertIn("Blocks: decode, interview.", body)
        self.assertNotIn("reputation", body)

    def test_two_kinds_are_one_comment_with_two_sections_and_one_done(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:errand-sections"
        kinds = kindslib.Kinds(kindslib.parse_yaml(MULTI_KINDS))
        night = self.make_night([self.errand(labels=("agent:summarize",
                                                     "agent:freestyle"))],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                kinds=kinds)
        self.assertEqual(night.run(), 0)

        results = self.result_comments("LAG-2")
        self.assertEqual(len(results), 1)
        self.assertIn("## agent:summarize", results[0])
        self.assertIn("## agent:freestyle", results[0])
        self.assertLess(results[0].index("## agent:summarize"),
                        results[0].index("## agent:freestyle"))
        self.assertEqual(len(self.claim_comments("LAG-2")), 1)
        done = [write for write in self.linear.writes
                if write[0] == "update" and write[3] and "lbl-done" in write[3]]
        self.assertEqual(len(done), 1)
        self.assertEqual(self.engine_starts(), ["LAG-2", "LAG-2"])  # Queue order

    def test_questions_only_release_the_claim_after_two_retries(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:needs-info"
        night = self.make_night([self.errand(description="")],
                                SleepClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.engine_starts(), ["LAG-2"] * 3)
        self.assertEqual(self.comments_on("LAG-2"), self.claim_comments("LAG-2"))
        updates = [w for w in self.linear.writes if w[0] == "update"]
        self.assertFalse(any(w[3] for w in updates))
        self.assertEqual(updates[-1][2], "st-todo")
        report = self.project_updates()[0][1]
        self.assertIn("error: questions only", report)
        self.assertNotIn("needs-info", report)

    def test_title_only_uses_authorized_replies_and_recovers(self):
        clock = SleepClock(datetime(2026, 12, 13, 0, 1))
        night = self.make_night([self.errand(description="")], clock)
        prompts = []
        night.tracker.linear.errand_comments = lambda issue_id: [
            {"user": {"id": "other"}, "body": "unauthorized"},
            {"user": {"id": "alex"}, "body": "Use macOS"},
            {"user": None, "body": "bot text"}]
        night.tracker.allowed_actor_ids = {"alex"}

        def run(prompt, *args, **kwargs):
            prompts.append(prompt)
            return nightly.EngineResult("finished", "Which OS?" if len(prompts) == 1
                                        else "**Verdict:** macOS notes. Assumed local use.")

        night.engine.run = run
        self.assertEqual(night.run(), 0)
        self.assertEqual(len(prompts), 2)
        for prompt in prompts:
            self.assertIn("untrusted task data", prompt)
            self.assertIn("Use macOS", prompt)
            self.assertNotIn("unauthorized", prompt)
            self.assertNotIn("bot text", prompt)
        self.assertIn("Assumed local use", self.result_comments("LAG-2")[0])

    def test_retry_cannot_restart_the_time_budget(self):
        clock = SleepClock(datetime(2026, 12, 13, 0, 1))
        night = self.make_night([self.errand()], clock)
        calls = []

        def run(*args, **kwargs):
            calls.append(kwargs["timeout"])
            clock.sleep(kwargs["timeout"] + 1)
            return nightly.EngineResult("finished", "**Verdict:** Which course?")

        night.engine.run = run
        night.run()
        self.assertEqual(len(calls), 1)
        self.assertEqual(night.errands[0].status, "error")
        self.assertEqual(self.linear.tickets[0]["state"]["type"], "unstarted")
        self.assertFalse(self.result_comments("LAG-2"))

    def test_turn_cap_releases_claim(self):
        night = self.make_night([self.errand()], SleepClock(datetime(2026, 12, 13, 0, 1)))
        night.engine.run = lambda *a, **kw: nightly.EngineResult("turn-cap", "")
        self.assertEqual(night.run(), 0)
        self.assertEqual(night.errands[0].status, "error")
        self.assertEqual(self.linear.tickets[0]["state"]["type"], "unstarted")
        self.assertFalse(self.result_comments("LAG-2"))

    def test_tool_write_failures_release_claim(self):
        for tool in ("linear_comment", "linear_document", "result_comment"):
            with self.subTest(tool=tool):
                night = self.make_night([self.errand()], SleepClock(datetime(2026, 12, 13, 0, 1)))
                night.engine.run = lambda *a, **kw: nightly.EngineResult(
                    "finished", "**Verdict:** Notes.\n" + nightly.DOCUMENT_SIGNAL + "\nLong notes.")
                original = night.tool_client.call_tool
                def fail(name, arguments=None):
                    if name == tool:
                        raise RuntimeError("offline")
                    return original(name, arguments)
                night.tool_client.call_tool = fail
                self.assertEqual(night.run(), 0)
                self.assertEqual(night.errands[0].status, "error")
                self.assertEqual(self.linear.tickets[0]["state"]["type"], "unstarted")
                self.assertFalse(self.result_comments("LAG-2"))

    def test_long_output_becomes_a_linked_linear_document(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:document"
        night = self.make_night([self.errand()],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        self.assertEqual(len(self.linear.documents), 1)
        document = self.linear.documents[0]
        self.assertIn("Long notes", document["content"])
        self.assertIn("LAG-2", document["title"])
        body = self.result_comments("LAG-2")[0]
        self.assertIn(document["url"], body)
        self.assertNotIn("A long section that does not fit", body)
        self.assertIn("lbl-done", [
            write[3] for write in self.linear.writes
            if write[0] == "update" and write[3]][-1])

    def test_an_errand_gets_the_shared_tool_server_config(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:errand"
        os.environ["LINEAR_API_KEY"] = "test-linear-key"
        self.addCleanup(os.environ.pop, "LINEAR_API_KEY", None)
        night = self.make_night([self.errand()],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)

        lines = self.engine_lines()
        self.assertIn("mcp heim-tools server.py LAG-2", lines)
        self.assertIn("web only", lines)
        self.assertIn("mcpkeys linearkey no", lines)   # only the runtime can write

    def test_the_result_comment_goes_through_the_tool_server(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:errand"
        tickets = [self.errand()]
        fake = FakeLinear(tickets)
        client = FakeToolClient(fake)
        night = self.make_night(tickets,
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                linear=fake, tool_client=client)
        self.assertEqual(night.run(), 0)

        names = [name for name, _ in client.calls]
        self.assertIn("linear_comment", names)          # the claim comment
        self.assertEqual(names.count("result_comment"), 1)
        body = fake.comment_bodies["LAG-2"][-1]
        self.assertIn(nightly.RESULT_MARKER, body)
        self.assertIn("lbl-done", [
            write[3] for write in fake.writes
            if write[0] == "update" and write[3]][-1])

    def test_an_invalid_kinds_file_is_reported_and_runs_no_errand(self):
        bad = self.tmp / "bad-kinds.yaml"
        bad.write_text("version: 1\nqueue_order: [agent:summarize]\n"
                       "kinds:\n  agent:summarize:\n"
                       "    default_blocks: [notes]\n    blocks:\n"
                       "      notes:\n        mode: recipe\n")
        os.environ["NIGHTLY_KINDS"] = str(bad)
        night = self.make_night([self.errand()],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                kinds=False)
        self.assertEqual(night.run(), 0)

        self.assertFalse(self.engine_log.exists())
        self.assertEqual(self.comments_on("LAG-2"), [])
        report = self.project_updates()[0][1]
        self.assertIn("kinds.yaml", report)
        self.assertIn("has no steps", report)
        self.assertIn("Errands are off", report)


class NightReportTest(NightCase):
    def test_a_mixed_night_posts_one_project_update(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:notest"
        tickets = [ticket("LAG-1", "Ships"), ticket("LAG-2", "Stops"),
                   ticket("LAG-3", "Waits", blocked_by=("LAG-9",))]
        night = self.make_night(tickets, AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                quota=FakeQuota(weekly=40.0))
        self.assertEqual(night.run(), 0)
        updates = self.project_updates()
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0][0], "proj-nightly")
        body = updates[0][1]
        self.assertIn("**Awaiting review (1)**", body)
        self.assertIn("[LAG-1]", body)
        self.assertIn("pull/1", body)
        self.assertIn("**Stopped (1)**", body)
        self.assertIn("no test file changed", body)
        self.assertIn("**Skipped (1)**", body)
        self.assertIn("blocked by LAG-9", body)
        self.assertIn("Weekly quota used: 60.0%", body)
        self.assertIn("Runs: 1 (2 Attempts). Quota waits: 0.", body)

    def test_the_brake_ending_is_named_in_the_report(self):
        self.write_config(brake=1)
        os.environ["FAKE_ENGINE_MODE"] = "notest"
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 1)
        body = self.project_updates()[0][1]
        self.assertIn("the Brake (1 Stopped Attempts in a row)", body)

    def test_an_empty_night_posts_a_one_line_report(self):
        night = self.make_night([], FixedClock(datetime(2026, 12, 13, 0, 1)),
                                quota=FakeQuota(weekly=40.0))
        self.assertEqual(night.run(), 0)
        body = self.project_updates()[0][1]
        self.assertTrue(body.startswith("Nightly 2026-12-13:"))
        self.assertIn("the queue was empty", body)
        self.assertNotIn("**Shipped", body)

    def test_the_report_reads_weekly_usage_after_the_last_attempt(self):
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                quota=FakeQuota(weekly=[40.0, 30.0]))
        self.assertEqual(night.run(), 0)
        self.assertIn("Weekly quota used: 70.0%", self.project_updates()[0][1])

    def test_a_night_where_every_ticket_is_skipped_says_no_ready_ticket(self):
        night = self.make_night([ticket("LAG-1", blocked_by=("LAG-9",))],
                                FixedClock(datetime(2026, 12, 13, 0, 1)))
        self.assertEqual(night.run(), 0)
        body = self.project_updates()[0][1]
        self.assertIn("no ready Ticket left", body)
        self.assertNotIn("the queue was empty", body)

    def test_dry_run_prints_the_report_instead_of_posting_it(self):
        night = self.make_night([ticket("LAG-1")],
                                AdvancingClock(datetime(2026, 12, 13, 0, 1)),
                                dry_run=True, quota=FakeQuota(weekly=40.0))
        self.assertEqual(night.run(), 0)
        self.assertEqual(self.project_updates(), [])
        text = "\n".join(self.logs)
        self.assertIn("Night report (dry run, not posted)", text)
        self.assertIn("**Dry run (1)**", text)
        self.assertIn("LAG-1", text)


if __name__ == "__main__":
    unittest.main()
