#!/usr/bin/env python3
"""Nightly v2 (M2) - work ready Linear Tickets overnight, one at a time, to a green PR.

Flow:
  bin/start.sh -> one Rex session `nightly-MMDD` -> this supervisor
  -> before every Attempt asks Linear for the best ready Ticket (no local queue)
  -> ranks by Tier, then Linear priority, then age
  -> routes it through the shared Registry (Heim/agents/repos.toml)
  -> makes a fresh Work copy from origin/main on a new branch
  -> runs Claude Code headless on Ollama with shared Guides and a deny list
  -> Gates: commits, per-commit size, protected paths, PR size, a test change
  -> pushes the branch, opens a PR (draft when Stopped), waits for green CI
  -> Stopped writes `ready-for-human`, Todo and a comment; 3 in a row end the Night.

Standard library only (Python 3.11+ for tomllib).
Secrets: ~/.secrets/nightly.env - never in this folder.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import tomllib
import traceback
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "nightly.toml"
DEFAULT_ENV = Path("~/.secrets/nightly.env")
LINEAR_API = "https://api.linear.app/graphql"
SHELL = "/bin/zsh" if Path("/bin/zsh").exists() else "/bin/bash"
DEFAULT_PROTECTED = [".github/", ".env", ".secrets", ".venv/", "venv/", "node_modules/", ".git/"]
SECRET_KEYS = {"LINEAR_API_KEY", "NIGHTLY_ENV"}
OPEN_STATES = {"backlog", "unstarted"}       # Backlog or Todo only
DONE_STATES = {"completed", "canceled"}
CLOSED_PROJECT_STATES = {"completed", "canceled"}
REPO_LABEL = "repo:"
OFF_LIMITS = {"nightly", "familiar"}     # an agent never works on itself
DEFAULT_LAUNCH = "ollama launch claude --model {model} --yes -- --permission-mode bypassPermissions -p"
SOFT_COMMIT_LINES = 100                  # listed in the PR body
HARD_COMMIT_LINES = 200                  # Stops the Attempt
DEFAULT_MAX_LINES = 300                  # PR limit
REPO_MISSING_MARKER = "<!-- nightly:missing-repo -->"

LOCK_FILES = {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "npm-shrinkwrap.json",
              "go.sum", "cargo.lock", "uv.lock", "poetry.lock", "pipfile.lock",
              "composer.lock", "gemfile.lock", "bun.lockb", "deno.lock"}
EXCLUDED_DIRS = {"fixtures", "__fixtures__"}
TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs"}
TEST_FILE = re.compile(
    r"(^|/)(test_[^/]+\.py|[^/]+_test\.(py|go|rs)|[^/]+\.(test|spec)\.[cm]?[jt]sx?)$")
DOCS_DIRS = ("docs/", "doc/")
MARKDOWN_EXTS = (".md", ".mdx", ".markdown")
STACK_MARKERS = (("go.mod", "go"), ("package.json", "typescript"),
                 ("pyproject.toml", "python"), ("requirements.txt", "python"),
                 ("setup.py", "python"))

NIGHTLY_RULES = """## Nightly rules
- Write the failing test first when the repo has a test setup, then the code.
- Commit after every green step with a clear message.
- Keep every commit under 100 changed lines (lock files, fixtures and Markdown not counted).
- Never resolve a merge conflict. Stop and leave it to Nightly.
- Leave the work copy clean: every change committed.
- Never run git push or gh, and never fetch from the web. Nightly ships the branch itself.
- Never change a protected path. Gates check this outside your reach."""

_log_file = None


# ---------- errors and logging ----------

class SetupError(Exception):
    """A problem that stops the Night before any work: exit code 2."""


class AttemptError(Exception):
    """One Attempt could not proceed; the Night moves to the next Ticket."""


def log(message):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}"
    print(line, flush=True)
    if _log_file is not None:
        _log_file.write(line + "\n")
        _log_file.flush()


def clip(text, n=8000):
    text = str(text or "")
    return text if len(text) <= n else text[:n] + f"\n...[{len(text) - n} chars cut]..."


def open_log(log_dir, night_id):
    global _log_file
    path = Path(log_dir).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    _log_file = open(path / f"{night_id}.log", "a", encoding="utf-8")
    return _log_file


# ---------- config and secrets ----------

def load_config(path):
    p = Path(os.environ.get("NIGHTLY_CONFIG") or path).expanduser()
    if not p.is_file():
        raise SetupError(f"config not found: {p}")
    try:
        with p.open("rb") as fh:
            return tomllib.load(fh)
    except tomllib.TOMLDecodeError as e:
        raise SetupError(f"config is not valid TOML: {p}: {e}") from e


def load_env(path=None):
    p = Path(path or os.environ.get("NIGHTLY_ENV") or DEFAULT_ENV).expanduser()
    env = {}
    if p.is_file():
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def setting(env, name, default=""):
    return os.environ.get(name) or env.get(name) or default


def clean_env(extra=None):
    env = {k: v for k, v in os.environ.items() if k not in SECRET_KEYS}
    env.update(extra or {})
    return env


def local_host():
    try:
        out = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True,
                             text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    import socket
    return socket.gethostname().split(".")[0]


def default_registry_path():
    """Heim/agents/repos.toml when this clone sits at Heim/agents/nightly/nightly."""
    if len(HERE.parents) > 1:
        return str(HERE.parents[1] / "repos.toml")
    return "repos.toml"


# ---------- shell ----------

def run(args, cwd=None, timeout=120, extra_env=None):
    """Run one command; return (exit code, combined output). Never raises."""
    try:
        proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                              timeout=timeout, env=clean_env(extra_env))
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") + (e.stderr or "")
        return 124, f"timed out after {timeout}s\n{clip(out, 4000)}"
    except FileNotFoundError as e:
        return 127, str(e)


def git(args, cwd, timeout=120):
    return run(["git", *args], cwd, timeout=timeout)


def slug(text, n=40):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:n].strip("-")


# ---------- counted lines (ADR 0010) ----------

def is_markdown(path):
    return str(path).lower().endswith(MARKDOWN_EXTS)


def is_docs(path):
    p = str(path).removeprefix("./")
    return is_markdown(p) or p.startswith(DOCS_DIRS)


def is_lock_file(path):
    name = Path(str(path)).name.lower()
    return name in LOCK_FILES or name.endswith(".lock")


def is_excluded(path):
    """Lock files, fixtures and Markdown do not count toward commit or PR size."""
    parts = Path(str(path).removeprefix("./")).parts
    return (is_markdown(path) or is_lock_file(path)
            or any(part in EXCLUDED_DIRS for part in parts))


def is_test_file(path):
    p = str(path).removeprefix("./")
    if any(part in TEST_DIRS for part in Path(p).parts):
        return True
    return bool(TEST_FILE.search(p))


def numstat_path(line):
    """The path from one `git diff --numstat` line; renames keep the new side."""
    parts = line.split("\t")
    if len(parts) < 3:
        return ""
    path = parts[-1].strip()
    if " => " in path:
        path = path.split(" => ")[-1].strip("{} ")
    return path


def counted_lines(numstat_text):
    """Changed lines, leaving out lock files, fixtures and Markdown."""
    total = 0
    for line in numstat_text.splitlines():
        path = numstat_path(line)
        parts = line.split("\t")
        if not path or is_excluded(path) or len(parts) < 2:
            continue
        if parts[0].isdigit() and parts[1].isdigit():
            total += int(parts[0]) + int(parts[1])
    return total


def guides_dir_for(config):
    paths = config.get("paths") or {}
    default = HERE.parents[1] / "guides" if len(HERE.parents) > 1 else HERE / "guides"
    return Path(paths.get("guides") or default).expanduser()


def claude_settings_path_for(config):
    paths = config.get("paths") or {}
    return Path(os.environ.get("NIGHTLY_CLAUDE_SETTINGS") or paths.get(
        "claude_settings", "~/Library/Application Support/nightly/claude-settings.json")).expanduser()


# ---------- Registry ----------

class Registry:
    """The shared repo map. Nightly routes; it never edits or shows this to the model."""

    def __init__(self, path):
        p = Path(path).expanduser()
        if not p.is_file():
            raise SetupError(f"Registry not found: {p}")
        try:
            data = tomllib.loads(p.read_text())
        except tomllib.TOMLDecodeError as e:
            raise SetupError(f"Registry is not valid TOML: {p}: {e}") from e
        self.path = p
        self.repos = data.get("repos") or {}
        for entry in self.repos.values():
            entry["protected"] = list(dict.fromkeys(
                DEFAULT_PROTECTED + list(entry.get("protected") or [])))
            entry.setdefault("max_changed_lines", 300)

    def route(self, issue):
        """Return (repo name, entry, refusal). A label wins over the Linear project."""
        labels = label_names(issue)
        for label in labels:
            if not label.startswith(REPO_LABEL):
                continue
            name = label[len(REPO_LABEL):]
            if name in OFF_LIMITS:
                return None, None, f"{label} names an agent that never works on itself"
            if name not in self.repos:
                return None, None, f"{label} is not in the Registry"
            return name, self.repos[name], None
        slug_id = ((issue.get("project") or {}).get("slugId") or "")
        hits = [name for name, entry in self.repos.items()
                if slug_id and slug_id in (entry.get("linear_projects") or [])]
        if len(hits) == 1:
            return hits[0], self.repos[hits[0]], None
        if len(hits) > 1:
            return None, None, f"project {slug_id} maps to several repos: {', '.join(sorted(hits))}"
        return None, None, "no repo: label and the Linear project is not in the Registry"


# ---------- Linear and the Queue ----------

def label_names(issue):
    return {node.get("name") for node in ((issue.get("labels") or {}).get("nodes") or [])}


def state_type(issue):
    return ((issue.get("state") or {}).get("type") or "").lower()


class Linear:
    def __init__(self, api_key, api_url=LINEAR_API):
        self.api_key = api_key
        self.api_url = api_url

    def issues(self, team):
        query = """query($team: String!, $after: String) {
          team(id: $team) {
            issues(first: 50, after: $after,
                   filter: {state: {type: {in: ["backlog", "unstarted"]}}}) {
              pageInfo { hasNextPage endCursor }
              nodes {
                id identifier title description url priority createdAt
                state { type name }
                labels { nodes { id name } }
                project {
                  slugId name
                  status { type name }
                  initiatives(first: 20) { nodes { id name } }
                }
                delegate { id name }
                children(first: 20) { nodes { identifier state { type } } }
                inverseRelations(first: 20) {
                  nodes { type issue { identifier state { type } } }
                }
              }
            }
          }
        }"""
        nodes, after = [], None
        for _ in range(20):                 # at most 1,000 issues; complexity stays under Linear's cap
            body = json.dumps({"query": query,
                               "variables": {"team": team, "after": after}}).encode()
            data = self._post(body)
            issues = ((data.get("data") or {}).get("team") or {}).get("issues") or {}
            nodes.extend(issues.get("nodes") or [])
            page = issues.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                break
            after = page.get("endCursor")
        return nodes

    def _post(self, body):
        request = urllib.request.Request(
            self.api_url, data=body,
            headers={"Authorization": self.api_key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                data = json.loads(response.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            raise SetupError(f"Linear API refused the queue query ({e.code}): {clip(detail, 400)}") from e
        except (urllib.error.URLError, OSError) as e:
            raise SetupError(f"Linear API is unreachable: {e}") from e
        if data.get("errors"):
            raise SetupError(f"Linear API error: {data['errors']}")
        return data

    def _query(self, query, variables):
        return self._post(json.dumps({"query": query, "variables": variables}).encode())

    def comments(self, issue_id):
        query = """query($id: String!) {
          issue(id: $id) { comments(first: 100) { nodes { body } } }
        }"""
        data = self._query(query, {"id": issue_id})
        nodes = (((data.get("data") or {}).get("issue") or {}).get("comments") or {}).get("nodes") or []
        return [node.get("body") or "" for node in nodes]

    def create_comment(self, issue_id, body):
        query = """mutation($input: CommentCreateInput!) {
          commentCreate(input: $input) { success }
        }"""
        data = self._query(query, {"input": {"issueId": issue_id, "body": body}})
        if not ((data.get("data") or {}).get("commentCreate") or {}).get("success"):
            raise SetupError("Linear refused the comment")

    def team_meta(self, team):
        """Label and state ids for one team, by name. Read once per Night."""
        query = """query($team: String!) {
          team(id: $team) {
            labels(first: 100) { nodes { id name } }
            states(first: 100) { nodes { id name } }
          }
        }"""
        data = self._query(query, {"team": team})
        team_data = (data.get("data") or {}).get("team") or {}
        labels = {node.get("name"): node.get("id") for node in
                  ((team_data.get("labels") or {}).get("nodes") or [])}
        states = {node.get("name"): node.get("id") for node in
                  ((team_data.get("states") or {}).get("nodes") or [])}
        return {"labels": labels, "states": states}

    def update_issue(self, issue_id, state_id=None, label_ids=None):
        inputs = {}
        if state_id:
            inputs["stateId"] = state_id
        if label_ids is not None:
            inputs["labelIds"] = label_ids
        if not inputs:
            return
        query = """mutation($id: String!, $input: IssueUpdateInput!) {
          issueUpdate(id: $id, input: $input) { success }
        }"""
        data = self._query(query, {"id": issue_id, "input": inputs})
        if not ((data.get("data") or {}).get("issueUpdate") or {}).get("success"):
            raise SetupError(f"Linear refused the update of {issue_id}")


@dataclass
class Ticket:
    issue: dict
    repo: str
    entry: dict
    tier: int = 4

    @property
    def identifier(self):
        return self.issue.get("identifier", "")

    @property
    def title(self):
        return self.issue.get("title", "")

    @property
    def description(self):
        return self.issue.get("description") or ""

    @property
    def priority(self):
        return self.issue.get("priority") or 0


class Queue:
    """Ask Linear, filter, route, rank. Pure ranking lives here; no local queue file."""

    def __init__(self, linear, registry, linear_cfg=None):
        self.linear = linear
        self.registry = registry
        self.cfg = linear_cfg or {}
        self.team = self.cfg.get("team", "LAG")
        self.ready = self.cfg.get("ready_label", "ready-for-agent")
        self.human = self.cfg.get("human_label", "ready-for-human")
        self.maintenance = self.cfg.get("maintenance_project", "Maintenance & Enablement")
        self.initiative = self.cfg.get("initiative", "Making")

    def tier(self, issue):
        """Tier from Linear, never a hard-coded project list (ADR 0001)."""
        project = issue.get("project") or {}
        name = (project.get("name") or "").strip()
        if name and name == self.maintenance:
            return 1
        initiatives = {node.get("name") for node in
                       ((project.get("initiatives") or {}).get("nodes") or [])}
        if self.initiative and self.initiative in initiatives:
            status = ((project.get("status") or {}).get("type") or "").lower()
            return 3 if status in CLOSED_PROJECT_STATES else 2
        return 4

    def collect(self, issue_filter=None):
        """Return (ranked Tickets, skipped (issue, reason, unroutable))."""
        issues = self.linear.issues(self.team)
        if issue_filter:
            issues = [i for i in issues if i.get("identifier") == issue_filter]
            if not issues:
                return [], [({"identifier": issue_filter},
                             "not found in Backlog or Todo", False)]
        ranked, skipped = [], []
        for issue in issues:
            reason = self.skip_reason(issue, issue_filter)
            if reason:
                skipped.append((issue, reason, False))
                continue
            repo, entry, refusal = self.registry.route(issue)
            if refusal:
                skipped.append((issue, refusal, True))
                continue
            ranked.append(Ticket(issue, repo, entry, self.tier(issue)))
        ranked.sort(key=lambda t: (t.tier, t.priority if t.priority else 5,
                                   t.issue.get("createdAt") or "", t.identifier))
        return ranked, skipped

    def skip_reason(self, issue, issue_filter=None):
        ident = issue.get("identifier", "")
        if issue_filter:
            return None       # --issue runs the Ticket by hand, filters bypassed
        if state_type(issue) not in OPEN_STATES:
            return f"state {state_type(issue) or 'unknown'} is not Backlog or Todo"
        labels = label_names(issue)
        if self.ready not in labels:
            return f"no {self.ready} label"
        if self.human in labels:
            return f"has {self.human}"
        if issue.get("delegate"):
            return "delegated to another agent"
        blockers = [node["issue"]["identifier"]
                    for node in ((issue.get("inverseRelations") or {}).get("nodes") or [])
                    if node.get("type") == "blocks"
                    and (node.get("issue") or {}).get("identifier")
                    and ((node["issue"].get("state") or {}).get("type") or "") not in DONE_STATES]
        if blockers:
            return "blocked by " + ", ".join(sorted(set(blockers)))
        children = [node["identifier"]
                    for node in ((issue.get("children") or {}).get("nodes") or [])
                    if (node.get("state") or {}).get("type") not in DONE_STATES]
        if children:
            return "open children " + ", ".join(sorted(set(children)))
        return None


def pick_only(queue, issue_filter=None, out=print):
    ranked, skipped = queue.collect(issue_filter or None)
    out(f"Queue ({len(ranked)}):")
    for number, ticket in enumerate(ranked, 1):
        priority = ticket.issue.get("priority") or "none"
        out(f"  {number}. {ticket.identifier}  Tier {ticket.tier}  {ticket.repo}  "
            f"priority {priority}  {ticket.title}")
    if not ranked:
        out("  (none)")
    out(f"Skipped ({len(skipped)}):")
    for issue, reason, _unroutable in skipped:
        out(f"  - {issue.get('identifier', '?')}: {reason}")
    if not skipped:
        out("  (none)")
    return 0


# ---------- Work copy ----------

@dataclass
class WorkCopy:
    src: Path
    path: Path
    branch: str
    base: str = "origin/main"


def branch_exists(src, branch):
    for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        if git(["rev-parse", "--verify", "--quiet", ref], src)[0] == 0:
            return True
    return False


def make_work_copy(ticket, work_root, clock=datetime.now):
    """A fresh worktree from origin/main on a new branch. One per Attempt."""
    src = Path(ticket.entry.get("path") or "").expanduser()
    if not (src / ".git").exists():
        raise AttemptError(f"repo {ticket.repo} is not a git checkout at {src}")
    code, out = git(["fetch", "origin"], src, timeout=180)
    if code != 0:
        raise AttemptError(f"git fetch failed in {src}: {clip(out, 500)}")
    code, out = git(["rev-parse", "--verify", "--quiet", "origin/main"], src)
    if code != 0:
        raise AttemptError(f"{ticket.repo} has no origin/main")
    base_branch = f"nightly/{ticket.identifier.lower()}-{slug(ticket.title)}".rstrip("-")
    branch, number = base_branch, 2
    while branch_exists(src, branch):
        branch = f"{base_branch}-{number}"
        number += 1
    root = Path(work_root).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    stamp = clock().strftime("%Y%m%d-%H%M%S")
    dest = root / f"{ticket.identifier.lower()}-{stamp}-{os.getpid()}"
    n = 2
    while dest.exists():
        dest = root / f"{ticket.identifier.lower()}-{stamp}-{os.getpid()}-{n}"
        n += 1
    code, out = git(["worktree", "add", "-b", branch, str(dest), "origin/main"], src)
    if code != 0:
        raise AttemptError(f"could not make the work copy: {clip(out, 800)}")
    return WorkCopy(src=src, path=dest, branch=branch)


# ---------- Engine: Claude Code headless on Ollama ----------

@dataclass
class EngineResult:
    status: str          # finished | quota-out | timed-out | turn-cap | error
    output: str = ""


class Engine:
    """One fresh headless process per call. New process, clean context (ADR 0008)."""

    def __init__(self, cfg=None):
        cfg = cfg or {}
        self.model = cfg.get("model", "deepseek-v4.1-flash:cloud")
        self.launch = cfg.get("launch") or DEFAULT_LAUNCH
        self.timeout = int(float(cfg.get("time_cap_minutes", 90)) * 60)
        self.turn_cap = int(cfg.get("turn_cap", 150))

    def build_argv(self, prompt, system_extra="", settings_path=""):
        template = self.launch.replace("{model}", self.model)
        argv = shlex.split(template)
        extra = []
        if settings_path:
            extra += ["--settings", str(settings_path)]
        if system_extra:
            extra += ["--append-system-prompt", system_extra]
        if self.turn_cap > 0:
            extra += ["--max-turns", str(self.turn_cap)]
        index = argv.index("-p") if "-p" in argv else len(argv)
        argv[index:index] = extra
        return argv + [prompt]

    def run(self, prompt, worktree, system_extra="", settings_path=""):
        argv = self.build_argv(prompt, system_extra, settings_path)
        log("engine: " + " ".join(shlex.quote(a) for a in argv[:-1]) +
            f" <prompt {len(prompt)} chars>")
        try:
            proc = subprocess.Popen(argv, cwd=worktree, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, start_new_session=True, env=clean_env())
        except OSError as e:
            return EngineResult("error", f"engine command could not start: {e}")
        try:
            out, _ = proc.communicate(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            out, _ = proc.communicate()
            return EngineResult("timed-out", clip(out, 20000))
        if proc.returncode != 0 and re.search(r"reached max turns|max turns", out, re.I):
            return EngineResult("turn-cap", clip(out, 20000))
        status = "finished" if proc.returncode == 0 else "error"
        return EngineResult(status, clip(out, 20000))


# ---------- Guides and the deny list (ADR 0009) ----------

def protected_globs(patterns):
    globs = []
    for pattern in patterns:
        p = str(pattern).strip().removeprefix("./").rstrip("/")
        if not p:
            continue
        globs.append(p)
        globs.append(p + "/**")
    return list(dict.fromkeys(globs))


def write_claude_settings(path, protected):
    """Claude Code settings that deny what the model must never do. Deny wins over bypass."""
    deny = ["Bash(git push:*)", "Bash(gh:*)", "Bash(curl:*)", "Bash(wget:*)",
            "WebFetch", "WebSearch"]
    for glob in protected_globs(protected):
        deny += [f"Edit({glob})", f"Write({glob})", f"NotebookEdit({glob})"]
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"permissions": {"deny": list(dict.fromkeys(deny))}},
                                 indent=2) + "\n")
    return target


def detect_stack(worktree):
    for marker, stack in STACK_MARKERS:
        if (Path(worktree) / marker).is_file():
            return stack
    return ""


def shared_system_prompt(guides_dir, worktree):
    """Shared Familiar rules, Nightly's rules and the repo's Stack guide (never in the repo)."""
    parts = []
    rules = Path(guides_dir) / "rules.md"
    if rules.is_file():
        parts.append("## Shared rules (Familiar and Nightly)\n" +
                     clip(rules.read_text(errors="replace"), 8000))
    parts.append(NIGHTLY_RULES)
    stack = detect_stack(worktree)
    if stack:
        guide = Path(guides_dir) / f"{stack}.md"
        if guide.is_file():
            parts.append(f"## Stack guide ({stack})\n" +
                         clip(guide.read_text(errors="replace"), 8000))
    return "\n\n".join(parts)


def repo_rules(worktree):
    parts = []
    for name in ("AGENTS.md", "CLAUDE.md"):
        p = Path(worktree) / name
        if p.is_file():
            parts.append(f"## {name}\n{clip(p.read_text(errors='replace'), 6000)}")
    return "\n\n".join(parts)


def build_prompt(ticket):
    protected = ", ".join(ticket.entry.get("protected") or DEFAULT_PROTECTED)
    return f"""You are Nightly, Alex's overnight developer. Work alone in this work copy and finish the Ticket with a clean, tested change.

Ticket {ticket.identifier}: {ticket.title}

{clip(ticket.description, 20000)}

Rules:
- This folder is a fresh work copy on a new branch from origin/main. Work only here.
- Write the failing test first when the repo has a test setup, then the code (test-first).
- Commit after every green step with a clear message; keep each commit under 100 changed lines.
- Never change these protected paths: {protected}.
- Never run git push, gh, or fetch from the network. Nightly ships the branch itself.
- Leave the working tree clean: every change is committed.
- When the Ticket is done, stop. Do not merge, deploy or push.
"""


def build_fix_prompt(ticket, reason, output):
    return f"""The work copy for {ticket.identifier} is not ready to ship: {reason}.

Fix the cause without touching protected paths. Keep the change small, run the repo checks, commit every green step, and leave the tree clean.

Output to work from:
{clip(output, 12000)}"""


# ---------- Gates ----------

def checks_env(worktree):
    bins = [Path(worktree) / ".venv" / "bin", Path(worktree) / "venv" / "bin",
            Path(worktree) / "node_modules" / ".bin"]
    present = [str(b) for b in bins if b.is_dir()]
    env = {"NO_COLOR": "1", "TERM": "dumb"}
    if present:
        env["PATH"] = os.pathsep.join(present + [os.environ.get("PATH", "")])
    return env


def run_checks(worktree, entry, timeout=None):
    checks = entry.get("checks") or {}
    if not checks:
        return True, "No checks are defined for this repo in the Registry."
    timeout = timeout or int(float(entry.get("check_timeout_minutes", 15)) * 60)
    lines, ok = [], True
    for name, command in checks.items():
        code, out = run([SHELL, "-lc", command], worktree, timeout=timeout,
                        extra_env=checks_env(worktree))
        ok = ok and code == 0
        lines.append(f"[{'PASS' if code == 0 else 'FAIL'}] {name}: {command}"
                     + ("" if code == 0 else f"\n{clip(out, 4000)}"))
    return ok, "\n".join(lines)


def is_protected(path, patterns):
    rel = str(path).removeprefix("./")
    for pattern in patterns:
        p = str(pattern).removeprefix("./")
        if p.endswith("/"):
            if rel.startswith(p) or rel == p.rstrip("/"):
                return True
        elif rel == p or rel.startswith(p + "/") or p in Path(rel).parts:
            return True
    return False


@dataclass
class GateResult:
    ok: bool
    reason: str = ""
    output: str = ""
    oversized: list = field(default_factory=list)   # commits over 100 counted lines


class Gates:
    """Checks the model cannot see, change or skip. Reads the Registry, never the work copy."""

    def __init__(self, cfg=None):
        self.cfg = cfg or {}

    def commits(self, wc):
        code, out = git(["log", "--format=%h", "origin/main..HEAD"], wc.path)
        return out.split() if code == 0 else []

    def commit_lines(self, wc, sha):
        code, stats = git(["show", "--numstat", "--format=", sha], wc.path)
        return counted_lines(stats) if code == 0 else 0

    def check(self, wc, entry):
        code, out = git(["status", "--porcelain", "--untracked-files=no"], wc.path)
        if code != 0:
            return GateResult(False, "git status failed", out)
        if out.strip():
            return GateResult(False, "uncommitted changes", out)
        commits = self.commits(wc)
        if not commits:
            return GateResult(False, "no commits", out)
        code, numstat = git(["diff", "--numstat", "origin/main...HEAD"], wc.path)
        if code != 0:
            return GateResult(False, "git diff failed", numstat)
        limit = int(entry.get("max_changed_lines")
                    or self.cfg.get("max_changed_lines", DEFAULT_MAX_LINES))
        changed = counted_lines(numstat)
        if changed > limit:
            return GateResult(False, f"the PR has {changed} changed lines (limit {limit})",
                              numstat)
        oversized = []
        for sha in commits:
            lines = self.commit_lines(wc, sha)
            if lines > HARD_COMMIT_LINES:
                return GateResult(
                    False, f"commit {sha} has {lines} changed lines "
                           f"(limit {HARD_COMMIT_LINES})")
            if lines > SOFT_COMMIT_LINES:
                oversized.append((sha, lines))
        code, names = git(["diff", "--name-only", "origin/main...HEAD"], wc.path)
        if code != 0:
            return GateResult(False, "git diff failed", names)
        changed_paths = [name for name in names.splitlines() if name.strip()]
        patterns = entry.get("protected") or DEFAULT_PROTECTED
        bad = [name for name in changed_paths if is_protected(name, patterns)]
        if bad:
            return GateResult(False, "protected paths changed: " + ", ".join(bad))
        if changed_paths and not all(is_docs(name) for name in changed_paths):
            if not any(is_test_file(name) for name in changed_paths):
                return GateResult(False, "no test file changed (and the diff is not docs only)")
        ok, out = run_checks(wc.path, entry)
        return GateResult(ok, "" if ok else "checks failed", out, oversized)


# ---------- Shipping: push, PR, CI ----------

@dataclass
class PrResult:
    url: str = ""
    error: str = ""


class GitHub:
    def __init__(self, cfg=None):
        cfg = cfg or {}
        self.ci_timeout = int(float(cfg.get("ci_timeout_minutes", 30)) * 60)

    def push(self, wc):
        return git(["push", "-u", "origin", wc.branch], wc.path, timeout=300)

    def create_pr(self, wc, title, body, draft=False):
        args = ["gh", "pr", "create", "--base", "main", "--head", wc.branch,
                "--title", title, "--body", body]
        if draft:
            args.append("--draft")
        code, out = run(args, wc.path, timeout=180)
        if code != 0:
            return PrResult(error=out)
        url = out.strip().splitlines()[-1] if out.strip() else ""
        if not url.startswith("http"):
            return PrResult(error=f"gh did not print a PR URL: {clip(out, 500)}")
        return PrResult(url=url)

    def wait_checks(self, wc, url):
        code, out = run(["gh", "pr", "checks", url, "--watch", "--fail-fast"],
                        wc.path, timeout=self.ci_timeout)
        if code == 0:
            return True, out
        if "no checks reported" in out.lower():
            return True, out
        return False, out


class Tracker:
    """Every Linear write: comments, labels and state. Reads ids once per Night."""

    def __init__(self, linear, cfg=None, dry_run=False):
        self.linear = linear
        self.cfg = cfg or {}
        self.dry_run = dry_run
        self.team = self.cfg.get("team", "LAG")
        self.human = self.cfg.get("human_label", "ready-for-human")
        self.todo = self.cfg.get("todo_state", "Todo")
        self._labels = None
        self._states = None

    def meta(self):
        if self._labels is None:
            data = self.linear.team_meta(self.team)
            self._labels = data.get("labels") or {}
            self._states = data.get("states") or {}
        return self._labels, self._states

    def comment(self, issue, body):
        if self.dry_run:
            return False
        self.linear.create_comment(issue["id"], body)
        return True

    def comment_once(self, issue, marker, body):
        if any(marker in text for text in self.linear.comments(issue["id"])):
            return False
        return self.comment(issue, body)

    def stopped(self, issue, reason, pr_url=""):
        """The one Stopped outcome: ready-for-human, Todo, and a comment with the reason."""
        if self.dry_run:
            return
        labels, states = self.meta()
        current = [node.get("id") for node in
                   ((issue.get("labels") or {}).get("nodes") or []) if node.get("id")]
        if labels.get(self.human):
            current.append(labels[self.human])
        body = f"Nightly stopped this Ticket: {reason}"
        if pr_url:
            body += f"\n\nThe work is kept in draft PR {pr_url}."
        else:
            body += "\n\nNo change was pushed."
        self.linear.update_issue(issue["id"], state_id=states.get(self.todo),
                                 label_ids=list(dict.fromkeys(current)))
        self.linear.create_comment(issue["id"], body)


def repo_missing_body(reason):
    return f"""{REPO_MISSING_MARKER}
Nightly skipped this Ticket: {reason}.

Add a `repo:<name>` label (or put the Ticket's Linear project in the Registry) so Nightly
can route it. Nightly skips it again until then; this comment is posted once."""


def commit_log(wc):
    code, out = git(["log", "--oneline", "--no-decorate", "origin/main..HEAD"], wc.path)
    return out if code == 0 else ""


def pr_body(ticket, wc, checks_output, oversized=None, draft_note=""):
    commits = commit_log(wc)
    body = f"""## What changed

{commits or '(no commit log available)'}

## Why

Fixes {ticket.identifier}: {ticket.title}

## How Nightly tested it

{checks_output or '(no checks defined)'}
"""
    if oversized:
        body += "\n## Oversized commits\n\n" + "\n".join(
            f"- {sha}: {lines} changed lines (over {SOFT_COMMIT_LINES})"
            for sha, lines in oversized) + "\n"
    if draft_note:
        body += f"\n## Draft\n\n{draft_note}\n"
    return body


# ---------- Attempt ----------

@dataclass
class Outcome:
    ticket: str
    kind: str
    reason: str = ""
    pr_url: str = ""
    branch: str = ""


class Attempt:
    """One Ticket end to end, in a fresh work copy. No merge in M2."""

    def __init__(self, config, engine, gates, github, work_root, tracker=None,
                 guides_dir=None, settings_path=None, dry_run=False, clock=datetime.now):
        self.config = config
        self.engine = engine
        self.gates = gates
        self.github = github
        self.work_root = work_root
        self.tracker = tracker
        self.dry_run = dry_run
        self.clock = clock
        self.gate_cfg = config.get("gates") or {}
        self.github_cfg = config.get("github") or {}
        self.guides_dir = guides_dir or guides_dir_for(config)
        self.settings_path = settings_path or claude_settings_path_for(config)

    def commits_ahead(self, wc):
        code, out = git(["rev-list", "--count", "origin/main..HEAD"], wc.path)
        return int(out.strip()) if code == 0 and out.strip().isdigit() else 0

    def stop(self, ticket, wc, reason, pr_url=""):
        """Stopped: keep the work (draft PR), then write the one Linear outcome."""
        pr = pr_url
        if not self.dry_run and wc is not None:
            if self.commits_ahead(wc) and not pr:
                code, out = self.github.push(wc)
                if code != 0:
                    reason += "; push failed: " + clip(out, 300)
                else:
                    title = f"Fixes {ticket.identifier}: {ticket.title}"[:140]
                    body = pr_body(ticket, wc, "", draft_note=reason)
                    made = self.github.create_pr(wc, title, body, draft=True)
                    if made.url:
                        pr = made.url
                    else:
                        reason += "; draft PR failed: " + clip(made.error, 300)
        if self.tracker is not None:
            self.tracker.stopped(ticket.issue, reason, pr)
        branch = wc.branch if wc is not None else ""
        log(f"{ticket.identifier}: stopped - {reason}" + (f" ({pr})" if pr else ""))
        return Outcome(ticket.identifier, "stopped", reason, pr, branch)

    def run(self, ticket):
        try:
            wc = make_work_copy(ticket, self.work_root, clock=self.clock)
        except AttemptError as e:
            return self.stop(ticket, None, str(e))
        log(f"work copy: {wc.path} (branch {wc.branch})")
        protected = ticket.entry.get("protected") or DEFAULT_PROTECTED
        write_claude_settings(self.settings_path, protected)
        setup = ticket.entry.get("setup")
        if isinstance(setup, str) and setup.strip():
            code, out = run([SHELL, "-lc", setup], wc.path, timeout=900,
                            extra_env=checks_env(wc.path))
            if code != 0:
                log(f"{ticket.identifier}: repository setup failed\n{clip(out, 2000)}")
                return self.stop(ticket, wc, "repository setup failed")
        prompt = build_prompt(ticket)
        rules = repo_rules(str(wc.path))
        if rules:
            prompt += f"\n\nRepo rules - follow them:\n{rules}"
        system_extra = shared_system_prompt(self.guides_dir, str(wc.path))
        result = self.engine.run(prompt, str(wc.path), system_extra,
                                 str(self.settings_path))
        if result.status != "finished":
            reason = {"timed-out": "the Attempt hit its time cap",
                      "turn-cap": "the Attempt hit its turn cap"}.get(
                          result.status, f"the engine ended as {result.status}")
            return self.stop(ticket, wc, reason)
        gate = self.gates.check(wc, ticket.entry)
        fix_rounds = int(self.gate_cfg.get("fix_rounds", 2))
        fixes = 0
        while not gate.ok and gate.reason == "checks failed" and fixes < fix_rounds:
            fixes += 1
            log(f"{ticket.identifier}: checks failed; fix round {fixes}/{fix_rounds}")
            result = self.engine.run(
                build_fix_prompt(ticket, "checks failed", gate.output), str(wc.path),
                system_extra, str(self.settings_path))
            if result.status != "finished":
                return self.stop(ticket, wc,
                                 f"the fix round ended as {result.status}")
            gate = self.gates.check(wc, ticket.entry)
        if not gate.ok:
            return self.stop(ticket, wc, gate.reason)
        if self.dry_run:
            return Outcome(ticket.identifier, "dry-run",
                           "gates passed; nothing was pushed", branch=wc.branch)
        code, out = self.github.push(wc)
        if code != 0:
            return self.stop(ticket, wc, "push failed: " + clip(out, 500))
        title = f"Fixes {ticket.identifier}: {ticket.title}"[:140]
        pr = self.github.create_pr(wc, title,
                                   pr_body(ticket, wc, gate.output, gate.oversized))
        if not pr.url:
            return self.stop(ticket, wc,
                             "PR creation failed: " + clip(pr.error, 500))
        log(f"{ticket.identifier}: PR {pr.url}")
        if ticket.entry.get("require_ci", True):
            ci_fixes = int(float(self.github_cfg.get("ci_fix_rounds", 1)))
            for number in range(ci_fixes + 1):
                ok, ci_out = self.github.wait_checks(wc, pr.url)
                if ok:
                    break
                if number == ci_fixes:
                    return self.stop(ticket, wc,
                                     "CI failed: " + clip(ci_out, 800), pr.url)
                log(f"{ticket.identifier}: CI failed; one fix round")
                result = self.engine.run(
                    build_fix_prompt(ticket, "CI failed", ci_out), str(wc.path),
                    system_extra, str(self.settings_path))
                if result.status != "finished":
                    return self.stop(ticket, wc,
                                     f"the CI fix round ended as {result.status}", pr.url)
                gate = self.gates.check(wc, ticket.entry)
                if not gate.ok:
                    return self.stop(ticket, wc, gate.reason, pr.url)
                code, out = self.github.push(wc)
                if code != 0:
                    return self.stop(ticket, wc,
                                     "push failed: " + clip(out, 500), pr.url)
        return Outcome(ticket.identifier, "green-pr", "", pr.url, wc.branch)


# ---------- Night supervisor ----------

def parse_hhmm(value, name):
    try:
        hour, minute = str(value).split(":", 1)
        return dtime(int(hour), int(minute))
    except (ValueError, AttributeError) as e:
        raise SetupError(f"night.{name} must be HH:MM, got {value!r}") from e


class Night:
    """The window, the 45-minute rule and the serial Attempt loop."""

    def __init__(self, config, queue, engine, gates, github, work_root, tracker=None,
                 clock=datetime.now, dry_run=False, issue=None, log_fn=log):
        self.config = config
        self.queue = queue
        self.engine = engine
        self.gates = gates
        self.github = github
        self.work_root = work_root
        self.tracker = tracker
        self.clock = clock
        self.dry_run = dry_run
        self.issue = issue or None
        self.log = log_fn
        self.attempted = set()
        self.guides_dir = guides_dir_for(config)
        self.settings_path = claude_settings_path_for(config)

    def run(self):
        night = self.config.get("night") or {}
        start = parse_hhmm(night.get("start", "00:01"), "start")
        end = parse_hhmm(night.get("end", "06:00"), "end")
        min_start = float(night.get("min_start_minutes", 45))

        now = self.clock()
        start_at = datetime.combine(now.date(), start)
        if now < start_at:
            self.log(f"Nightly waits for the Night start at {start.strftime('%H:%M')}")
            while now < start_at:
                time.sleep(min(30.0, (start_at - now).total_seconds()))
                now = self.clock()
        end_at = datetime.combine(now.date(), end)
        if end_at <= start_at:
            end_at += timedelta(days=1)
        if now >= end_at:
            self.log("the Night window has already ended")
            return 0
        self.log(f"Night window {now:%Y-%m-%d %H:%M} -> {end_at:%Y-%m-%d %H:%M}")

        brake_count = int(night.get("brake_count", 3))
        outcomes = []
        stopped_in_row = 0
        exit_code = 0
        while True:
            now = self.clock()
            if now >= end_at:
                self.log("the Night window ended")
                break
            minutes_left = (end_at - now).total_seconds() / 60
            if minutes_left < min_start:
                self.log(f"only {int(minutes_left)} minutes left; no new Attempt starts")
                break
            ranked, skipped = self.queue.collect(self.issue)
            ranked = [t for t in ranked if t.identifier not in self.attempted]
            for issue, reason, unroutable in skipped:
                self.log(f"skip {issue.get('identifier', '?')}: {reason}")
                if unroutable and self.tracker is not None and not self.issue:
                    self.tracker.comment_once(
                        issue, REPO_MISSING_MARKER, repo_missing_body(reason))
            if not ranked:
                self.log("no ready Ticket left")
                break
            ticket = ranked[0]
            self.attempted.add(ticket.identifier)
            self.log(f"Attempt {len(outcomes) + 1}: {ticket.identifier} "
                     f"(Tier {ticket.tier}) -> {ticket.repo}")
            attempt = Attempt(self.config, self.engine, self.gates, self.github,
                              self.work_root, tracker=self.tracker,
                              guides_dir=self.guides_dir,
                              settings_path=self.settings_path,
                              dry_run=self.dry_run, clock=self.clock)
            outcome = attempt.run(ticket)
            outcomes.append(outcome)
            if outcome.kind == "green-pr":
                stopped_in_row = 0
                self.log(f"{outcome.ticket}: green PR {outcome.pr_url}")
            elif outcome.kind == "shipped":
                stopped_in_row = 0
                self.log(f"{outcome.ticket}: shipped")
            elif outcome.kind == "paused":
                self.log(f"{outcome.ticket}: paused (does not count toward the Brake)")
            else:
                if outcome.kind == "stopped":
                    stopped_in_row += 1
                self.log(f"{outcome.ticket}: {outcome.kind}" +
                         (f" ({outcome.reason})" if outcome.reason else ""))
            if stopped_in_row >= brake_count:
                self.log(f"Brake: {stopped_in_row} Stopped Attempts in a row; "
                         "the Night ends")
                exit_code = 1
                break
        green = sum(1 for o in outcomes if o.kind == "green-pr")
        dry = sum(1 for o in outcomes if o.kind == "dry-run")
        stopped = sum(1 for o in outcomes if o.kind == "stopped")
        self.log(f"Night done: {len(outcomes)} Attempts, {green} green PRs, "
                 f"{dry} dry-run, {stopped} stopped")
        return exit_code


# ---------- Lock and main ----------

class Lock:
    def __init__(self, path):
        self.path = Path(path).expanduser()
        self.fh = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a+")
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            self.fh = None
            return False
        self.fh.seek(0)
        self.fh.truncate()
        self.fh.write(str(os.getpid()))
        self.fh.flush()
        return True

    def release(self):
        if self.fh is not None:
            try:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Nightly - work ready Tickets overnight to green PRs")
    parser.add_argument("--config", default=os.environ.get("NIGHTLY_CONFIG", str(DEFAULT_CONFIG)))
    parser.add_argument("--dry-run", action="store_true",
                        help="do everything except push and Linear writes")
    parser.add_argument("--pick-only", action="store_true",
                        help="print the ranked queue and every skip reason")
    parser.add_argument("--issue", default="", help="run one Ticket by hand, e.g. LAG-1217")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        config = load_config(args.config)
        env = load_env()
        linear_key = setting(env, "LINEAR_API_KEY", "")
        if not linear_key:
            log("setup error: LINEAR_API_KEY is not set in the secrets file")
            return 2
        registry = Registry(setting(env, "NIGHTLY_REGISTRY",
                                    config.get("registry") or default_registry_path()))
        linear = Linear(linear_key)
        queue = Queue(linear, registry, config.get("linear"))
        if args.pick_only:
            return pick_only(queue, args.issue or None)
        want = setting(env, "NIGHTLY_HOST", "")
        if not want:
            log("setup error: NIGHTLY_HOST is not set in the secrets file")
            return 2
        here = local_host()
        if want != here:
            log(f"Nightly runs only on {want}; this is {here} - exit")
            return 2
        paths = config.get("paths") or {}
        lock = Lock(os.environ.get("NIGHTLY_LOCK") or paths.get("lock",
                    "~/Library/Application Support/nightly/lock"))
        if not lock.acquire():
            log("another Night is already running - exit")
            return 2
        try:
            night_id = "nightly-" + datetime.now().strftime("%m%d")
            open_log(os.environ.get("NIGHTLY_LOG_DIR") or paths.get("log_dir",
                      "~/Library/Logs/nightly"), night_id)
            log(f"Nightly M2 on {here}; config {args.config}; dry_run={args.dry_run}")
            tracker = Tracker(linear, config.get("linear"), dry_run=args.dry_run)
            night = Night(config, queue, Engine(config.get("engine")),
                          Gates(config.get("gates")), GitHub(config.get("github")),
                          os.environ.get("NIGHTLY_WORK_ROOT") or paths.get("work_root",
                          "~/nightly-work"), tracker=tracker, dry_run=args.dry_run,
                          issue=args.issue or None)
            return night.run()
        finally:
            lock.release()
    except SetupError as e:
        log(f"setup error: {e}")
        return 2
    except KeyboardInterrupt:
        log("stopped by hand")
        return 1
    except Exception as e:
        traceback.print_exc()
        log(f"setup error: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
