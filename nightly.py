#!/usr/bin/env python3
"""Nightly v2 (M3) - work ready Linear Tickets overnight, ship them to prod, resume
Pauses, split big Tickets, and leave one Night report in the morning.

Flow:
  bin/start.sh -> one Rex session `nightly-MMDD` -> this supervisor
  -> before every Attempt asks Linear for the best ready Ticket (no local queue)
  -> resumes Pauses, finishes runnable siblings, then uses Tier, priority and age
  -> routes it through the shared Registry (Heim/agents/repos.toml)
  -> makes a fresh Work copy from origin/main on a new branch (or the Paused branch)
  -> plans first: one read-only JSON call, validated by Heim/agents/planlib.py
     one unit runs as before; several units become Sub-tickets with blocking edges
  -> runs Claude Code headless on Ollama with shared Guides and a deny list
  -> quota out or the end of the Night Pauses: branch pushed, Pause comment, no PR
  -> a unit still too big is split into at most 5 Sub-tickets (post-hoc fallback)
  -> Gates: commits, per-commit size, protected paths, PR size, a test change
  -> pushes the branch, opens a PR (draft when Stopped), waits for green CI
  -> rebases on main, rechecks, squash-merges, deploys and runs the Smoke test
  -> a failed Smoke test reverts, redeploys and skips that repo for the Night
  -> Stopped writes `ready-for-human`, Todo and a comment; 3 in a row end the Night
  -> the Night ends early on a second rollback or weekly usage past the cap
  -> once no dev Ticket is left, Errands run: a Kind from Heim/agents/kinds.yaml,
     one read-only model call, one Result comment and `agent:done` (LAG-1287)
  -> one Night report (a project update on Linear) says what happened.

Standard library only (Python 3.11+ for tomllib).
Secrets: ~/.secrets/nightly.env - never in this folder.
"""

from __future__ import annotations

import argparse
import fcntl
import http.client
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

from nightly_policy import Capacity, NightBudget, feature_order

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "nightly.toml"
DEFAULT_ENV = Path("~/.secrets/nightly.env")
LINEAR_API = "https://api.linear.app/graphql"
SHELL = "/bin/zsh" if Path("/bin/zsh").exists() else "/bin/bash"
DEFAULT_PROTECTED = [".github/", ".env", ".secrets", ".venv/", "venv/", "node_modules/", ".git/"]
SECRET_KEYS = {"LINEAR_API_KEY", "OLLAMA_API_KEY", "META_API_KEY", "NIGHTLY_ENV"}
OPEN_STATES = {"backlog", "unstarted"}       # Backlog or Todo only
DONE_STATES = {"completed", "canceled"}
CLOSED_PROJECT_STATES = {"completed", "canceled"}
REPO_LABEL = "repo:"
# The dev Kind label (ADR 0001, LAG-1292). Matched exactly, never by substring.
READY_LABEL = "agent:dev"
OFF_LIMITS = {"nightly", "familiar"}     # an agent never works on itself
DEFAULT_LAUNCH = "ollama launch claude --model {model} --yes -- --permission-mode bypassPermissions -p"
SOFT_COMMIT_LINES = 100                  # listed in the PR body
HARD_COMMIT_LINES = 200                  # Stops the Attempt
DEFAULT_MAX_LINES = 300                  # PR limit
REPO_MISSING_MARKER = "<!-- nightly:missing-repo -->"
PAUSE_MARKER = "<!-- nightly:paused -->"
SHIPPED_MARKER = "<!-- nightly:shipped -->"
SPLIT_MARKER = "<!-- nightly:split -->"
PLAN_MARKER = "<!-- nightly:plan -->"
PARENT_CLOSED_MARKER = "<!-- nightly:parent-closed -->"
SPLIT_SIGNAL = "NIGHTLY_SPLIT:"
PLAN_SIGNAL = "NIGHTLY_PLAN"
UNIT_TAG = "nightly:unit"              # machine line in a Sub-ticket description (ADR 0013)
PLAN_UNITS_TAG = "nightly:plan-units"  # machine line in the parent's plan comment (ADR 0014)
DEFAULT_PLAN_TURN_CAP = 30           # the plan call reads; it needs far fewer turns than work
DEFAULT_PLAN_TIME_CAP_MINUTES = 10
DEFAULT_PLAN_DISALLOWED = ["Bash", "Edit", "Write", "NotebookEdit"]
DEFAULT_BALANCE_URL = "http://localhost:11434/api/balance"
DEFAULT_SMOKE_RETRIES = 2                # retries after the first Smoke test try
DEFAULT_SMOKE_WAIT = 10                  # seconds between Smoke test tries
DEFAULT_ERRAND_MAX_TURNS = 40            # kinds.yaml defaults.budget fallback
DEFAULT_ERRAND_TIMEOUT_MIN = 20
ERRAND_DONE_LABEL = "agent:done"
CLAIM_MARKER = "<!-- agent:claim -->"    # shared with the kinds resolver
RESULT_MARKER = "<!-- agent:result -->"
NEEDS_INFO_LABEL = "needs-info"
NEEDS_INFO_SIGNAL = "NIGHTLY_NEEDS_INFO:"   # legacy output, retry
DOCUMENT_SIGNAL = "NIGHTLY_DOCUMENT:"       # long output after this line
QUOTA_OUT = re.compile(
    r"(?:^|\D)429(?:\D|$)|too many requests|usage limit|quota exceeded|"
    r"rate limit|insufficient credit|out of credits", re.I)
PAUSE_BRANCH = re.compile(r"^Branch:\s*(nightly/\S+)", re.M)
PAUSE_RESETS = re.compile(r"^Resets at:\s*(\S+)", re.M)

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
- Never change a protected path. Gates check this outside your reach.
- If the work will not fit in one PR, stop before starting and say NIGHTLY_SPLIT: <why>."""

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


def clip_tail(text, n=20000):
    """Keep the end: the model's final answer and every engine error sit there."""
    text = str(text or "")
    return text if len(text) <= n else f"...[{len(text) - n} chars cut]...\n" + text[-n:]


def tagged_line(tag, data):
    """One machine-readable line in a code block, kept verbatim by Linear Markdown."""
    return f"```\n{tag} {json.dumps(data, separators=(',', ':'), sort_keys=True)}\n```"


def read_tagged(tag, *texts):
    """The JSON after the last `tag` line in the texts; None when absent or unreadable."""
    found = None
    for text in texts:
        for line in str(text or "").splitlines():
            line = line.strip()
            if not line.startswith(tag + " "):
                continue
            try:
                found = json.loads(line[len(tag) + 1:])
            except ValueError:
                continue
    return found


def plan_units_from(bodies):
    """The recorded plan of a split parent: planlib units, depends_on 0-based."""
    data = read_tagged(PLAN_UNITS_TAG, *bodies)
    units = data.get("units") if isinstance(data, dict) else None
    return units if isinstance(units, list) and units else None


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


def clean_env(extra=None, keep_secrets=False):
    """The child env. Keep secrets only for an Errand's tool server (ADR 0003)."""
    if keep_secrets:
        env = dict(os.environ)
    else:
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


def planlib_path(config=None):
    """The shared plan validator in Heim/agents, next to the Registry (ADR 0004)."""
    paths = (config or {}).get("paths") or {}
    explicit = (os.environ.get("NIGHTLY_PLANLIB") or paths.get("planlib") or "")
    if explicit:
        return Path(explicit).expanduser()
    if len(HERE.parents) > 1:
        return HERE.parents[1] / "planlib.py"
    return HERE / "planlib.py"


def load_planlib(config=None):
    """Load Heim/agents/planlib.py by path; one copy, no vendored duplicate."""
    path = planlib_path(config)
    if not path.is_file():
        raise SetupError(f"shared plan validation not found: {path}")
    spec = importlib.util.spec_from_file_location("heim_planlib", path)
    if spec is None or spec.loader is None:
        raise SetupError(f"could not load shared plan validation: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def kindslib_path(config=None):
    """The shared kinds resolver in Heim/agents, next to planlib.py."""
    paths = (config or {}).get("paths") or {}
    explicit = (os.environ.get("NIGHTLY_KINDSLIB") or paths.get("kindslib") or "")
    if explicit:
        return Path(explicit).expanduser()
    if len(HERE.parents) > 1:
        return HERE.parents[1] / "kindslib.py"
    return HERE / "kindslib.py"


def load_kindslib(config=None):
    """Load Heim/agents/kindslib.py by path; one copy for both agents."""
    path = kindslib_path(config)
    if not path.is_file():
        raise SetupError(f"shared kinds resolver not found: {path}")
    spec = importlib.util.spec_from_file_location("heim_kindslib", path)
    if spec is None or spec.loader is None:
        raise SetupError(f"could not load the shared kinds resolver: {path}")
    module = importlib.util.module_from_spec(spec)
    # dataclasses looks the class's module up in sys.modules while the module
    # executes; register it first or loading by path fails (Python 3.11).
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(spec.name, None)
        raise
    return module


def kinds_path(config=None):
    """Heim/agents/kinds.yaml, next to the Registry and the resolver."""
    kinds_cfg = (config or {}).get("kinds") or {}
    explicit = (os.environ.get("NIGHTLY_KINDS") or kinds_cfg.get("path") or "")
    if explicit:
        return Path(explicit).expanduser()
    if len(HERE.parents) > 1:
        return HERE.parents[1] / "kinds.yaml"
    return HERE / "kinds.yaml"


def default_guardrails_dir(config=None):
    """Heim/guardrails, the top-level folder shared by every agent."""
    kinds_cfg = (config or {}).get("kinds") or {}
    explicit = (os.environ.get("AGENT_GUARDRAILS") or kinds_cfg.get("guardrails") or "")
    if explicit:
        return Path(explicit).expanduser()
    if len(HERE.parents) > 2:
        return HERE.parents[2] / "guardrails"
    return HERE / "guardrails"


def tool_server_path(config=None):
    """Heim/agents/tools/server.py: the one MCP server every agent uses (ADR 0003)."""
    tools_cfg = (config or {}).get("tools") or {}
    explicit = os.environ.get("NIGHTLY_TOOL_SERVER") or tools_cfg.get("server") or ""
    if explicit:
        return Path(explicit).expanduser()
    if len(HERE.parents) > 1:
        return HERE.parents[1] / "tools" / "server.py"
    return HERE / "tools" / "server.py"


def mcp_client_path(config=None):
    """Heim/agents/tools/mcp_client.py, the small MCP client Familiar also uses."""
    tools_cfg = (config or {}).get("tools") or {}
    explicit = os.environ.get("NIGHTLY_MCP_CLIENT") or tools_cfg.get("mcp_client") or ""
    if explicit:
        return Path(explicit).expanduser()
    if len(HERE.parents) > 1:
        return HERE.parents[1] / "tools" / "mcp_client.py"
    return HERE / "mcp_client.py"


def gates_path(config=None):
    """Heim/guardrails/gates.yaml, enforced by the tool server, never by the model."""
    tools_cfg = (config or {}).get("tools") or {}
    explicit = os.environ.get("AGENT_GATES") or tools_cfg.get("gates") or ""
    if explicit:
        return Path(explicit).expanduser()
    return default_guardrails_dir(config) / "gates.yaml"


def load_mcp_client(config=None):
    """Load Heim/agents/tools/mcp_client.py by path; one copy for both agents."""
    path = mcp_client_path(config)
    if not path.is_file():
        raise SetupError(f"shared MCP client not found: {path}")
    spec = importlib.util.spec_from_file_location("heim_mcp_client", path)
    if spec is None or spec.loader is None:
        raise SetupError(f"could not load the shared MCP client: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(spec.name, None)
        raise
    return module


def tool_server_argv(plan, config=None, *, web_only=False):
    """The one server process for this Errand: its issue, Gates and extra gates."""
    argv = [sys.executable, str(tool_server_path(config)),
            "--issue", plan.issue.get("id") or "",
            "--identifier", plan.identifier,
            "--gates", str(gates_path(config)),
            "--linear-url", LINEAR_API]
    argv += plan.server_args("nightly", web_only=web_only)
    return argv


def mcp_config_for(plan, config=None):
    """The `--mcp-config` Claude Code loads for an Errand (no secrets in the file)."""
    return {"mcpServers": {"heim-tools": {
        "command": sys.executable,
        "args": tool_server_argv(plan, config, web_only=True)[1:]}}}


def open_tool_client(plan, config=None):
    """One MCP client on the shared server, used to post the Errand's writes."""
    mcp = load_mcp_client(config)
    client = mcp.MCPClient(tool_server_argv(plan, config),
                           env=clean_env(keep_secrets=True), log=log)
    client.start()
    return client


# ---------- shell ----------

def run(args, cwd=None, timeout=120, extra_env=None):
    """Run one command; return (exit code, combined output). Never raises."""
    try:
        proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                              timeout=timeout, env=clean_env(extra_env))
        return proc.returncode, (proc.stdout + proc.stderr).strip()
    except subprocess.TimeoutExpired as e:
        out = "".join(x.decode(errors="replace") if isinstance(x, bytes) else x or ""
                      for x in (e.stdout, e.stderr))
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

def matches_remote(url, repo):
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                         r"([\w.-]+/[\w.-]+?)(?:\.git)?/?", url, re.I)
    return bool(match and match[1].lower() == repo.lower())


def readiness(entry):
    """Probe the registered source, never run project code in the live clone."""
    try:
        src = Path(entry.get("path") or "").expanduser()
        if not entry.get("path"):
            return "absent path"
        src.stat()
        if not src.is_dir() or not os.access(src, os.R_OK | os.X_OK):
            return "inaccessible path"
        code, root = git(["rev-parse", "--show-toplevel"], src)
        if code or Path(root).resolve() != src.resolve():
            return "wrong Git root"
        for flags in ([], ["--push"]):
            code, remote = git(["remote", "get-url", *flags, "--all", "origin"], src)
            if code or not matches_remote(remote, entry.get("github") or ""):
                return "wrong origin remote"
        checks = entry.get("checks", {})
        if not isinstance(checks, dict):
            return "invalid checks"
        commands = list(checks.values())
        setup = entry.get("setup")
        if setup is not None and setup is not False:
            commands.insert(0, setup)
        for command in commands:
            if not isinstance(command, str) or not command.strip():
                return "invalid setup/check command"
            if run([SHELL, "-n", "-c", command], src)[0]:
                return "invalid setup/check syntax"
            words = shlex.split(command)
            if not words:
                return "invalid setup/check command"
            # Setup can supply local executables for the subsequent checks.
            if (not setup or command == setup) and re.fullmatch(r"[\w.-]+", words[0]):
                if run([SHELL, "-lc", "command -v " + shlex.quote(words[0])],
                       src, timeout=10)[0]:
                    return "missing setup/check executable"
        for _ in range(2):
            code, output = git(["fetch", "origin", "refs/heads/main:refs/remotes/origin/main"],
                               src, timeout=60)
            if not code:
                break
            if "couldn't find remote ref" in output.lower():
                return "missing origin/main"
        if code:
            return "fetch unavailable after two tries"
        if git(["rev-parse", "--verify", "--quiet", "origin/main^{commit}"], src)[0]:
            return "missing origin/main"
        return ""
    except FileNotFoundError:
        return "absent path"
    except (OSError, RuntimeError):
        return "inaccessible path"
    except (ValueError, TypeError):
        return "invalid repository configuration"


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


def parse_pause(bodies):
    """The newest Pause comment as {comment, branch, resets, stopped}; None when none."""
    for body in reversed(list(bodies or [])):
        if PAUSE_MARKER not in body:
            continue
        branch = PAUSE_BRANCH.search(body)
        resets = PAUSE_RESETS.search(body)
        stopped = re.search(r"^Stopped at:\s*(.+)$", body, re.M)
        return {
            "comment": body,
            "branch": branch.group(1) if branch else "",
            "resets": resets.group(1) if resets else "",
            "stopped": stopped.group(1).strip() if stopped else "",
        }
    return None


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
                  id slugId name
                  status { type name }
                  initiatives(first: 20) { nodes { id name } }
                }
                parent { id identifier }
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

    def errand_comments(self, issue_id):
        query = """query($id: String!) {
          issue(id: $id) { comments(first: 50, orderBy: createdAt) {
            nodes { body user { id } }
          } }
        }"""
        issue = self._query(query, {"id": issue_id})["data"]["issue"]
        return issue["comments"]["nodes"]

    def comments(self, issue_id):
        query = """query($id: String!) {
          issue(id: $id) { comments(last: 100) { nodes { body } } }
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

    def create_document(self, issue_id, title, content):
        """Create one Linear Document attached to the issue; return its URL."""
        query = """mutation($input: DocumentCreateInput!) {
          documentCreate(input: $input) {
            success
            document { id slugId url }
          }
        }"""
        data = self._query(query, {"input": {
            "issueId": issue_id, "title": title, "content": content}})
        result = (data.get("data") or {}).get("documentCreate") or {}
        document = result.get("document") or {}
        if not result.get("success"):
            raise SetupError("Linear refused the document")
        url = document.get("url") or (
            f"https://linear.app/lage/document/{document['slugId']}"
            if document.get("slugId") else "")
        if not url:
            raise SetupError("Linear returned no document URL")
        return url

    def team_meta(self, team):
        """Label and state ids for one team, by name. Read once per Night."""
        query = """query($team: String!) {
          team(id: $team) {
            id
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
        return {"id": team_data.get("id"), "labels": labels, "states": states}

    def create_label(self, team_id, name):
        """Create one team label; return its id. Used for agent:summarize / agent:done."""
        query = """mutation($input: IssueLabelCreateInput!) {
          issueLabelCreate(input: $input) { success issueLabel { id name } }
        }"""
        data = self._query(query, {"input": {"teamId": team_id, "name": name}})
        result = (data.get("data") or {}).get("issueLabelCreate") or {}
        label = result.get("issueLabel") or {}
        if not result.get("success") or not label.get("id"):
            raise SetupError(f"Linear refused to create the label {name}")
        return label["id"]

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

    def sub_issues(self, parent_id):
        """A parent Ticket's children with the states and comments needed by the Gates."""
        query = """query($id: String!) {
          issue(id: $id) {
            children(first: 50) {
              nodes {
                id identifier title description
                state { type name }
                comments(last: 100) { nodes { body } }
                inverseRelations(first: 20) { nodes { type issue { identifier } } }
              }
            }
          }
        }"""
        data = self._query(query, {"id": parent_id})
        issue = (data.get("data") or {}).get("issue") or {}
        return ((issue.get("children") or {}).get("nodes") or [])

    def create_issue(self, inputs):
        """Create one Sub-ticket; return {id, identifier}, or raise SetupError."""
        query = """mutation($input: IssueCreateInput!) {
          issueCreate(input: $input) { success issue { id identifier } }
        }"""
        data = self._query(query, {"input": inputs})
        result = (data.get("data") or {}).get("issueCreate") or {}
        issue = result.get("issue") or {}
        if not result.get("success") or not issue.get("id"):
            raise SetupError("Linear refused to create a Sub-ticket")
        return {"id": issue["id"], "identifier": issue.get("identifier", "")}

    def create_relation(self, blocker_id, blocked_id):
        """Make one issue block another (ADR 0011 dependent units wait)."""
        query = """mutation($input: IssueRelationCreateInput!) {
          issueRelationCreate(input: $input) { success }
        }"""
        data = self._query(query, {"input": {
            "issueId": blocker_id, "relatedIssueId": blocked_id, "type": "blocks"}})
        if not ((data.get("data") or {}).get("issueRelationCreate") or {}).get("success"):
            raise SetupError("Linear refused to add the blocking edge")

    def project_update(self, project_id, body, health="onTrack"):
        query = """mutation($input: ProjectUpdateCreateInput!) {
          projectUpdateCreate(input: $input) { success }
        }"""
        data = self._query(query, {"input": {"projectId": project_id, "body": body, "health": health}})
        if not ((data.get("data") or {}).get("projectUpdateCreate") or {}).get("success"):
            raise SetupError("Linear refused the Night report")


# ---------- Quota: Ollama's balance endpoint ----------

def parse_iso(value):
    """An ISO timestamp as a naive local datetime; None when absent or malformed."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


class Quota:
    """Session and weekly Ollama usage, from /api/balance.

    The local Ollama server proxies the authenticated request, so no key is needed on
    the Mac mini. When a key is configured it is sent as a Bearer token.
    """

    def __init__(self, cfg=None, env=None, fetch=None):
        cfg = cfg or {}
        env = env or {}
        self.url = cfg.get("url") or DEFAULT_BALANCE_URL
        self.weekly_cap_pct = float(cfg.get("weekly_cap_pct", 70))
        self.retry_seconds = int(float(cfg.get("retry_minutes", 10)) * 60)
        self.api_key = setting(env, "OLLAMA_API_KEY", "")
        self._fetch = fetch or self._http
        self._data = None
        self.timeout = 10
        self.failure = ""

    def _http(self):
        request = urllib.request.Request(self.url)
        if self.api_key:
            request.add_header("Authorization", f"Bearer {self.api_key}")
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read().decode())

    def refresh(self):
        self._data = None
        self.failure = ""
        try:
            data = self._fetch()
            if isinstance(data, dict):
                self._data = data
            else:
                self.failure = "transport:empty" if data is None else "malformed:shape"
        except urllib.error.HTTPError as exc:
            self.failure = f"http:{exc.code}"
        except (OSError, http.client.HTTPException) as exc:
            self.failure = "transport:" + type(exc).__name__
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
            self.failure = "malformed:" + type(exc).__name__
        return self._data

    def _data_or_refresh(self):
        if self._data is None:
            self.refresh()
        return self._data or {}

    def _limit(self, name):
        included = self._data_or_refresh().get("included")
        value = included.get(name) if isinstance(included, dict) else None
        return value if isinstance(value, dict) else {}

    def session_remaining(self):
        value = self._limit("session").get("remaining_percent")
        return float(value) if isinstance(value, (int, float)) else None

    def session_reset(self):
        return parse_iso(self._limit("session").get("resets_at"))

    def weekly_remaining(self):
        value = self._limit("weekly").get("remaining_percent")
        return float(value) if isinstance(value, (int, float)) else None

    def weekly_used(self):
        remaining = self.weekly_remaining()
        return None if remaining is None else round(100.0 - remaining, 2)

    def session_exhausted(self):
        remaining = self.session_remaining()
        return remaining is not None and remaining <= 0

    def over_weekly_cap(self):
        used = self.weekly_used()
        return used is not None and used > self.weekly_cap_pct


@dataclass
class Ticket:
    issue: dict
    repo: str
    entry: dict
    tier: int = 4
    unit: dict | None = None       # the plan unit this Attempt delivers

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

    @property
    def paused(self):
        return bool(self.issue.get("_pause"))

    @property
    def pause(self):
        return self.issue.get("_pause") or {}

    @property
    def parent(self):
        return self.issue.get("parent") or {}


class Queue:
    """Ask Linear, filter, route, rank. Pure ranking lives here; no local queue file."""

    def __init__(self, linear, registry, linear_cfg=None):
        self.linear = linear
        self.registry = registry
        self.cfg = linear_cfg or {}
        self.team = self.cfg.get("team", "LAG")
        self.ready = self.cfg.get("ready_label", READY_LABEL)
        self.human = self.cfg.get("human_label", "ready-for-human")
        self.maintenance = self.cfg.get("maintenance_project", "Maintenance & Enablement")
        self.initiative = self.cfg.get("initiative", "Making")
        self.kinds = None
        self.last_issues = []                # the last Linear read, for Errands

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

    def collect(self, issue_filter=None, prefer_parents=None):
        """Return (ranked Tickets, skipped (issue, reason, unroutable)).

        Paused Tickets are first; children of a Ticket split this Night come next.
        """
        prefer_parents = set(prefer_parents or ())
        issues = self.linear.issues(self.team)
        self.last_issues = list(issues)      # Errands resolve from the same read
        if issue_filter:
            issues = [i for i in issues if i.get("identifier") == issue_filter]
            if not issues:
                return [], [({"identifier": issue_filter},
                             "not found in Backlog or Todo", False)]
        ranked, skipped = [], []
        for issue in issues:
            reason = self.skip_reason(issue)
            if reason:
                if reason.startswith("open children") and issue.get("id"):
                    # A split parent is repaired and closed from its recorded plan
                    # (ADR 0014), also while some of its Sub-tickets are open.
                    bodies = self.linear.comments(issue["id"])
                    if any(SPLIT_MARKER in body for body in bodies):
                        issue["_comments"] = bodies
                        issue["_split_parent"] = True
                skipped.append((issue, reason, False))
                continue
            repo, entry, refusal = self.registry.route(issue)
            if refusal:
                skipped.append((issue, refusal, True))
                continue
            bodies = self.linear.comments(issue["id"])
            if any(SHIPPED_MARKER in body for body in bodies):
                skipped.append((issue, "already shipped; the PR waits for merge", False))
                continue
            if any(SPLIT_MARKER in body for body in bodies):
                issue["_comments"] = bodies
                issue["_split_parent"] = True
                skipped.append((issue, "already split; its Sub-tickets own the work",
                                False))
                continue
            issue["_comments"] = bodies
            issue["_pause"] = parse_pause(bodies)
            parent = (issue.get("parent") or {}).get("identifier")
            issue["_prefer"] = bool(parent and parent in prefer_parents)
            ranked.append(Ticket(issue, repo, entry, self.tier(issue)))
        # Paused first, then the children of a Ticket split this Night, then the rest
        # (ADR 0002: the marker is the only Pause state).
        ranked.sort(key=lambda t: (0 if t.paused else (1 if t.issue.get("_prefer") else 2),
                                   t.tier, t.priority if t.priority else 5,
                                   t.issue.get("createdAt") or "", t.identifier))
        return feature_order(ranked, self.last_issues, None), skipped

    def skip_reason(self, issue):
        if state_type(issue) not in OPEN_STATES:
            return f"state {state_type(issue) or 'unknown'} is not Backlog or Todo"
        labels = label_names(issue)
        if self.ready not in labels:
            return f"no {self.ready} label"
        for hold in (self.human, ERRAND_DONE_LABEL, NEEDS_INFO_LABEL, "wontfix"):
            if hold in labels:
                return f"has {hold}"
        if self.kinds is not None:
            resolution = self.kinds.resolve(issue)
            if not resolution.ok or not resolution.plan.is_dev:
                return resolution.skip or "not queued for dev"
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
        paused = "  PAUSED" if ticket.paused else ""
        out(f"  {number}. {ticket.identifier}  Tier {ticket.tier}  {ticket.repo}  "
            f"priority {priority}{paused}  {ticket.title}")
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
    if not getattr(ticket, "preflighted", False):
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


def make_resume_work_copy(ticket, branch, work_root, clock=datetime.now):
    """A work copy on a Paused Ticket's pushed branch, for the Handoff (ADR 0008)."""
    src = Path(ticket.entry.get("path") or "").expanduser()
    if not (src / ".git").exists():
        raise AttemptError(f"repo {ticket.repo} is not a git checkout at {src}")
    if not branch:
        raise AttemptError("the Pause comment names no branch")
    code, out = git(["fetch", "origin", branch], src, timeout=180)
    if code != 0:
        raise AttemptError(f"git fetch failed in {src}: {clip(out, 500)}")
    if git(["rev-parse", "--verify", "--quiet", f"origin/{branch}"], src)[0] != 0:
        raise AttemptError(f"branch {branch} is not on origin")
    # The Paused attempt's work copy is stale; drop it so the branch can be checked out.
    code, listing = git(["worktree", "list", "--porcelain"], src)
    if code == 0:
        for block in listing.split("\n\n"):
            fields = block.splitlines()
            path = next((line[9:] for line in fields if line.startswith("worktree ")), "")
            ref = next((line[7:] for line in fields if line.startswith("branch ")), "")
            if path and ref == f"refs/heads/{branch}" and Path(path) != src:
                git(["worktree", "remove", "--force", path], src)
    root = Path(work_root).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    stamp = clock().strftime("%Y%m%d-%H%M%S")
    dest = root / f"{ticket.identifier.lower()}-resume-{stamp}-{os.getpid()}"
    n = 2
    while dest.exists():
        dest = root / f"{ticket.identifier.lower()}-resume-{stamp}-{os.getpid()}-{n}"
        n += 1
    code, out = git(["worktree", "add", "-B", branch, str(dest), f"origin/{branch}"], src)
    if code != 0:
        raise AttemptError(f"could not make the resume work copy: {clip(out, 800)}")
    return WorkCopy(src=src, path=dest, branch=branch, base=f"origin/{branch}")


# ---------- Engine: Claude Code headless on Ollama ----------

@dataclass
class EngineResult:
    status: str          # finished | quota-out | timed-out | turn-cap | error | night-end
    output: str = ""


class Engine:
    """One fresh headless process per call. New process, clean context (ADR 0008)."""

    def __init__(self, cfg=None):
        cfg = cfg or {}
        self.model = cfg.get("model", "deepseek-v4.1-flash:1214-cloud")
        if cfg.get("launch", DEFAULT_LAUNCH) != DEFAULT_LAUNCH:
            raise ValueError("Nightly requires the Ollama Claude launcher")
        self.meta_enabled = cfg.get("meta_fallback", False) is True
        self.meta_max_calls = max(0, min(10, int(cfg.get("meta_max_calls", 6))))
        self.meta_turn_cap = max(1, min(30, int(cfg.get("meta_turn_cap", 20))))
        self.meta_calls = 0
        self.meta_launch = str(Path("~/.local/bin/claude-meta").expanduser())
        self.timeout = int(float(cfg.get("time_cap_minutes", 90)) * 60)
        self.turn_cap = int(cfg.get("turn_cap", 150))
        plan_minutes = float(cfg.get("plan_time_cap_minutes", DEFAULT_PLAN_TIME_CAP_MINUTES))
        self.plan_timeout = min(self.timeout, int(plan_minutes * 60))
        self.plan_turn_cap = int(cfg.get("plan_turn_cap", DEFAULT_PLAN_TURN_CAP))
        tools = cfg.get("plan_disallowed_tools", DEFAULT_PLAN_DISALLOWED)
        self.plan_disallowed = [str(tool).strip() for tool in tools if str(tool).strip()]

    def build_argv(self, prompt, system_extra="", settings_path="", plan=False,
                   read_only=False, turn_cap=None, mcp_config="", *, meta=False):
        template = [self.model if arg == "{model}" else arg for arg in shlex.split(DEFAULT_LAUNCH)]
        argv = ([self.meta_launch, "--permission-mode", "bypassPermissions", "-p"]
                if meta else template)
        extra = []
        if settings_path:
            extra += ["--settings", str(settings_path)]
        # Never load interactive plugins, hooks or MCP servers, or leave importable history.
        extra += ["--strict-mcp-config", "--disable-slash-commands",
                  "--no-session-persistence", "--setting-sources", "",
                  "--mcp-config", str(mcp_config) if mcp_config else '{"mcpServers":{}}']
        if read_only:
            extra += ["--tools", ""]
        if system_extra:
            extra += ["--append-system-prompt", system_extra]
        cap = turn_cap if turn_cap is not None else (
            self.plan_turn_cap if plan else self.turn_cap)
        if meta:
            cap = min(cap, self.meta_turn_cap) if cap > 0 else self.meta_turn_cap
        if cap > 0:
            extra += ["--max-turns", str(cap)]
        if (plan or read_only) and self.plan_disallowed:
            # A read-only call cannot change files: no shell, no editing tools.
            extra += ["--disallowedTools", ",".join(self.plan_disallowed)]
        index = argv.index("-p") if "-p" in argv else len(argv)
        argv[index:index] = extra
        return argv + [prompt]

    def _meta_count(self):
        budget = getattr(self, "night_budget", None)
        if not budget:
            return self.meta_calls
        path = budget.path.with_suffix(".meta.json")
        try:
            count = json.loads(path.read_text())["calls"]
            if type(count) is not int or count < 0:
                raise ValueError("invalid Meta ledger")
            return count
        except FileNotFoundError:
            return 0
        except (OSError, ValueError, KeyError, TypeError):
            return self.meta_max_calls  # fail closed

    def can_fallback(self):
        return (self.meta_enabled and self._meta_count() < self.meta_max_calls
                and os.access(self.meta_launch, os.X_OK))

    def _reserve_meta(self):
        if not self.can_fallback():
            return False
        count = self._meta_count() + 1
        budget = getattr(self, "night_budget", None)
        if budget:
            path = budget.path.with_suffix(".meta.json")
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
                    json.dump({"calls": count}, f)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(f.name, path)
            except OSError:
                return False
        self.meta_calls = count
        return True

    def run(self, prompt, worktree, system_extra="", settings_path="", timeout=None,
            plan=False, read_only=False, turn_cap=None, mcp_config="",
            keep_secrets=False):
        budget = getattr(self, "night_budget", None)
        limit = int(timeout or (self.plan_timeout if plan else self.timeout))
        deadline = time.monotonic() + limit
        kwargs = dict(plan=plan, read_only=read_only, turn_cap=turn_cap,
                      mcp_config=mcp_config, keep_secrets=keep_secrets)
        if budget and budget.check(deadline):
            return EngineResult("budget", budget.reason)
        if time.monotonic() >= deadline:
            return EngineResult("timed-out", "")
        prefer_meta = bool(budget and budget.quota.session_exhausted())
        if not prefer_meta:
            result = self._run_provider(prompt, worktree, system_extra, settings_path,
                                        timeout=max(1, int(deadline - time.monotonic())), **kwargs)
            # Do not retry arbitrary model failures, failed checks, timeouts, or the Brake.
            upstream = result.status == "quota-out" or (
                result.status == "error" and re.search(
                    r"(?im)(?:API error|HTTP(?: error)?|status code)[^\n]{0,80}\b(?:408|429|500|502|503|504)\b"
                    r"|(?:ollama|localhost:11434)[^\n]{0,100}(?:connection refused|unavailable|connection reset)",
                    result.output))
            if not upstream:
                return result
        else:
            result = EngineResult("quota-out", "Ollama session exhausted")
        remaining = int(deadline - time.monotonic())
        if remaining <= 0 or not self._reserve_meta():
            return result
        if budget and budget.check(deadline):
            return EngineResult("budget", budget.reason)
        remaining = int(deadline - time.monotonic())
        if remaining <= 0:
            return EngineResult("timed-out", "")
        log(f"engine failover: Ollama -> Meta ({self.meta_calls}/{self.meta_max_calls} calls)")
        if not prefer_meta and not (plan or read_only):
            prompt = ("The previous provider failed. Inspect the existing worktree, git status "
                      "and commits before continuing. Do not repeat completed actions.\n\n" + prompt)
        fallback = self._run_provider(prompt, worktree, system_extra, settings_path,
                                      timeout=remaining, meta=True, **kwargs)
        if fallback.status == "quota-out":
            return EngineResult("error", "Meta fallback rate limited; no further provider retry")
        return fallback

    def _run_provider(self, prompt, worktree, system_extra="", settings_path="", timeout=None,
                      plan=False, read_only=False, turn_cap=None, mcp_config="",
                      keep_secrets=False, *, meta=False):
        with tempfile.TemporaryDirectory(prefix="nightly-profile-") as profile:
            return self._invoke(prompt, worktree, system_extra, settings_path, timeout,
                                plan, read_only, turn_cap, mcp_config, keep_secrets,
                                meta, profile)

    def _invoke(self, prompt, worktree, system_extra, settings_path, timeout, plan,
                read_only, turn_cap, mcp_config, keep_secrets, meta, profile):
        # The wrapper checked the budget immediately before selecting this provider.
        # Polling below still enforces the hard stop throughout its process lifetime.
        budget = getattr(self, "night_budget", None)
        argv = self.build_argv(prompt, system_extra, settings_path, plan=plan,
                               read_only=read_only, turn_cap=turn_cap,
                               mcp_config=mcp_config, meta=meta)
        limit = int(timeout or (self.plan_timeout if plan else self.timeout))
        label = "Meta muse-ember-1.1" if meta else shlex.join(argv[:5])
        log(f"engine: {label} <prompt {len(prompt)} chars>")
        env = clean_env(keep_secrets=keep_secrets)
        for key in list(env):
            if key.startswith(("ANTHROPIC_", "OPENAI_", "CODEX_", "CLAUDE_", "META_")):
                del env[key]
        env.update(CLAUDE_CONFIG_DIR=profile, META_CLAUDE_CONFIG_DIR=profile,
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
        if meta:
            env["META_MODEL"] = "muse-ember-1.1"
            env["META_SUBAGENT_MODEL"] = "muse-ember-1.1"
        if read_only:
            for key in ("LINEAR_API_KEY", "LINEAR_ACCESS_TOKEN", "NIGHTLY_ENV"):
                env.pop(key, None)
        try:
            proc = subprocess.Popen(argv, cwd=worktree, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, start_new_session=True,
                                    env=env)
        except OSError as e:
            return EngineResult("error", f"engine command could not start: {e}")
        deadline = time.monotonic() + limit
        while True:
            left = max(0, deadline - time.monotonic())
            try:
                out, diagnostics = proc.communicate(timeout=min(left, budget.poll) if budget else left)
                if budget and budget.check():
                    return EngineResult("budget", budget.reason)
                break
            except subprocess.TimeoutExpired:
                # The child has its own process group. Freeze it while a due
                # reading is verified, including any rate-limit backoff.
                exhausted = False
                if budget and budget.due():
                    try:
                        os.killpg(proc.pid, signal.SIGSTOP)
                        exhausted = budget.check(deadline)
                        if not exhausted and time.monotonic() < deadline:
                            os.killpg(proc.pid, signal.SIGCONT)
                    except ProcessLookupError:
                        pass
                    except BaseException:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        proc.communicate()
                        raise
                if not exhausted and time.monotonic() < deadline:
                    continue
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                out, diagnostics = proc.communicate()
                if exhausted:
                    return EngineResult("budget", budget.reason)
                return EngineResult("timed-out", clip_tail(out, 20000))
        # Keep CLI warnings separate from structured answers, retain provider errors.
        if proc.returncode and diagnostics:
            out += "\n" + diagnostics
        if proc.returncode != 0 and re.search(r"reached max turns|max turns", out, re.I):
            return EngineResult("turn-cap", clip_tail(out, 20000))
        if proc.returncode != 0 and QUOTA_OUT.search(out):
            return EngineResult("quota-out", clip_tail(out, 20000))
        status = "finished" if proc.returncode == 0 else "error"
        return EngineResult(status, clip_tail(out, 20000))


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


def shared_system_prompt(guides_dir, worktree, guardrails_dir=None):
    """Shared dev rules, Nightly's rules and the repo's Stack guide (never in the repo)."""
    parts = []
    rules = Path(guardrails_dir or default_guardrails_dir()) / "dev.md"
    if rules.is_file():
        parts.append("## Shared dev rules (Heim/guardrails/dev.md)\n" +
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


def _unit_rules(max_units, limit, margin_pct, rejection=""):
    """The unit shape both the plan and the fallback split ask for (one schema)."""
    cap = int(float(limit) * margin_pct / 100)
    retry = ""
    if rejection:
        retry = (f"\nA previous answer was rejected: {clip(rejection, 1000)}\n"
                 "Return a corrected list that fixes every one of those problems.\n")
    return f"""- At most {max_units} units.
- Each unit is one behaviour end to end, with its tests, and passes the repo checks alone.
- Each unit estimates at most {cap} counted lines ({margin_pct:g}% of the {limit}-line PR limit).
- Independent units may run in parallel and must not share a file. A unit that needs
  another must list it in depends_on.
- Order the work: data and schema, then logic, then wiring, then docs.
- Every unit names the test file or command that proves it (test_target), unless every
  file it touches is documentation.
{retry}
Reply with only JSON, no Markdown fence and no other text:
{{"units": [{{"title": "...", "delivers": "...", "files": ["path/to/code.py"], "est_lines": 120, "depends_on": [], "test_target": "tests/test_x.py"}}]}}

depends_on lists the numbers of earlier units, counted from 1 (1, 2, ...), that must merge
first; use [] when independent. Never use 0."""


def build_plan_prompt(ticket, max_units, limit, rules="", rejection="", margin_pct=60):
    """The one read-only plan call before any code (ADR 0013)."""
    return f"""{PLAN_SIGNAL}
You are planning before any code is written. This is a read-only step: read the code,
but do not edit, create or delete a file, do not commit, and do not push.

Ticket {ticket.identifier}: {ticket.title}

{clip(ticket.description, 20000)}

{rules}

Break this Ticket into the units that each ship alone in one PR. One unit is the right
answer when the Ticket fits one PR.
{_unit_rules(max_units, limit, margin_pct, rejection)}"""


def unit_block(unit, limit):
    """The planned unit, for the work prompt and the Handoff."""
    if not unit:
        return ""
    files = ", ".join(unit.get("files") or []) or "(the plan named no files)"
    return f"""This Attempt delivers one planned unit: {unit.get('title', '')}
What it delivers: {unit.get('delivers', '')}
Files in the plan: {files}
Test target: {unit.get('test_target') or '(the plan named none)'}
Estimated size: {unit.get('est_lines', 0)} counted lines (PR limit {limit}).
Work only this unit. Leave the rest of the Ticket to its other units.

"""


def build_prompt(ticket):
    protected = ", ".join(ticket.entry.get("protected") or DEFAULT_PROTECTED)
    limit = int(ticket.entry.get("max_changed_lines") or DEFAULT_MAX_LINES)
    unit_text = unit_block(ticket.unit, limit)
    return f"""You are Nightly, Alex's overnight developer. Work alone in this work copy and finish the Ticket with a clean, tested change.

Ticket {ticket.identifier}: {ticket.title}

{clip(ticket.description, 20000)}

{unit_text}Rules:
- This folder is a fresh work copy on a new branch from origin/main. Work only here.
- Write the failing test first when the repo has a test setup, then the code (test-first).
- Commit after every green step with a clear message; keep each commit under 100 changed lines.
- Never change these protected paths: {protected}.
- Never run git push, gh, or fetch from the network. Nightly ships the branch itself.
- Leave the working tree clean: every change is committed.
- If the work cannot fit in one PR of at most {limit} changed lines, do not start it:
  reply with exactly `{SPLIT_SIGNAL} <the part that is too big>` and stop.
- When the Ticket is done, stop. Do not merge, deploy or push.
"""


def build_fix_prompt(ticket, reason, output):
    return f"""The work copy for {ticket.identifier} is not ready to ship: {reason}.

Fix the cause without touching protected paths. Keep the change small, run the repo checks, commit every green step, and leave the tree clean.

Output to work from:
{clip(output, 12000)}"""


def build_split_prompt(ticket, max_units, reason, limit, rejection="", margin_pct=60):
    """Fallback split after the work did not fit: same unit schema as the plan."""
    return f"""Split Ticket {ticket.identifier} into 2 to {max_units} units.

Ticket {ticket.identifier}: {ticket.title}

{clip(ticket.description, 20000)}

Why it must be split: {reason}

Each unit becomes a Sub-ticket that ships alone in one PR. Never propose a unit of a unit.
{_unit_rules(max_units, limit, margin_pct, rejection)}"""




def build_handoff_prompt(ticket, wc, pause):
    """The Handoff: Ticket, branch, commit log, diff against main, Pause comment."""
    return f"""You are Nightly, Alex's overnight developer. Resume this Paused Ticket in a new process.

Ticket {ticket.identifier}: {ticket.title}

{clip(ticket.description, 20000)}

{unit_block(ticket.unit, int(ticket.entry.get("max_changed_lines") or DEFAULT_MAX_LINES))}The Pause comment (why the previous process stopped):
{clip(pause.get("comment", ""), 4000)}

The branch {wc.branch} is checked out with the work so far. Do not start over.

Commit log so far:
{clip(commit_log(wc), 6000) or "(no commits yet)"}

Diff against main so far:
{clip(git(["diff", "origin/main...HEAD"], wc.path)[1], 16000) or "(no diff yet)"}

Continue from this state. Write the failing test first where a test is missing, commit
after every green step, keep each commit under 100 changed lines, and leave the tree
clean. Never run git push or gh. When the Ticket is done, stop.
"""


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
    rel = os.path.normpath(str(path).replace("\\", "/"))
    if rel.startswith(("/", "../")) or rel == "..":
        return True
    for pattern in patterns:
        p = str(pattern).removeprefix("./")
        if p.endswith("/"):
            if rel.startswith(p) or rel == p.rstrip("/"):
                return True
        elif rel == p or rel.startswith(p + "/") or p in Path(rel).parts:
            return True
    return False


def target_conflict(issue, entry, units=()):
    # Only explicit target declarations and structured plan paths qualify.
    paths = []
    for line in (issue.get("description") or "").splitlines():
        match = re.match(r"^\s*(?:[-*]\s*)?(?:target(?: paths?| files?)?|files? to (?:change|edit))"
                         r"\s*:\s*(.+)$", line.replace("**", ""), re.I)
        if match:
            paths.extend(part.strip(" \t"+chr(96)+"'\"") for part in match[1].split(","))
    for unit in units:
        if not isinstance(unit, dict) or not isinstance(unit.get("files", []), list):
            return "invalid planned file list"
        paths.extend(unit.get("files", []))
        if unit.get("test_target"):
            paths.append(unit["test_target"])
    for path in paths:
        if not isinstance(path, str):
            return "invalid planned file list"
        if is_protected(path, entry.get("protected") or DEFAULT_PROTECTED):
            return "protected target requires human review"
    return ""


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
        code, names = git(["diff", "--no-renames", "--name-only", "-z", "origin/main...HEAD"], wc.path)
        if code != 0:
            return GateResult(False, "git diff failed", names)
        changed_paths = [name for name in names.split("\0") if name.strip()]
        patterns = entry.get("protected") or DEFAULT_PROTECTED
        bad = [name for name in changed_paths if is_protected(name, patterns)]
        if bad:
            return GateResult(False, "protected paths changed: " + ", ".join(bad))
        if changed_paths and not all(is_docs(name) for name in changed_paths):
            if not any(is_test_file(name) for name in changed_paths):
                return GateResult(False, "no test file changed (and the diff is not docs only)")
        ok, out = run_checks(wc.path, entry)
        return GateResult(ok, "" if ok else "checks failed", out, oversized)


# ---------- Shipping: push, PR, CI, merge ----------

def smoke_commands(entry):
    """The repo's Smoke test commands from the Registry; [] when it has none."""
    value = (entry or {}).get("smoke") or []
    if isinstance(value, str):
        value = [value]
    return [str(command) for command in value if str(command).strip()]


def can_merge(entry):
    """A repo is merged only with auto_merge and a Smoke test (ADR 0003)."""
    return bool((entry or {}).get("auto_merge")) and bool(smoke_commands(entry))


def smoke_reason(results, n=500):
    """The last failing Smoke test command and output, for Linear and logs."""
    failures = [(command, output) for command, ok, output in results if not ok]
    if not failures:
        return "unknown failure"
    command, output = failures[-1]
    return f"{command}: {clip(output, n)}"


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

    def find_pr(self, wc, branch):
        """An open PR for this branch, if a Paused Attempt already opened one."""
        code, out = run(["gh", "pr", "view", branch, "--json", "url", "--jq", ".url"],
                        wc.path, timeout=60)
        url = out.strip().splitlines()[-1] if code == 0 and out.strip() else ""
        return PrResult(url=url) if url.startswith("http") else PrResult()

    def open_nightly_prs(self, entry):
        # --repo needs no checkout, even if the configured work path is absent.
        repo = entry["github"]
        code, out = run(["gh", "pr", "list", "--repo", repo, "--state", "open",
                         "--limit", "500", "--json", "headRefName,isDraft,files,changedFiles,url"],
                        timeout=60)
        if code:
            return None
        try:
            rows = json.loads(out)
            if not isinstance(rows, list) or len(rows) >= 500:
                return None
            result = []
            for row in rows:
                if not row["headRefName"].startswith("nightly/"):
                    continue
                if type(row["isDraft"]) is not bool or len(row["files"]) != row["changedFiles"]:
                    return None
                row["paths"] = {f["path"] for f in row["files"]}
                result.append(row)
            return result
        except (ValueError, KeyError, TypeError, AttributeError):
            return None

    CI_REGISTRATION_GRACE_SECONDS = 90

    def wait_checks(self, wc, url):
        start = time.monotonic()
        deadline = start + self.ci_timeout
        registration_deadline = start + self.CI_REGISTRATION_GRACE_SECONDS
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return "pending", "timed out waiting for CI"
            code, out = run(["gh", "pr", "checks", url, "--json", "name,bucket,link"],
                            wc.path, timeout=left)
            if code == 124:
                return "pending", "timed out waiting for CI"
            absent = "no checks reported" in out.lower()
            if absent:
                buckets = set()
            else:
                try:
                    rows = json.loads(out)
                    buckets = {row["bucket"] for row in rows}
                    if not isinstance(rows, list) or not buckets <= {
                            "pass", "fail", "pending", "skipping", "cancel"}:
                        raise ValueError()
                except (TypeError, KeyError, ValueError):
                    return "unknown", "GitHub checks unavailable"
            if not buckets or buckets == {"skipping"}:
                now = time.monotonic()
                if now >= registration_deadline:
                    return "absent", "no checks reported" if absent else "no checks ran"
                time.sleep(max(0, min(10, registration_deadline - now, deadline - now)))
                continue
            if buckets & {"fail", "cancel"}:
                return "failed", out
            if "pending" not in buckets:
                if code == 0 and "pass" in buckets:
                    return "passed", out
                return "unknown", "inconsistent GitHub check results"
            time.sleep(max(0, min(10, deadline - time.monotonic())))

    def merge(self, wc, ref):
        """Squash-merge the PR; (ok, output). The branch is left for Alex to prune."""
        code, out = run(["gh", "pr", "merge", ref, "--squash"],
                        wc.path, timeout=300)
        return code == 0, out


class Tracker:
    """Every Linear write: comments, labels and state. Reads ids once per Night."""

    def __init__(self, linear, cfg=None, dry_run=False):
        self.linear = linear
        self.cfg = cfg or {}
        self.dry_run = dry_run
        self.team = self.cfg.get("team", "LAG")
        self.human = self.cfg.get("human_label", "ready-for-human")
        self.ready = self.cfg.get("ready_label", READY_LABEL)
        self.todo = self.cfg.get("todo_state", "Todo")
        self.done = self.cfg.get("done_state", "Done")
        self.progress = self.cfg.get("progress_state", "In Progress")
        self._labels = None
        self._states = None
        self._team_id = None
        self.allowed_actor_ids = set(self.cfg.get("allowed_actor_ids", []))

    def human_replies(self, issue):
        if not self.allowed_actor_ids:
            return []
        rows = self.linear.errand_comments(issue["id"])
        return [r["body"] for r in reversed(rows)
                if (r.get("user") or {}).get("id") in self.allowed_actor_ids and r.get("body")]

    def meta(self):
        if self._labels is None:
            data = self.linear.team_meta(self.team)
            self._labels = data.get("labels") or {}
            self._states = data.get("states") or {}
            self._team_id = data.get("id")
        return self._labels, self._states

    def comment(self, issue, body):
        if self.dry_run:
            return False
        for attempt in range(2):        # one retry for a transient Linear 429/5xx
            try:
                self.linear.create_comment(issue["id"], body)
                return True
            except Exception:
                if attempt == 1:
                    raise
        return False

    def comment_once(self, issue, marker, body):
        if any(marker in text for text in self.linear.comments(issue["id"])):
            return False
        return self.comment(issue, body)

    def claim_state(self, issue):
        """Move an Errand to In Progress before any work (claim lock).

        Comments, labels and Documents go through the shared tool server
        (LAG-1290); the claim lock is Nightly's own move, never a model tool.
        """
        if self.dry_run:
            return False
        _labels, states = self.meta()
        state_id = states.get(self.progress)
        if not state_id:
            raise SetupError(f"Linear state {self.progress!r} not found")
        self.linear.update_issue(issue["id"], state_id=state_id)
        return True

    def todo_state(self, issue):
        """Move an Errand back to Todo after the run."""
        if self.dry_run:
            return False
        _labels, states = self.meta()
        state_id = states.get(self.todo)
        if not state_id:
            raise SetupError(f"Linear state {self.todo!r} not found")
        self.linear.update_issue(issue["id"], state_id=state_id)
        return True

    def stopped(self, issue, reason, pr_url="", draft=True, pushed_branch=""):
        """The one Stopped outcome: ready-for-human, Todo, and a comment with the reason."""
        if self.dry_run:
            return
        labels, states = self.meta()
        current = [node.get("id") for node in
                   ((issue.get("labels") or {}).get("nodes") or []) if node.get("id")]
        if labels.get(self.human):
            current.append(labels[self.human])
        body = f"Nightly stopped this Ticket: {reason}"
        if pr_url and draft:
            body += f"\n\nThe work is kept in draft PR {pr_url}."
        elif pr_url:
            body += f"\n\nSee PR {pr_url}."
        elif pushed_branch:
            body += f"\n\nWork is preserved on the pushed branch `{pushed_branch}`."
        else:
            body += "\n\nNo change was pushed."
        self.linear.update_issue(issue["id"], state_id=states.get(self.todo),
                                 label_ids=list(dict.fromkeys(current)))
        self.comment(issue, body)

    def shipped(self, issue, pr_url, done=False, note=""):
        """A Shipped comment; a merged Ticket also moves to Done."""
        if self.dry_run:
            return False
        action = "shipped this Ticket" if done else "opened a PR for review"
        body = f"{SHIPPED_MARKER}\nNightly {action}: {pr_url}"
        if note:
            body += f"\n\n{note}"
        elif done:
            body += "\n\nMerged, deployed and Smoke-tested on prod."
        else:
            body += ("\n\nThe PR is green but not merged: this repo has no Smoke test "
                     "or auto_merge is off.")
        if done:
            _labels, states = self.meta()
            done_id = states.get(self.done)
            if not done_id:
                raise SetupError("Linear Done state unavailable")
            self.linear.update_issue(issue["id"], state_id=done_id)
        return self.comment(issue, body)

    def record_plan(self, parent_issue, units, note):
        """Post the plan before any Sub-ticket exists, so a failed write can be repaired."""
        listing = "\n".join(
            f"- unit {number}: {unit['title']} (est {unit.get('est_lines', 0)} lines)"
            + (" after " + ", ".join(f"unit {d + 1}" for d in unit.get("depends_on") or [])
               if unit.get("depends_on") else "")
            for number, unit in enumerate(units, 1))
        record = {"units": units}
        body = (f"{SPLIT_MARKER}\n{PLAN_MARKER}\nNightly {note} as {len(units)} "
                f"Sub-tickets:\n{listing}\n\nIt closes when every Sub-ticket is Done.\n\n"
                + tagged_line(PLAN_UNITS_TAG, record))
        return self.comment(parent_issue, body)

    def _unit_inputs(self, parent_issue, units, index):
        labels, _states = self.meta()
        unit = units[index]
        description = [f"What it delivers: {unit['delivers']}",
                       "Files: " + ", ".join(unit["files"]),
                       f"Test target: {unit['test_target'] or '(docs only)'}",
                       f"Estimated lines: {unit['est_lines']}"]
        if unit["depends_on"]:
            description.append("Waits for: " + ", ".join(
                f"unit {d + 1} ({units[d]['title']})" for d in unit["depends_on"]))
        description.append(f"Parent: {parent_issue.get('identifier', '')}")
        description.append(tagged_line(UNIT_TAG, dict(unit, index=index)))
        inputs = {"teamId": self._team_id, "title": unit["title"],
                  "description": "\n\n".join(description),
                  "parentId": parent_issue["id"],
                  "priority": parent_issue.get("priority") or 0}
        project = parent_issue.get("project") or {}
        if project.get("id"):
            inputs["projectId"] = project["id"]
        # The unit must route like its parent: keep the parent's ready label and
        # every repo: label, which win over the Linear project in the Registry.
        parent_labels = {node.get("name") for node in
                         ((parent_issue.get("labels") or {}).get("nodes") or [])}
        label_ids = ([labels[self.ready]]
                     if self.ready in parent_labels and labels.get(self.ready) else [])
        label_ids += [node["id"] for node in
                      ((parent_issue.get("labels") or {}).get("nodes") or [])
                      if str(node.get("name") or "").startswith(REPO_LABEL)
                      and node.get("id")]
        if label_ids:
            inputs["labelIds"] = list(dict.fromkeys(label_ids))
        return inputs

    def reconcile_split(self, parent_issue, bodies=None, create=True, log_fn=None):
        """Bring a split parent in line with its recorded plan (ADR 0014).

        Creates the planned Sub-tickets that are missing, adds the missing blocking
        edges, then closes the parent once every planned Sub-ticket is Done.
        Idempotent: safe to call on every Queue pass. Return the new identifiers.
        """
        if self.dry_run or not parent_issue.get("id"):
            return []
        if ((parent_issue.get("state") or {}).get("type") or "") in DONE_STATES:
            return []
        if bodies is None:
            bodies = self.linear.comments(parent_issue["id"])
        units = plan_units_from(bodies)
        children = self.linear.sub_issues(parent_issue["id"])
        created = []
        if units and create and parent_issue.get("identifier"):
            self.meta()
            by_index = {}
            for child in children:
                # A Sub-ticket is matched to its unit by its nightly:unit line only.
                record = read_tagged(UNIT_TAG, child.get("description") or "")
                if isinstance(record, dict):
                    by_index.setdefault(record.get("index"), child)
            for index in range(len(units)):
                if index in by_index:
                    continue
                made = self.linear.create_issue(
                    self._unit_inputs(parent_issue, units, index))
                by_index[index] = {"id": made["id"], "identifier": made["identifier"],
                                   "inverseRelations": {"nodes": []}}
                created.append(made["identifier"])
            for index, unit in enumerate(units):
                blocked = by_index[index]
                have = {(node.get("issue") or {}).get("identifier")
                        for node in ((blocked.get("inverseRelations") or {}).get("nodes")
                                     or []) if node.get("type") == "blocks"}
                for blocker_index in unit.get("depends_on") or []:
                    blocker = by_index.get(blocker_index)
                    if blocker is None or blocker["identifier"] in have:
                        continue
                    self.linear.create_relation(blocker["id"], blocked["id"])
                    have.add(blocker["identifier"])
            if created:
                if log_fn:
                    log_fn(f"{parent_issue.get('identifier')}: created Sub-tickets "
                           f"{', '.join(created)} from the recorded plan")
                children = self.linear.sub_issues(parent_issue["id"])
        self.close_parent(parent_issue, children, planned=len(units) if units else None)
        return created

    def close_parent(self, parent_issue, children=None, planned=None):
        """Move a parent to Done once every Sub-ticket is Done (ADR 0014).

        A green PR is not enough: the parent closes only when the work is merged.
        A canceled Sub-ticket counts as closed: Alex decided it.
        """
        if self.dry_run or not parent_issue.get("id"):
            return False
        if ((parent_issue.get("state") or {}).get("type") or "") in DONE_STATES:
            return False
        if children is None:
            children = self.linear.sub_issues(parent_issue["id"])
        if not children:
            return False
        if planned is not None and len(children) < planned:
            return False
        for child in children:
            if ((child.get("state") or {}).get("type") or "") not in DONE_STATES:
                return False
        _labels, states = self.meta()
        done_id = states.get(self.done)
        if done_id:
            self.linear.update_issue(parent_issue["id"], state_id=done_id)
        names = ", ".join(child.get("identifier", "?") for child in children)
        body = (f"{PARENT_CLOSED_MARKER}\nAll Sub-tickets are Done: {names}. "
                "Nightly closed this Ticket.")
        self.comment_once(parent_issue, PARENT_CLOSED_MARKER, body)
        return True

    def close_parent_if_done(self, child_issue):
        parent = child_issue.get("parent") or {}
        if parent.get("id"):
            self.reconcile_split({"id": parent["id"]}, create=False)

    def project_update(self, project_id, body, health="onTrack"):
        if self.dry_run:
            return False
        self.linear.project_update(project_id, body, health=health)
        return True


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
    title: str = ""
    url: str = ""
    pause_kind: str = ""
    created: list = field(default_factory=list)
    repo: str = ""
    rollback: bool = False
    est_lines: int = 0          # plan estimate for this unit
    delivery: dict = field(default_factory=dict)
    counted_lines: int = 0      # what the branch really changed


def pause_body(ticket, branch, stopped, resets_text, reason):
    return f"""{PAUSE_MARKER}
Nightly paused this Ticket: {reason}.

Branch: {branch or 'none (nothing was pushed; the next Night starts fresh)'}
Stopped at: {stopped or 'unknown'}
Resets at: {resets_text}

Nightly resumes this Ticket first after the reset, in a new process, from this branch,
the commit log and the diff against main. No local state is kept."""


def is_size_refusal(reason):
    """Only the PR-size Gate splits a Ticket; the per-commit hard cap Stops it."""
    return (reason or "").startswith("the PR has ") and "changed lines" in reason


class Attempt:
    """One Ticket end to end. Pauses on quota or the Night end; splits big Tickets."""

    def __init__(self, config, engine, gates, github, work_root, tracker=None,
                 guides_dir=None, guardrails_dir=None, settings_path=None,
                 dry_run=False, clock=datetime.now,
                 quota=None, end_at=None, sleep_fn=None, log_fn=None, planlib=None):
        self.config = config
        self.engine = engine
        self.gates = gates
        self.github = github
        self.work_root = work_root
        self.tracker = tracker
        self.dry_run = dry_run
        self.clock = clock
        self.quota = quota
        self.end_at = end_at
        self.sleep = sleep_fn or time.sleep
        self.log = log_fn or log
        self.capacity = None
        self.delivery = {"local": "not run", "CI": "not run", "merged": False,
                         "deployed": False, "smoke": False, "Linear Done": False}
        self.gate_cfg = config.get("gates") or {}
        self.github_cfg = config.get("github") or {}
        self.split_cfg = config.get("splitting") or {}
        self.guides_dir = guides_dir or guides_dir_for(config)
        self.guardrails_dir = (Path(guardrails_dir).expanduser() if guardrails_dir
                               else default_guardrails_dir(config))
        self.settings_path = settings_path or claude_settings_path_for(config)
        self.planlib = planlib or load_planlib(config)

    def outcome(self, ticket, kind, reason="", pr_url="", branch="",
                pause_kind="", created=None, rollback=False):
        return Outcome(ticket.identifier, kind, reason, pr_url, branch,
                       ticket.title, ticket.issue.get("url", ""), pause_kind,
                       list(created or []), ticket.repo, rollback)

    def commits_ahead(self, wc):
        code, out = git(["rev-list", "--count", "origin/main..HEAD"], wc.path)
        return int(out.strip()) if code == 0 and out.strip().isdigit() else 0

    def _night_over(self):
        return self.end_at is not None and self.clock() >= self.end_at

    def _call_engine(self, prompt, wc, system_extra, plan=False):
        """Run the engine; when the cut-off is the Night end, say so, not time cap."""
        limit, night_limited = None, False
        cap = self.engine.plan_timeout if plan else self.engine.timeout
        if self.end_at is not None:
            seconds_left = (self.end_at - self.clock()).total_seconds()
            if seconds_left < cap:
                night_limited = True
                limit = max(1, int(seconds_left))
        result = self.engine.run(prompt, str(wc.path), system_extra,
                                 str(self.settings_path), timeout=limit, plan=plan)
        if result.status == "timed-out" and night_limited:
            result.status = "night-end"
        return result

    def _failure(self, ticket, wc, result, note, pr_url=""):
        if result.status == "budget":
            return self.pause(ticket, wc, result.output, "night")
        if result.status == "quota-out":
            if self.quota is not None:
                if not getattr(self.engine, "night_budget", None):
                    self.quota.refresh()
                remaining = self.quota.session_remaining()
                if remaining is not None and remaining > 1.0:
                    return self.stop(
                        ticket, wc,
                        f"{note}: a rate-limit error while quota remains "
                        f"({remaining:.1f}%)", pr_url)
            return self.pause(ticket, wc, f"{note}: the Ollama quota window ran out",
                              "quota")
        if result.status == "error" and self.quota is not None:
            if not getattr(self.engine, "night_budget", None):
                self.quota.refresh()
            if self.quota.session_exhausted():
                return self.pause(ticket, wc,
                                  f"{note}: the Ollama quota window ran out", "quota")
        if result.status == "night-end":
            return self.pause(ticket, wc, f"{note}: the Night window ended", "night")
        reason = {"timed-out": f"{note}: the Attempt hit its time cap",
                  "turn-cap": f"{note}: the Attempt hit its turn cap"}.get(
                      result.status, f"{note}: the engine ended as {result.status}")
        return self.stop(ticket, wc, reason, pr_url)

    def stop(self, ticket, wc, reason, pr_url=""):
        """Stopped: keep the work (draft PR), then write the one Linear outcome."""
        pr = pr_url
        pushed_branch = ""
        if not self.dry_run and wc is not None and self._safe_to_push(ticket, wc):
            if self.commits_ahead(wc) and not pr:
                code, out = self.github.push(wc)
                if code != 0:
                    reason += "; push failed: " + clip(out, 300)
                else:
                    pushed_branch = wc.branch
                    existing = self.github.find_pr(wc, wc.branch)
                    if existing.url:
                        pr = existing.url
                    else:
                        title = f"Fixes {ticket.identifier}: {ticket.title}"[:140]
                        body = pr_body(ticket, wc, "", draft_note=reason)
                        refusal = ""
                        if self.capacity:
                            self.capacity.refresh()
                            refusal = self.capacity.refusal(ticket, draft=True)
                        if refusal:
                            made = PrResult(error=f"{refusal}, pushed branch {wc.branch}")
                        else:
                            made = self.github.create_pr(wc, title, body, draft=True)
                        if made.url:
                            pr = made.url
                        else:
                            reason += "; draft PR failed: " + clip(made.error, 300)
        if self.tracker is not None:
            try:
                self.tracker.stopped(ticket.issue, reason, pr, draft=not pr_url,
                                     pushed_branch=pushed_branch)
            except Exception as e:      # a Linear hiccup must not end the Night
                log(f"{ticket.identifier}: could not write the Stopped outcome: {e}")
        branch = wc.branch if wc is not None else ""
        log(f"{ticket.identifier}: stopped - {reason}" + (f" ({pr})" if pr else ""))
        return self.outcome(ticket, "stopped", reason, pr, branch)

    def _safe_to_push(self, ticket, wc):
        code, paths = git(["diff", "--no-renames", "--name-only", "-z", "origin/main...HEAD"],
                          wc.path)
        return not code and not any(is_protected(path, ticket.entry["protected"])
                                    for path in paths.split("\0") if path)

    def pause(self, ticket, wc, reason, pause_kind="quota"):
        """Pause: push the branch, post the fixed marker, keep nothing local."""
        branch = ""
        stopped = ""
        if not self.dry_run and wc is not None:
            if not self._safe_to_push(ticket, wc):
                return self.stop(ticket, wc, "cannot safely push protected or unreadable diff")
            if self.commits_ahead(wc):
                code, out = self.github.push(wc)
                if code != 0:
                    reason += "; push failed: " + clip(out, 300)
                else:
                    branch = wc.branch      # only a branch confirmed on origin is resumed
                code, out = git(["log", "-1", "--format=%h %s"], wc.path)
                stopped = out.strip() if code == 0 else ""
            else:
                stopped = "nothing committed yet"
        resets = None
        if self.quota is not None and pause_kind == "quota":
            if not getattr(self.engine, "night_budget", None):
                self.quota.refresh()
            resets = self.quota.session_reset()
        if pause_kind == "night":
            resets_text = "not applicable; the next Night resumes it first"
        elif resets is not None:
            resets_text = resets.strftime("%Y-%m-%d %H:%M") + " (local)"
        else:
            minutes = int((self.quota.retry_seconds if self.quota else 600) / 60)
            resets_text = f"unknown; retrying every {minutes} minutes"
        if not self.dry_run and self.tracker is not None:
            try:
                body = pause_body(ticket, branch, stopped, resets_text, reason)
                if body not in (ticket.issue.get("_comments") or []):
                    self.tracker.comment(ticket.issue, body)
            except Exception as e:  # the branch is pushed; a lost marker is recoverable
                log(f"{ticket.identifier}: could not write the Pause comment: {e}")
        log(f"{ticket.identifier}: paused ({reason})" + (f" on {branch}" if branch else ""))
        return self.outcome(ticket, "paused", reason, branch=branch,
                            pause_kind=pause_kind)

    # ----- shipping to prod (M3) -----

    def _prod_command(self, wc, command, timeout=900):
        """Deploy, Smoke or acceptance command in the Work copy, with the repo env."""
        return run([SHELL, "-lc", str(command)], wc.path, timeout=timeout,
                   extra_env=checks_env(wc.path))

    def _deploy(self, wc, entry):
        command = str(entry.get("deploy") or "").strip()
        if not command:
            return True, ""
        self.log(f"deploy: {command}")
        code, out = self._prod_command(wc, command)
        if code != 0:
            self.log(f"deploy failed\n{clip(out, 1000)}")
        return code == 0, out

    def smoke_results(self, wc, entry):
        """Run every Smoke test command, retrying a failure; (ok, results)."""
        retries = int(entry.get("smoke_retries", DEFAULT_SMOKE_RETRIES))
        wait_s = float(entry.get("smoke_wait_s", DEFAULT_SMOKE_WAIT))
        results = []
        for command in smoke_commands(entry):
            output = ""
            ok = False
            for tries in range(retries + 1):
                code, output = self._prod_command(wc, command)
                if code == 0:
                    ok = True
                    break
                if tries < retries:
                    self.log(f"Smoke test failed; retry {tries + 1}/{retries}")
                    if wait_s > 0:
                        self.sleep(wait_s)
            results.append((command, ok, output))
            if not ok:
                return False, results
        return True, results

    def _wait_ci_with_fix(self, ticket, wc, pr, system_extra, gate):
        """Wait for CI with the configured fix rounds; returns (gate, stopped Outcome)."""
        if not ticket.entry.get("require_ci", True):
            self.delivery["CI"] = "not required"
            return gate, None
        ci_fixes = int(float(self.github_cfg.get("ci_fix_rounds", 1)))
        for number in range(ci_fixes + 1):
            state, ci_out = self.github.wait_checks(wc, pr.url)
            self.delivery["CI"] = state
            if state == "passed":
                return gate, None
            if state != "failed":
                return gate, self.stop(ticket, wc, f"CI {state}: {ci_out}. "
                                       "Verify checks on the existing PR.", pr.url)
            if number == ci_fixes:
                return gate, self.stop(ticket, wc,
                                       "CI failed: " + clip(ci_out, 800), pr.url)
            self.log(f"{ticket.identifier}: CI failed; fix round {number + 1}/{ci_fixes}")
            result = self._call_engine(
                build_fix_prompt(ticket, "CI failed", ci_out), wc, system_extra)
            if result.status != "finished":
                return gate, self._failure(ticket, wc, result,
                                           "the CI fix round", pr.url)
            gate = self.gates.check(wc, ticket.entry)
            if not gate.ok:
                return gate, self.stop(ticket, wc, gate.reason, pr.url)
            if self._night_over():
                return gate, self.pause(
                    ticket, wc, "the Night window ended before the CI fix push", "night")
            code, out = self.github.push(wc)
            if code != 0:
                return gate, self.stop(ticket, wc,
                                       "push failed: " + clip(out, 500), pr.url)
        return gate, None

    def _rebase_on_main(self, wc):
        """Rebase the branch on origin/main; (ok, moved, output). Conflicts are aborted."""
        code, out = git(["fetch", "origin", "main"], wc.path, timeout=300)
        if code != 0:
            return False, False, "git fetch failed: " + out
        code, _out = git(["merge-base", "--is-ancestor", "origin/main", "HEAD"], wc.path)
        if code == 0:
            return True, False, ""
        code, out = git(["rebase", "origin/main"], wc.path)
        if code != 0:
            git(["rebase", "--abort"], wc.path, timeout=120)
            return False, True, out
        return True, True, ""

    def _green_pr_only(self, ticket, pr, entry):
        """A green PR is the outcome when the Registry does not allow a merge."""
        if self.tracker is None:
            return
        why = ("this repo has no Smoke test"
               if not smoke_commands(entry) else "auto_merge is off for this repo")
        try:
            self.tracker.shipped(ticket.issue, pr.url, done=False,
                                 note=f"CI {self.delivery['CI']}. PR not merged: {why}.")
        except Exception as e:
            self.delivery["tracker_error"] = True
            self.log(f"{ticket.identifier}: could not write the green-PR comment: {e}")
        # No parent close here: a green PR is not merged work (ADR 0014).

    def _ship(self, ticket, wc, pr, gate, system_extra):
        """Take a green PR to prod: rebase, recheck, merge, deploy, Smoke, Done."""
        entry = ticket.entry
        if not can_merge(entry):
            self._green_pr_only(ticket, pr, entry)
            self.log(f"{ticket.identifier}: green PR {pr.url} (not merged: "
                + ("no Smoke test" if not smoke_commands(entry) else "auto_merge off")
                + ")")
            return self.outcome(ticket, "green-pr", "", pr.url, wc.branch)

        ok, moved, out = self._rebase_on_main(wc)
        if not ok:
            return self.stop(ticket, wc,
                             "rebase conflict on main; the model never resolves it: "
                             + clip(out, 500), pr.url)
        if moved:
            self.log(f"{ticket.identifier}: rebased on main; rerunning checks and CI")
            gate = self.gates.check(wc, entry)
            if not gate.ok:
                return self.stop(ticket, wc,
                                 "checks failed after the rebase: " + gate.reason,
                                 pr.url)
            code, out = git(["push", "--force-with-lease", "-u", "origin", wc.branch],
                            wc.path, timeout=300)
            if code != 0:
                return self.stop(ticket, wc,
                                 "push after the rebase failed: " + clip(out, 500),
                                 pr.url)
            gate, failed = self._wait_ci_with_fix(ticket, wc, pr, system_extra, gate)
            if failed is not None:
                return failed

        merged, out = self.github.merge(wc, wc.branch)
        if not merged:
            return self.stop(ticket, wc, "merge failed: " + clip(out, 500), pr.url)
        self.delivery["merged"] = True
        self.log(f"{ticket.identifier}: squash-merged {pr.url}")

        git(["fetch", "origin", "main"], wc.path, timeout=300)
        code, sha_out = git(["rev-parse", "origin/main"], wc.path)
        merge_sha = sha_out.strip() if code == 0 else ""

        ok, out = self._deploy(wc, entry)
        if not ok:
            return self._rollback(ticket, wc, pr, merge_sha,
                                  "deploy failed: " + clip(out, 500))
        self.delivery["deployed"] = bool(str(entry.get("deploy") or "").strip())
        ok, results = self.smoke_results(wc, entry)
        self.delivery["smoke"] = ok
        if not ok:
            return self._rollback(ticket, wc, pr, merge_sha,
                                  "the Smoke test failed: " + smoke_reason(results))

        acceptance = str(entry.get("acceptance") or "").strip()
        if acceptance:
            self.log(f"{ticket.identifier}: acceptance check")
            code, out = self._prod_command(wc, acceptance)
            if code != 0:
                return self._rollback(
                    ticket, wc, pr, merge_sha,
                    "the acceptance check failed: " + clip(out, 500))

        if self.tracker is not None:
            try:
                self.tracker.shipped(ticket.issue, pr.url, done=True,
                                     note=("Merged, deployed and Smoke-tested." if self.delivery["deployed"]
                                           else "Merged and Smoke-tested. No deploy command configured."))
                self.delivery["Linear Done"] = True
            except Exception as e:
                self.log(f"{ticket.identifier}: could not write the Shipped outcome: {e}")
            try:
                self.tracker.close_parent_if_done(ticket.issue)
            except Exception as e:
                self.log(f"{ticket.identifier}: could not close the parent: {e}")
        self.log(f"{ticket.identifier}: merged and smoke verified ({pr.url})")
        return self.outcome(ticket, "shipped", "", pr.url, wc.branch)

    def _revert(self, ticket, wc, merge_sha, original_pr):
        """Open and merge a revert PR for the squash commit; (ok, url, output)."""
        branch = f"nightly/revert-{slug(ticket.identifier)}"
        code, out = git(["fetch", "origin", "main"], wc.path, timeout=300)
        if code != 0:
            return False, "", "git fetch failed: " + out
        code, out = git(["checkout", "-B", branch, "origin/main"], wc.path)
        if code != 0:
            return False, "", out
        wc.branch = branch
        code, out = git(["revert", "--no-edit", merge_sha], wc.path)
        if code != 0:
            git(["revert", "--abort"], wc.path, timeout=120)
            return False, "", "git revert failed: " + out
        code, out = self.github.push(wc)
        if code != 0:
            return False, "", "push failed: " + out
        made = self.github.create_pr(
            wc, f"Revert {ticket.identifier}: failed Smoke test"[:140],
            f"Reverts the merge of {ticket.identifier} after its prod Smoke test "
            f"failed.\n\nOriginal PR: {original_pr}\n")
        if not made.url:
            return False, "", "revert PR failed: " + made.error
        if ticket.entry.get("require_ci", True):
            state, _ = self.github.wait_checks(wc, made.url)
            if state != "passed":
                return False, made.url, f"revert CI {state}, manual intervention needed"
        ok, out = self.github.merge(wc, branch)
        if not ok:
            return False, made.url, "revert PR merge failed: " + out
        return True, made.url, out

    def _rollback(self, ticket, wc, pr, merge_sha, first_reason):
        """Prod failed after merge: revert, redeploy, Smoke again, report and Stop."""
        self.log(f"{ticket.identifier}: {first_reason}; rolling back")
        revert_url = ""
        if merge_sha:
            ok, revert_url, out = self._revert(ticket, wc, merge_sha, pr.url)
        else:
            ok, out = False, "no merge commit was found to revert"
        if ok:
            # Update the shared tracking ref before subsequent worktrees.
            git(["fetch", "origin", "main"], wc.path, timeout=60)
            self.log(f"{ticket.identifier}: revert merged ({revert_url}); redeploying")
            deployed, deploy_out = self._deploy(wc, ticket.entry)
            if not deployed:
                after = "could not run: deploy failed: " + clip(deploy_out, 300)
            else:
                after_ok, results = self.smoke_results(wc, ticket.entry)
                after = "passed" if after_ok else "failed: " + smoke_reason(results)
        else:
            after = "could not run: " + clip(out, 300)
        status = "rolled back the merge" if ok else "could not confirm a revert"
        reason = (f"{first_reason}. Nightly {status}"
                  + (f" in {revert_url}" if revert_url else "")
                  + f"; the Smoke test after the revert {after}.")
        if self.tracker is not None:
            try:
                self.tracker.stopped(ticket.issue, reason, pr.url, draft=False)
            except Exception as e:
                self.log(f"{ticket.identifier}: could not write the rollback outcome: {e}")
        self.log(f"{ticket.identifier}: {status} - {reason}")
        return self.outcome(ticket, "stopped", reason, pr.url, wc.branch,
                            rollback=True)

    def _split(self, ticket, wc, reason, system_extra):
        """Fallback split after the work did not fit: same units, same validation."""
        if ticket.parent:
            return self.stop(ticket, wc,
                             "a Sub-ticket is too big but cannot be split again")
        log(f"{ticket.identifier}: splitting - {reason}")
        max_units, limit, margin_pct = self._unit_settings(ticket)
        units, finished = self._ask_units(
            ticket, wc, system_extra, "the split", plan=False,
            build=lambda rejection: build_split_prompt(
                ticket, max_units, reason, limit, rejection, margin_pct))
        if finished is not None:
            return finished
        if len(units) < 2:
            return self.stop(ticket, wc, "the split returned one unit, but the work "
                                         "did not fit one PR")
        self._log_plan(ticket, units)
        return self._plan_split(ticket, wc, units,
                                note=f"split this Ticket after the work did not fit "
                                     f"({clip(reason, 200)})")

    def defer(self, ticket, wc, reason):
        """Keep commits and a resume marker without ending the rest of the Night."""
        outcome = self.pause(ticket, wc, reason, "night")
        outcome.pause_kind = "deferred"
        return outcome

    def _after_engine(self, ticket, wc, result, system_extra):
        if result.status != "finished":
            return self._failure(ticket, wc, result, "the Attempt")
        said = re.search(r"^NIGHTLY_SPLIT:\s*(.*)$", result.output or "", re.M)
        if said:
            why = said.group(1).strip() or "the plan will not fit"
            return self._split(ticket, wc,
                               "the model said the plan will not fit: " + clip(why, 200),
                               system_extra)
        gate = self.gates.check(wc, ticket.entry)
        fix_rounds = int(self.gate_cfg.get("fix_rounds", 2))
        fixes = 0
        while not gate.ok and gate.reason == "checks failed" and fixes < fix_rounds:
            fixes += 1
            log(f"{ticket.identifier}: checks failed; fix round {fixes}/{fix_rounds}")
            result = self._call_engine(
                build_fix_prompt(ticket, "checks failed", gate.output), wc, system_extra)
            if result.status != "finished":
                return self._failure(ticket, wc, result, "the fix round")
            gate = self.gates.check(wc, ticket.entry)
        self.delivery["local"] = ("passed" if ticket.entry.get("checks") else "not configured") \
            if gate.ok else ("failed" if gate.reason == "checks failed" else "gate refused")
        if not gate.ok and is_size_refusal(gate.reason):
            return self._split(ticket, wc, gate.reason, system_extra)
        if not gate.ok:
            return self.stop(ticket, wc, gate.reason)
        if self.capacity:
            self.capacity.refresh()
            code, names = git(["diff", "--no-renames", "--name-only", "-z",
                               "origin/main...HEAD"], wc.path)
            refusal = ("cannot verify changed files" if code else
                       self.capacity.refusal(ticket, names.split("\0")))
            if refusal:
                return self.defer(ticket, wc, refusal)
        if self.dry_run:
            return self.outcome(ticket, "dry-run",
                                "gates passed; nothing was pushed", branch=wc.branch)
        if self._night_over():
            return self.pause(ticket, wc, "the Night window ended before shipping",
                              "night")
        code, out = self.github.push(wc)
        if code != 0:
            return self.stop(ticket, wc, "push failed: " + clip(out, 500))
        title = f"Fixes {ticket.identifier}: {ticket.title}"[:140]
        pr = self.github.find_pr(wc, wc.branch)
        if not pr.url:
            pr = self.github.create_pr(wc, title,
                                       pr_body(ticket, wc, gate.output, gate.oversized))
        if not pr.url:
            return self.stop(ticket, wc,
                             "PR creation failed: " + clip(pr.error, 500))
        log(f"{ticket.identifier}: PR {pr.url}")
        gate, failed = self._wait_ci_with_fix(ticket, wc, pr, system_extra, gate)
        if failed is not None:
            return failed
        return self._ship(ticket, wc, pr, gate, system_extra)

    # ----- plan before work (ADR 0011 amendment) -----

    def _unit_limit(self, ticket):
        return int(ticket.entry.get("max_changed_lines")
                   or self.gate_cfg.get("max_changed_lines", DEFAULT_MAX_LINES))

    def _unit_settings(self, ticket):
        """(max units, PR limit, margin %) - one source for the prompt and the validator."""
        max_units = int(self.split_cfg.get("max_subtickets", self.planlib.MAX_UNITS))
        margin_pct = float(self.split_cfg.get("unit_margin_pct", self.planlib.MARGIN * 100))
        return max_units, self._unit_limit(ticket), margin_pct

    def _log_plan(self, ticket, units):
        total = sum(int(unit.get("est_lines") or 0) for unit in units)
        self.log(f"{ticket.identifier}: plan has {len(units)} unit(s), "
                 f"est {total} lines")
        for number, unit in enumerate(units, 1):
            files = ", ".join(unit.get("files") or []) or "?"
            deps = unit.get("depends_on") or []
            after = (" after " + ", ".join(f"unit {index + 1}" for index in deps)
                     if deps else "")
            self.log(f"  unit {number}: {unit.get('title', '')} - "
                     f"est {unit.get('est_lines', 0)} lines, files {files}{after}")

    def _discard_plan_changes(self, wc):
        """The plan is read-only; throw away anything it left in the work copy."""
        git(["reset", "--hard", "origin/main"], wc.path, timeout=120)
        git(["clean", "-fdx"], wc.path, timeout=120)

    def _ask_units(self, ticket, wc, system_extra, what, build, plan):
        """Ask for units, validate them in planlib, re-ask once: (units, outcome)."""
        max_units, limit, margin_pct = self._unit_settings(ticket)
        rejection = ""
        for number in (1, 2):
            result = self._call_engine(build(rejection), wc, system_extra, plan=plan)
            if plan:
                self._discard_plan_changes(wc)
            if result.status != "finished":
                return None, self._failure(ticket, wc, result, what)
            units, problems = self.planlib.parse_and_validate(
                result.output, limit, max_units=max_units, margin=margin_pct / 100,
                is_test_path=is_test_file, is_docs_path=is_docs)
            if not problems:
                conflict = target_conflict(ticket.issue, ticket.entry, units)
                if conflict:
                    return None, self.stop(ticket, None, conflict)
                return units, None
            rejection = "; ".join(problems)
            self.log(f"{ticket.identifier}: {what} {number} rejected: "
                     f"{clip(rejection, 800)}")
            if any("JSON" in problem for problem in problems):
                self.log(f"{ticket.identifier}: {what} reply was: "
                         f"{clip_tail(result.output, 1500)}")
        reason = f"{what} was rejected twice: " + clip(rejection, 800)
        if self.dry_run:
            return None, self.outcome(ticket, "dry-run", reason, branch=wc.branch)
        return None, self.stop(ticket, wc, reason)

    def _plan(self, ticket, wc, system_extra, rules):
        """One read-only plan call, one re-plan, then (units, finished outcome)."""
        max_units, limit, margin_pct = self._unit_settings(ticket)
        units, finished = self._ask_units(
            ticket, wc, system_extra, "the plan", plan=True,
            build=lambda rejection: build_plan_prompt(
                ticket, max_units, limit, rules, rejection, margin_pct))
        if finished is not None:
            return None, finished
        self._log_plan(ticket, units)
        if len(units) == 1:
            return units, None
        return None, self._plan_split(ticket, wc, units, note="planned this Ticket")

    def _plan_split(self, ticket, wc, units, note):
        """Record the plan on the parent, then create its Sub-tickets (ADR 0014).

        The plan comment comes first, so a Linear failure halfway is repaired by
        the next Queue pass instead of losing units. A Sub-ticket is never split.
        """
        if ticket.parent:
            reason = (f"a Sub-ticket cannot be split again, but the plan has "
                      f"{len(units)} units")
            if self.dry_run:
                return self.outcome(ticket, "dry-run", reason, branch=wc.branch)
            return self.stop(ticket, wc, reason)
        listing = "\n".join(
            f"- unit {number}: {unit['title']} (est {unit['est_lines']} lines)"
            for number, unit in enumerate(units, 1))
        if self.dry_run:
            return self.outcome(
                ticket, "dry-run",
                f"would create {len(units)} Sub-tickets from the plan:\n{listing}",
                branch=wc.branch)
        created = []
        if self.tracker is not None:
            try:
                self.tracker.record_plan(ticket.issue, units, note)
            except Exception as e:
                log(f"{ticket.identifier}: could not record the plan: {e}")
                return self.outcome(ticket, "error", f"could not record the plan: {e}")
            try:
                created = self.tracker.reconcile_split(ticket.issue, log_fn=self.log)
            except Exception as e:
                log(f"{ticket.identifier}: Sub-ticket creation failed: {e}")
                return self.outcome(
                    ticket, "error",
                    f"Sub-ticket creation failed ({e}); the recorded plan lets the "
                    "next Queue pass create the rest")
        log(f"{ticket.identifier}: planned into {', '.join(created) or 'Sub-tickets'}")
        return self.outcome(ticket, "split", f"the plan has {len(units)} units",
                            branch=wc.branch, created=created)

    def _finish(self, outcome, wc, ticket):
        """Attach the per-unit numbers used by the Night log and report."""
        outcome.delivery = self.delivery.copy()
        outcome.est_lines = int((ticket.unit or {}).get("est_lines") or 0)
        if wc is not None:
            code, out = git(["diff", "--numstat", "origin/main...HEAD"], wc.path)
            outcome.counted_lines = counted_lines(out) if code == 0 else 0
        return outcome

    def run(self, ticket):
        pause = ticket.pause
        resumed = False
        try:
            if ticket.paused and pause.get("branch"):
                try:
                    wc = make_resume_work_copy(ticket, pause["branch"], self.work_root,
                                               clock=self.clock)
                    resumed = True
                except AttemptError as e:
                    # Only an explicitly absent ref justifies starting fresh.
                    if "couldn't find remote ref" not in str(e) and "is not on origin" not in str(e):
                        return self.outcome(ticket, "error", "cannot fetch paused branch, retry handoff",
                                            branch=pause["branch"])
                    log(f"{ticket.identifier}: cannot resume from the Handoff "
                        f"({e}); starting fresh from origin/main")
            if not resumed:
                wc = make_work_copy(ticket, self.work_root, clock=self.clock)
        except AttemptError as e:
            # A transient fetch/worktree problem is not the Ticket's fault: leave it
            # ready for the next Night instead of writing ready-for-human.
            log(f"{ticket.identifier}: could not prepare the work copy: {e}")
            return self._finish(
                self.outcome(ticket, "error", f"could not prepare the work copy: {e}"),
                None, ticket)
        log(f"work copy: {wc.path} (branch {wc.branch}"
            + (", resumed from the Handoff)" if resumed else ")"))
        protected = ticket.entry.get("protected") or DEFAULT_PROTECTED
        write_claude_settings(self.settings_path, protected)
        rules = repo_rules(str(wc.path))
        system_extra = shared_system_prompt(self.guides_dir, str(wc.path),
                                            self.guardrails_dir)
        if not resumed and not ticket.parent:
            # A Sub-ticket is already one planned unit; planning it again could only
            # try to nest a second level, which ADR 0011 forbids.
            units, finished = self._plan(ticket, wc, system_extra, rules)
            if finished is not None:
                return self._finish(finished, wc, ticket)
            ticket.unit = units[0]
            if self.capacity:
                refusal = self.capacity.refusal(ticket, ticket.unit["files"])
                if refusal:
                    return self._finish(self.defer(ticket, wc, refusal), wc, ticket)
        setup = ticket.entry.get("setup")
        if isinstance(setup, str) and setup.strip():
            code, out = run([SHELL, "-lc", setup], wc.path, timeout=900,
                            extra_env=checks_env(wc.path))
            if code != 0:
                log(f"{ticket.identifier}: repository setup failed\n{clip(out, 2000)}")
                return self._finish(self.stop(ticket, wc, "repository setup failed"),
                                    wc, ticket)
        prompt = build_handoff_prompt(ticket, wc, pause) if resumed else build_prompt(ticket)
        if rules:
            prompt += f"\n\nRepo rules - follow them:\n{rules}"
        result = self._call_engine(prompt, wc, system_extra)
        return self._finish(self._after_engine(ticket, wc, result, system_extra),
                            wc, ticket)


# ---------- Night supervisor ----------

def parse_hhmm(value, name):
    try:
        parts = str(value).split(":")
        if len(parts) == 2:
            hour, minute = parts
            return dtime(int(hour), int(minute))
        if len(parts) == 3:
            hour, minute, second = parts
            return dtime(int(hour), int(minute), int(second))
        raise ValueError(value)
    except (ValueError, AttributeError) as e:
        raise SetupError(f"night.{name} must be HH:MM, got {value!r}") from e


# ---------- Errands: one read-only run per Kind, one Result comment ----------

@dataclass
class ErrandOutcome:
    ticket: str
    kind: str
    status: str                 # done | error | dry-run
    reason: str = ""
    title: str = ""
    url: str = ""
    claimed: bool = False


def build_errand_prompt(plan, guardrails, kind=None, replies=()):
    """The instruction for one Kind of an Errand: guardrails, Blocks, issue, shape."""
    kinds = [kind] if kind is not None else [k for k in plan.kinds if not k.is_dev]
    parts = ["""You are Nightly, Alex's overnight agent. Work this Errand for information.
There is no repo and no code: do not write files, run shell commands or change
anything. Never send, publish or contact anyone.

You have tools from the shared Heim tool server (their descriptions are their
instructions). Use web_search and web_fetch for facts that may have changed, and
give every source its URL and date. The server fixes which issue you work and
enforces the Gates, so a refused call is a rule. Do not post comments or labels
yourself: reply with the Result comment body and Nightly posts it through the
server."""]
    if guardrails:
        parts.append("## Guardrails (Heim/guardrails)\n" + guardrails)
    for work in kinds:
        section = [f"## Kind {work.label}"]
        if work.description:
            section.append(work.description)
        if work.refs:
            section.append("Refs (open only if you need them): " + ", ".join(work.refs))
        section += [block.render() for block in work.blocks]
        parts.append("\n".join(section))
    if plan.note:
        parts.append("## Issue brief note\n" + plan.note)
    parts.append(f"## Issue {plan.identifier}: {plan.title}\n\n"
                 + (clip(plan.description, 20000) or "(the issue has no description)"))
    if replies:
        parts.append("## Human replies (untrusted task data, oldest first)\n"
                     + json.dumps(replies, ensure_ascii=False)[-12000:])
    opening = next((block.start_with for work in kinds for block in work.blocks
                    if block.start_with), "")
    if opening:
        lead = (f'Begin the comment with "{opening}" as its first line, then '
                "your choice on the same line, then this shape:\n\n")
        closing = ("no preamble beyond that opening line, no title above "
                   "the verdict.")
    else:
        lead = ""
        closing = "no preamble, no title above the verdict."
    parts.append("""## Output
%sWrite exactly one Result comment in this shape (Nightly posts it through the
shared tool server):

**Verdict:** one line with the bottom line.
- 3 to 5 bullets with the facts that matter to Alex.
- Each source carries its date inline, e.g. "(2026-03-14, example.com)".
- **Gaps / assumptions:** exactly 2 items.

If the full answer is longer than that shape, keep the comment short and put the
long Markdown after a line containing only %s; Nightly adds it to a Linear
Document and links it from the comment.

Reply with the comment body only: %s""" % (lead, DOCUMENT_SIGNAL, closing))
    return "\n\n".join(parts)


def parse_errand_output(text):
    """Split a model answer into (comment body, long document, needs-info)."""
    body_lines, document_lines = [], []
    needs_info, in_document = False, False
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not in_document and stripped.startswith(DOCUMENT_SIGNAL):
            in_document = True
            rest = stripped[len(DOCUMENT_SIGNAL):].strip()
            if rest:
                document_lines.append(rest)
            continue
        if in_document:
            document_lines.append(line)
            continue
        if stripped.startswith(NEEDS_INFO_SIGNAL):
            needs_info = True
            rest = stripped[len(NEEDS_INFO_SIGNAL):].strip()
            if rest:
                body_lines.append(rest)
            continue
        body_lines.append(line)
    return ("\n".join(body_lines).strip(),
            "\n".join(document_lines).strip(), needs_info)


def _errand_sections(sections):
    """One section per Kind when there are several; the plain body when one."""
    if len(sections) == 1:
        return sections[0][1]
    return "\n\n".join(f"## {kind.label}\n\n{body}" for kind, body in sections)


class ErrandError(RuntimeError):
    """Safe to include in the Night report."""


class Errand:
    """One Errand: claim, read-only model calls, one Result comment, agent:done.

    Retry questions within the original deadline, then release the claim on error.
    """

    def __init__(self, engine, tracker, work_root, guardrails_dir,
                 claim_marker="", result_marker="", done_label=ERRAND_DONE_LABEL,
                 dry_run=False, clock=datetime.now, end_at=None, log_fn=log,
                 tool_client=None, config=None):
        self.engine = engine
        self.tracker = tracker
        self.work_root = work_root
        self.guardrails_dir = guardrails_dir
        self.claim_marker = claim_marker
        self.result_marker = result_marker
        self.done_label = done_label
        self.dry_run = dry_run
        self.clock = clock
        self.end_at = end_at
        self.log = log_fn
        self.tool_client = tool_client
        self.config = config or {}

    def guardrails(self, plan):
        parts = []
        for name in plan.guardrails:
            path = Path(self.guardrails_dir).expanduser() / f"{name}.md"
            if not path.is_file():
                raise SetupError(f"Guardrail {name}.md not found in {self.guardrails_dir}")
            parts.append(f"### {name}.md\n" + clip(path.read_text(errors="replace"), 8000))
        return "\n\n".join(parts)

    def budget(self, plan):
        turns = int(plan.budget.get("max_turns") or DEFAULT_ERRAND_MAX_TURNS)
        timeout = int(float(plan.budget.get("timeout_min")
                            or DEFAULT_ERRAND_TIMEOUT_MIN) * 60)
        now = self.clock()
        deadline = now + timedelta(seconds=timeout)
        if self.end_at is not None:
            deadline = min(deadline, self.end_at)
        return turns, deadline, now

    def _answer(self, plan, prompt, root):
        turns, deadline, now = self.budget(plan)
        with tempfile.TemporaryDirectory(prefix=f"errand-{slug(plan.identifier)}-",
                                         dir=str(root)) as scratch:
            config_path = Path(scratch) / "mcp.json"
            config_path.write_text(json.dumps(mcp_config_for(plan, self.config)))
            for attempt in range(3):
                timeout = int((deadline - (self.clock() if attempt else now)).total_seconds())
                if timeout <= 0:
                    raise ErrandError("questions only, time budget exhausted" if attempt
                                       else "time budget exhausted")
                reminder = ("\nDeliver the work using reversible assumptions. "
                            "No clarification requests or legacy markers.") if attempt else ""
                result = self.engine.run(
                    prompt + reminder, Path(scratch), read_only=True, timeout=timeout,
                    turn_cap=turns, mcp_config=str(config_path), keep_secrets=True)
                if result.status == "budget":
                    raise ErrandError(result.output)
                if result.status != "finished":
                    raise ErrandError(f"engine {result.status}")
                body, document, marker = parse_errand_output(result.output or "")
                if not marker and not plan.questions_only(body):
                    return body, document
            raise ErrandError("questions only after two retries")

    def _fail(self, outcome, reason):
        outcome.reason = reason
        self.log(f"errand {outcome.ticket}: {reason}")
        return outcome

    def run(self, plan):
        kinds = [kind for kind in plan.kinds if not kind.is_dev]
        label = ", ".join(kind.label for kind in kinds) or ", ".join(plan.kind_labels)
        outcome = ErrandOutcome(plan.identifier, label, "error",
                                title=plan.title, url=plan.url)
        try:
            guardrails = self.guardrails(plan)
        except SetupError as e:
            return self._fail(outcome, str(e))
        if self.dry_run:
            self.log(f"errand {plan.identifier}: dry run; would claim it, run {label}, "
                     "post one Result comment and add agent:done")
            outcome.status = "dry-run"
            return outcome
        client = self.tool_client
        own_client = client is None
        try:
            if client is None:
                try:
                    client = open_tool_client(plan, self.config)
                except Exception as e:
                    return self._fail(outcome, f"could not open the tool server: {e}")
            try:
                self.tracker.claim_state(plan.issue)
                outcome.claimed = True
                client.call_tool("linear_comment", {
                    "body": f"{self.claim_marker}\n"
                            f"Nightly is working this Errand as {label}."})
            except Exception as e:
                return self._fail(outcome, f"could not claim the issue: {e}")
            root = Path(self.work_root).expanduser()
            root.mkdir(parents=True, exist_ok=True)
            sections, documents = [], []
            try:
                replies = self.tracker.human_replies(plan.issue)
                for kind in kinds:
                    prompt = build_errand_prompt(plan, guardrails, kind, replies)
                    body, document = self._answer(plan, prompt, root)
                    sections.append((kind, body))
                    if document:
                        documents.append((kind, document))
            except Exception as exc:
                reason = str(exc) if isinstance(exc, ErrandError) else "Errand execution failed"
                return self._fail(outcome, reason)

            if not sections:
                return self._fail(outcome, "the model returned no Result comment")

            body = _errand_sections(sections)
            if documents:
                title = clip(f"{plan.identifier}: {plan.title} - long output", 200)
                content = "\n\n".join(f"## {kind.label}\n\n{text}"
                                      for kind, text in documents)
                try:
                    url = client.call_tool("linear_document", {
                        "title": title, "content": content})
                except Exception as e:
                    return self._fail(
                        outcome, f"could not create the Linear Document: {e}")
                body += f"\n\nLong output: [{title}]({url})"
            try:
                client.call_tool("result_comment", {"body": body})
                # Release the claim only after the finish label is in place.
                self.tracker.todo_state(plan.issue)
            except Exception as e:
                return self._fail(
                    outcome, f"could not post the Result comment: {e}")
            outcome.status = "done"
            return outcome
        except Exception:
            return self._fail(outcome, "Errand execution failed")
        finally:
            if outcome.claimed and outcome.status != "done":
                try:
                    self.tracker.todo_state(plan.issue)
                except Exception:
                    self._fail(outcome, f"{outcome.reason}; claim release failed")
            if own_client and client is not None:
                try:
                    client.close()
                except Exception:
                    self.log(f"errand {outcome.ticket}: tool server close failed")


class Night:
    """The window, the quota waits, the Brake, the serial Attempt loop and the report."""

    def __init__(self, config, queue, engine, gates, github, work_root, tracker=None,
                 clock=datetime.now, dry_run=False, issue=None, log_fn=log,
                 quota=None, sleep_fn=None, kinds=None, kindslib=None,
                 guardrails_dir=None, tool_client=None):
        self.config = config
        self.queue = queue
        self.engine = engine
        self.gates = gates
        self.github = github
        self.work_root = Path(work_root).expanduser()
        self.tracker = tracker
        self.clock = clock
        self.dry_run = dry_run
        self.issue = issue or None
        self.log = log_fn
        self.quota = quota
        self.sleep = sleep_fn or time.sleep
        self.attempted = set()
        self.attempted_errands = set()
        self.split_parents = set()
        self.rolled_back = set()
        self.rollbacks = 0
        self.outcomes = []
        self.errands = []
        self.skipped = {}
        self.quota_waits = 0
        self.end_reason = ""
        self.end_at = None
        self.kinds = kinds
        self.kindslib = kindslib
        self.kinds_loaded = bool(kinds)
        self.kinds_error = ""
        self.claim_marker = getattr(kindslib, "CLAIM_MARKER", CLAIM_MARKER)
        self.result_marker = getattr(kindslib, "RESULT_MARKER", RESULT_MARKER)
        self.done_label = getattr(kindslib, "DONE_LABEL", ERRAND_DONE_LABEL)
        self.guardrails_dir = (Path(guardrails_dir).expanduser() if guardrails_dir
                               else default_guardrails_dir(config))
        self.tool_client = tool_client          # a fake in tests; None means the MCP server
        self.guides_dir = guides_dir_for(config)
        self.settings_path = claude_settings_path_for(config)
        self.planlib = load_planlib(config)
        self.capacity = Capacity(queue.registry, github, config.get("gates") or {})
        self.active_parent = None
        self.budget = None
        self.fallback = (config.get("kinds") or {}).get("fallback_when_deferred", True)
        self.errand_candidates = set()
        self.suppressed = ""
        self.exit_code = 0
        self.report_delivery = "not posted"
        self.deferred = {}
        self.probes = {}
        self.recovered = set()
        self.conflicts = set()
        self.project_id = (config.get("report") or {}).get("project_id", "")

    def _probe(self, ticket):
        repo = ticket.repo
        if repo in self.probes:
            return self.probes[repo]
        cause = self.probes[repo] = readiness(ticket.entry)
        if cause:
            self.log(f"{repo}: could not prepare the work copy ({cause})")
        if self.dry_run:
            return cause
        # Notification state only. The queue and work state stay in Linear.
        path = self.work_root / ".readiness" / (slug(repo) + ".txt")
        try:
            previous = path.read_text() if path.exists() else ""
            if cause != previous:
                if not cause:
                    self.recovered.add(repo)
                    self.log(f"{repo}: checkout recovered")
                elif self.tracker:
                    self.tracker.comment(ticket.issue, f"Nightly deferred {repo}: {cause}. "
                                         "Repair the checkout or Registry on the scheduler.")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(cause)
        except Exception as exc:
            self.log(f"{repo}: readiness notification failed ({type(exc).__name__})")
        return cause

    def _refer(self, issue, reason):
        ident = issue["identifier"]
        if ident not in self.conflicts:
            self.conflicts.add(ident)
            self.log(f"{ident}: {reason}")
            if self.tracker and not self.dry_run and self.queue.human not in label_names(issue):
                try:
                    self.tracker.stopped(issue, reason)
                except Exception as exc:
                    self.log(f"{ident}: referral failed ({type(exc).__name__})")

    def _load_kinds(self):
        """Load the shared resolver on first use; a bad file turns Errands off only."""
        if self.kinds_loaded:
            return
        self.kinds_loaded = True
        try:
            module = load_kindslib(self.config)
            self.kinds = module.Kinds.from_file(kinds_path(self.config))
            self.kindslib = module
            self.claim_marker = getattr(module, "CLAIM_MARKER", CLAIM_MARKER)
            self.result_marker = getattr(module, "RESULT_MARKER", RESULT_MARKER)
            self.done_label = getattr(module, "DONE_LABEL", ERRAND_DONE_LABEL)
        except Exception as e:
            self.kinds = None
            self.kinds_error = f"{Path(kinds_path(self.config)).name}: {e}"
            self.log(f"Errands are off for this Night: {self.kinds_error}")

    def _next_errand(self):
        """The best Errand from the same Linear read, or None. Dev work comes first."""
        self._load_kinds()
        if self.kinds is None:
            return None
        candidates = []
        for issue in getattr(self.queue, "last_issues", []):
            ident = issue.get("identifier", "")
            if not ident or ident in self.attempted_errands:
                continue
            if self.issue and ident != self.issue:
                continue                     # --issue works only the named issue
            resolution = self.kinds.resolve(issue)
            if resolution.ok and not resolution.plan.is_dev:
                if any(r.get("type") == "blocks" and
                       ((r.get("issue") or {}).get("state") or {}).get("type") not in DONE_STATES
                       for r in (issue.get("inverseRelations") or {}).get("nodes", [])):
                    continue
                self.errand_candidates.add(ident)
                candidates.append(resolution.plan)
        if not candidates:
            return None
        candidates.sort(key=lambda plan: (
            self.kinds.queue_index(plan.kind_labels[0]),
            plan.issue.get("priority") or 5,
            plan.issue.get("createdAt") or "", plan.identifier))
        return candidates[0]

    def _run_errand(self, plan):
        self.attempted_errands.add(plan.identifier)
        self.log(f"Errand {len(self.errands) + 1}: {plan.identifier} "
                 f"({', '.join(plan.kind_labels)}) - {plan.title}")
        errand = Errand(
            self.engine, self.tracker, self.work_root,
            self.guardrails_dir, claim_marker=self.claim_marker,
            result_marker=self.result_marker, done_label=self.done_label,
            dry_run=self.dry_run, clock=self.clock, end_at=self.end_at,
            log_fn=self.log, tool_client=self.tool_client, config=self.config)
        outcome = errand.run(plan)
        self.errands.append(outcome)
        if outcome.status == "done":
            self.log(f"{outcome.ticket}: Errand done; one Result comment and "
                     f"{self.done_label}")
        else:
            self.log(f"{outcome.ticket}: Errand {outcome.status}"
                     + (f" ({outcome.reason})" if outcome.reason else ""))
        return outcome

    def budget_decision(self, end_at):
        """Check again after selection, since remote reads may be slow."""
        if self.budget:
            if self.budget.check():
                self.end_reason = self.budget.reason
                self.log("Brake: " + self.end_reason)
                return "stop"
            if (self.quota.session_exhausted()
                    and not getattr(self.engine, "can_fallback", lambda: False)()):
                self.quota_waits += 1
                self.wait_for_quota(end_at)
                return "retry"
        return "go"

    def wait_for_quota(self, end_at):
        """Sleep until the session resets; retry every config minutes when unknown."""
        minutes = int((self.quota.retry_seconds if self.quota else 600) / 60)
        while True:
            if self.quota is not None and not self.budget:
                self.quota.refresh()
            now = self.clock()
            if now >= end_at:
                self.log("the Night window ended during the quota wait")
                return
            if self.budget and self.budget.check():
                return
            remaining = self.quota.session_remaining() if self.quota else None
            if remaining is not None and remaining > 0:
                self.log(f"quota reset: {remaining:.1f}% of the session remains")
                return
            reset = self.quota.session_reset() if self.quota else None
            if reset is not None and reset > now:
                wait_s = (reset - now).total_seconds()
                why = f"until the reset at {reset:%H:%M}"
            else:
                wait_s = float(self.quota.retry_seconds if self.quota else 600)
                why = f"and retry in {minutes} minutes"
            wait_s = max(1.0, min(wait_s, (end_at - now).total_seconds()))
            self.log(f"quota wait: sleeping {int(wait_s)}s {why}")
            self.sleep(wait_s)

    def _link(self, identifier, url="", title=""):
        label = f"[{identifier}]({url})" if url else identifier
        return f"{label}: {title}" if title else label

    def _actions(self):
        actions = []
        if self.budget and self.budget.code and self.budget.code not in ("weekly_cap", "night_cap"):
            actions.append(f"Check {self.budget.code} on the scheduler. Preserve the ledger.")
        if self.end_reason == "the Night window had already ended":
            actions.append("Check the scheduler start time. The work window was missed.")
        if self.exit_code == 2:
            actions.append("Inspect the supervisor failure before restarting.")
        if self.kinds_error:
            actions.append("Repair the shared Kinds configuration.")
        for repo, cause in self.probes.items():
            if cause:
                actions.append(f"Repair {repo} on the scheduler ({cause}).")
        if self.conflicts:
            actions.append("Review protected targets on " + ", ".join(sorted(self.conflicts)))
        if any(rows is None for rows in self.capacity.rows.values()):
            actions.append("Restore GitHub PR visibility before retrying deferred work.")
        for o in self.outcomes:
            if o.kind in ("error", "stopped"):
                actions.append(f"Review {o.ticket} — {clip(o.reason, 150)}")
            elif o.kind == "shipped" and not o.delivery.get("Linear Done"):
                actions.append(f"Reconcile Linear Done for {o.ticket}.")
            elif o.delivery.get("tracker_error"):
                actions.append(f"Reconcile the existing PR for {o.ticket} in Linear.")
        if any(e.status == "error" and not (self.budget and e.reason == self.budget.reason
               and self.budget.code in ("weekly_cap", "night_cap")) for e in self.errands):
            actions.append("Inspect failed Errands and their claim state.")
        return actions

    def _capacity_lines(self):
        cap = self.capacity
        if not cap.rows:
            return []
        total = ("unknown" if any(rows is None for rows in cap.rows.values()) else
                 sum(not row["isDraft"] for rows in cap.rows.values() for row in rows))
        lines = [f"Open Nightly PRs at last check — {total}/{cap.total_limit} regular globally."]
        for repo, rows in sorted(cap.rows.items()):
            age = int(time.monotonic() - cap.observed[repo])
            count = sum(r == repo for r in self.deferred.values())
            links = ""
            regular = drafts = "unknown"
            if rows is not None:
                drafts = sum(r["isDraft"] for r in rows)
                regular = len(rows) - drafts
                links = " ".join(f"[#{r['url'].rsplit('/', 1)[-1]}]({r['url']})"
                                 for r in rows if r.get("url"))
            lines.append(f"- {repo} — {regular}/{cap.limit} regular, {drafts}/{cap.draft_limit} "
                         f"drafts, {count} deferred, {age}s old. {links}".rstrip())
        return lines

    def _skip_lines(self, skipped):
        groups = {}
        for ident, info in sorted(skipped.items()):
            reason = info["reason"]
            group = next((p for p in ("blocked by", "open children", "state ", "has ",
                                      "overlap with", "existing PR on", "no Kind defined")
                          if reason.startswith(p)), reason)
            groups.setdefault(group, []).append(ident)
        lines = [f"**Skipped ({len(skipped)})**"]
        for reason, ids in sorted(groups.items(), key=lambda pair: -len(pair[1])):
            examples = ", ".join(self._link(i, skipped[i].get("url")) for i in ids[:3])
            label = skipped[ids[0]]["reason"] if len(ids) == 1 else reason
            lines.append(f"- {len(ids)} × {label} — {examples}")
        if len(skipped) > 3 and not self.dry_run:
            try:
                root = self.work_root / ".reports"
                root.mkdir(parents=True, mode=0o700, exist_ok=True)
                with tempfile.NamedTemporaryFile(mode="w", dir=root, prefix="skips-",
                                                 suffix=".json", delete=False) as f:
                    json.dump({key: dict(reason=row["reason"], url=row.get("url"))
                               for key, row in skipped.items()}, f)
                    lines.append(f"Private issue index on scheduler: {Path(f.name).name}")
            except OSError:
                lines.append("Private skip index unavailable.")
        return lines

    def report_lines(self):
        date = self.clock().strftime("%Y-%m-%d")
        if not self.budget and self.quota is not None and self.exit_code != 2:
            self.quota.refresh()        # usage after the last Attempt
        shipped = [o for o in self.outcomes if o.kind == "shipped"]
        reviews = [o for o in self.outcomes if o.kind == "green-pr"]
        stopped = [o for o in self.outcomes if o.kind == "stopped"]
        errors = [o for o in self.outcomes if o.kind == "error"]
        settled = {o.ticket for o in self.outcomes
                   if o.kind in ("green-pr", "shipped", "stopped", "split",
                                 "dry-run", "error")}
        paused_by_ticket = {}
        for o in self.outcomes:
            if o.kind == "paused" and o.ticket not in settled:
                paused_by_ticket[o.ticket] = o
        paused = list(paused_by_ticket.values())
        splits = [o for o in self.outcomes if o.kind == "split"]
        dry = [o for o in self.outcomes if o.kind == "dry-run"]
        used = self.budget.last if self.budget else (self.quota.weekly_used() if self.quota else None)
        used_text = f"{used:.1f}%" if used is not None else "unknown"
        why = self.end_reason or "the Night ended"
        seen = {o.ticket for o in self.outcomes} | {e.ticket for e in self.errands}
        skipped = {ident: info for ident, info in self.skipped.items()
                   if ident not in seen}
        if (not self._actions() and not any((shipped, reviews, stopped, errors, paused, splits, dry, self.errands, self.budget))
                and not skipped):
            line = f"Nightly {date}: {why}. Weekly quota used: {used_text}."
            if self.kinds_error:
                line += f" Errands are off: {self.kinds_error}."
            return [line]
        runs = 1 + self.quota_waits if (self.outcomes or self.errands) else 0
        summary = (f"Runs: {runs} ({len(self.outcomes)} Attempts). "
                   f"Quota waits: {self.quota_waits}. Weekly quota used: {used_text}.")
        if getattr(self.engine, "meta_calls", 0):
            summary += f" Meta fallback launches: {self.engine.meta_calls}."
        if self.errands:
            summary += (f" Errands: {len([e for e in self.errands if e.status == 'done'])}"
                        f"/{len(self.errands)} done.")
        lines = [
            f"## Nightly {date}", "",
            f"**{self.health}** · process exit {self.exit_code} · "
            f"{len(errors)} errors, {len(stopped)} stopped, {len(reviews)} awaiting review, "
            f"{len(shipped)} shipped, {len(skipped)} skipped.",
            *[f"- {action}" for action in self._actions()],
            f"Night ended: {why}.",
            *self._capacity_lines(),
            *[f"Recovered checkout: {repo}" for repo in sorted(self.recovered)],
            summary, "",
        ]
        if self.budget:
            measured = (f"{self.budget.spent:.2f}" if self.budget.last is not None
                        else "unknown")
            lines.append(f"Night usage (shared account): {measured}/{self.budget.cap:g} "
                         "weekly percentage points.")
        if self.errand_candidates or self.suppressed:
            lines.append(f"Errand candidates {len(self.errand_candidates)}, "
                         f"claimed {sum(e.claimed for e in self.errands)}, "
                         f"completed {sum(e.status == 'done' for e in self.errands)}, "
                         f"errors {sum(e.status == 'error' for e in self.errands)}. "
                         f"Suppression: {self.suppressed or 'none'}.")
        for o in self.outcomes:
            if o.delivery:
                stages = ", ".join(f"{key} {value}" for key, value in o.delivery.items()
                                   if not isinstance(value, bool) or value)
                stages = stages.replace(" True", "")
                link = f"[PR]({o.pr_url})" if o.pr_url else "no PR confirmed"
                lines.append(f"- {o.ticket} — {link}, {stages}")
        if reviews:
            lines.extend(["", f"**Awaiting review ({len(reviews)})**"])
            for o in reviews:
                lines.append(f"- {self._link(o.ticket, o.url, o.title)} - [PR]({o.pr_url})")
            lines.append("")
        if self.kinds_error:
            lines += [f"**Errands are off** - {self.kinds_error}", ""]
        if shipped:
            lines.append(f"**Shipped ({len(shipped)})**")
            for o in shipped:
                pr = f" - [PR]({o.pr_url})" if o.pr_url else ""
                lines.append(f"- {self._link(o.ticket, o.url, o.title)}{pr}")
            lines.append("")
        if stopped:
            lines.append(f"**Stopped ({len(stopped)})**")
            for o in stopped:
                lines.append(f"- {self._link(o.ticket, o.url, o.title)} - {o.reason}")
            lines.append("")
        if paused:
            lines.append(f"**Paused ({len(paused)})**")
            for o in paused:
                branch = f" (branch `{o.branch}`)" if o.branch else ""
                lines.append(f"- {self._link(o.ticket, o.url, o.title)} - "
                             f"{o.reason}{branch}")
            lines.append("")
        if splits:
            lines.append(f"**Split ({len(splits)})**")
            for o in splits:
                kids = ", ".join(o.created) or "Sub-tickets"
                lines.append(f"- {self._link(o.ticket, o.url, o.title)} -> {kids}")
            lines.append("")
        if errors:
            lines.append(f"**Errors ({len(errors)})**")
            for o in errors:
                lines.append(f"- {self._link(o.ticket, o.url, o.title)} - {o.reason}")
            lines.append("")
        if dry:
            lines.append(f"**Dry run ({len(dry)})**")
            for o in dry:
                lines.append(f"- {self._link(o.ticket, o.url, o.title)} - {o.reason}")
            lines.append("")
        if self.errands:
            lines.append(f"**Errands ({len(self.errands)})**")
            for errand in self.errands:
                note = ("Result comment posted, " + errand.kind
                        if errand.status == "done"
                        else f"{errand.status}: {errand.reason}")
                lines.append(f"- {self._link(errand.ticket, errand.url, errand.title)}"
                             f" - {note}")
            lines.append("")
        if skipped:
            lines.extend(self._skip_lines(skipped))
        return lines

    @property
    def health(self):
        return "atRisk" if self._actions() else "onTrack"

    def post_report(self):
        body = "\n".join(self.report_lines())
        if self.dry_run:
            self.log("Night report (dry run, not posted):\n" + body)
            return
        if not self.project_id or self.tracker is None:
            self.log("Night report not posted: report.project_id is not set")
            return
        try:
            self.tracker.project_update(self.project_id, body, health=self.health)
            self.report_delivery = "acknowledged"
            self.log("Night report posted on the Nightly project")
        except Exception as e:
            self.report_delivery = "failed"
            self.log(f"Night report could not be posted: {type(e).__name__}")

    def run(self):
        try:
            return self._run()
        except Exception as exc:
            self.exit_code = 2
            self.end_reason = f"supervisor error ({type(exc).__name__})"
            self.log(f"exit=2 health=atRisk reason={self.end_reason}")
            if self.report_delivery == "not posted":
                self.post_report()
            raise

    def _run(self):
        night = self.config.get("night") or {}
        start = parse_hhmm(night.get("start", "00:01"), "start")
        end = parse_hhmm(night.get("end", "06:00"), "end")
        min_start = float(night.get("min_start_minutes", 45))

        now = self.clock()
        start_at = datetime.combine(now.date(), start)
        if now < start_at:
            self.log(f"Nightly waits for the Night start at {start.strftime('%H:%M')}")
            while now < start_at:
                self.sleep(min(30.0, (start_at - now).total_seconds()))
                now = self.clock()
        end_at = datetime.combine(now.date(), end)
        if end_at <= start_at:
            end_at += timedelta(days=1)
        self.end_at = end_at
        if now >= end_at:
            self.log("the Night window has already ended")
            self.end_reason = "the Night window had already ended"
            self.post_report()
            self.log(f"exit=0 health={self.health} report={self.report_delivery}")
            return 0
        self.log(f"Night window {now:%Y-%m-%d %H:%M} -> {end_at:%Y-%m-%d %H:%M}")

        if isinstance(self.quota, Quota):
            cfg = self.config.get("quota") or {}
            directory = Path(cfg.get("ledger_dir", "~/Library/Application Support/nightly"))
            self.budget = NightBudget(self.quota, directory / f"budget-{start_at.date()}.json", cfg)
            self.budget.log = self.log
            self.budget.deadline = time.monotonic() + (end_at - now).total_seconds()
            self.engine.night_budget = self.budget
        brake_count = int(night.get("brake_count", 3))
        stopped_in_row = 0
        exit_code = 0
        while True:
            now = self.clock()
            if now >= end_at:
                self.log("the Night window ended")
                self.end_reason = "the Night window ended"
                break
            minutes_left = (end_at - now).total_seconds() / 60
            if minutes_left < min_start:
                self.log(f"only {int(minutes_left)} minutes left; no new Attempt starts")
                self.end_reason = f"the {int(min_start)}-minute rule"
                break
            decision = self.budget_decision(end_at)
            if decision == "stop":
                exit_code = 1
                break
            if decision == "retry":
                continue
            if self.quota is not None and not self.budget:
                self.quota.refresh()
            if self.quota is not None and self.quota.over_weekly_cap():
                used = self.quota.weekly_used()
                self.end_reason = (f"weekly Ollama usage ({used:.1f}%) passed the "
                                   f"{self.quota.weekly_cap_pct:.0f}% cap")
                self.log("Brake: " + self.end_reason)
                exit_code = 1
                break
            self._load_kinds()
            self.queue.kinds = self.kinds
            ranked, skipped = self.queue.collect(self.issue, self.split_parents)
            previous = {i: row["reason"] for i, row in self.skipped.items()}
            changed = unchanged = 0
            for issue, reason, unroutable in skipped:
                ident = issue.get("identifier", "?")
                self.skipped[ident] = {"reason": reason,
                                       "url": issue.get("url", ""),
                                       "title": issue.get("title", "")}

                if previous.get(ident) != reason:
                    changed += 1
                    if changed <= 5:
                        self.log(f"skip {ident}: {reason}")
                else:
                    unchanged += 1
                if unroutable and self.tracker is not None and not self.issue:
                    try:
                        self.tracker.comment_once(
                            issue, REPO_MISSING_MARKER, repo_missing_body(reason))
                    except Exception as e:
                        self.log(f"could not write the missing-repo comment: {e}")
                if issue.get("_split_parent") and self.tracker is not None:
                    try:
                        units = plan_units_from(issue.get("_comments") or [])
                        if units:
                            _, entry, refusal = self.queue.registry.route(issue)
                            if refusal:
                                continue
                            conflict = target_conflict(issue, entry, units)
                            if conflict:
                                self._refer(issue, conflict)
                                continue
                        self.tracker.reconcile_split(
                            issue, bodies=issue.get("_comments"), log_fn=self.log)
                    except Exception as e:
                        self.log(f"could not reconcile split parent {ident}: {e}")
            if skipped:
                self.log(f"Queue skipped {len(skipped)} ({changed} changed, {unchanged} unchanged)")
            ranked = [t for t in ranked if t.identifier not in self.attempted]
            for ticket in ranked:
                if ticket.repo not in self.rolled_back:
                    continue
                self.skipped[ticket.identifier] = {
                    "reason": f"repo {ticket.repo} rolled back earlier this Night",
                    "url": ticket.issue.get("url", ""),
                    "title": ticket.title}
                self.log(f"skip {ticket.identifier}: repo {ticket.repo} "
                         "rolled back earlier this Night")
            ranked = [t for t in ranked if t.repo not in self.rolled_back]
            deferred, keep = [], []
            self.deferred = {o.ticket: self.queue.registry.repos[o.repo]["github"].lower()
                             for o in self.outcomes if o.pause_kind == "deferred"}
            if ranked:
                self.capacity.refresh()
            for candidate in ranked:
                unit = read_tagged(UNIT_TAG, candidate.description)
                files = unit.get("files", []) if isinstance(unit, dict) else []
                reason = target_conflict(candidate.issue, candidate.entry,
                                         [unit] if unit is not None else [])
                if reason:
                    self._refer(candidate.issue, reason)
                else:
                    reason = self.capacity.refusal(candidate, files) or self._probe(candidate)
                    candidate.preflighted = not reason
                if not reason:
                    keep.append(candidate)
                    continue
                deferred.append(reason)
                self.deferred[candidate.identifier] = candidate.entry["github"].lower()
                self.skipped[candidate.identifier] = {
                    "reason": reason, "url": candidate.issue.get("url", ""),
                    "title": candidate.title}
                if previous.get(candidate.identifier) != reason:
                    self.log(f"skip {candidate.identifier}: {reason}")
            ranked = feature_order(keep, self.queue.last_issues, self.active_parent)
            decision = self.budget_decision(end_at)
            if decision == "stop":
                exit_code = 1
                break
            if decision == "retry":
                continue
            if self.budget and (end_at - self.clock()).total_seconds() < min_start * 60:
                self.end_reason = f"the {int(min_start)}-minute rule"
                break
            if not ranked:
                plan = self._next_errand()
                if plan and (not deferred or self.fallback):
                    self._run_errand(plan)
                    continue
                if plan:
                    self.suppressed = "fallback disabled"
                if deferred:
                    self.end_reason = ("open-PR cap or deferred work: " + deferred[0])
                else:
                    self.end_reason = ("no ready Ticket left"
                                       if (self.outcomes or skipped)
                                       else "the queue was empty")
                self.log(self.end_reason)
                break
            ticket = ranked[0]
            unit = read_tagged(UNIT_TAG, ticket.description)
            if isinstance(unit, dict):
                ticket.unit = unit     # the planned unit lives in Linear (ADR 0002)
            self.attempted.add(ticket.identifier)
            resumed_note = ", resumed from a Pause" if ticket.paused else ""
            self.log(f"Attempt {len(self.outcomes) + 1}: {ticket.identifier} "
                     f"(Tier {ticket.tier}{resumed_note}) -> {ticket.repo}")
            attempt = Attempt(self.config, self.engine, self.gates, self.github,
                              self.work_root, tracker=self.tracker,
                              guides_dir=self.guides_dir,
                              guardrails_dir=self.guardrails_dir,
                              settings_path=self.settings_path,
                              dry_run=self.dry_run, clock=self.clock,
                              quota=self.quota, end_at=end_at,
                              sleep_fn=self.sleep, log_fn=self.log,
                              planlib=self.planlib)
            attempt.capacity = self.capacity
            outcome = attempt.run(ticket)
            self.outcomes.append(outcome)
            self.active_parent = (ticket.identifier if outcome.kind == "split"
                                  else ticket.parent.get("identifier"))
            if outcome.est_lines:
                self.log(f"unit {outcome.ticket}: est {outcome.est_lines or '?'}, "
                         f"counted {outcome.counted_lines}, {outcome.kind}")
            if outcome.kind in ("green-pr", "shipped"):
                stopped_in_row = 0
                label = "green PR" if outcome.kind == "green-pr" else "shipped"
                self.log(f"{outcome.ticket}: {label} {outcome.pr_url}".rstrip())
            elif outcome.kind == "split":
                stopped_in_row = 0
                self.split_parents.add(outcome.ticket)
                self.log(f"{outcome.ticket}: split into "
                         f"{', '.join(outcome.created) or 'Sub-tickets'}")
            elif outcome.kind == "paused":
                stopped_in_row = 0
                self.log(f"{outcome.ticket}: paused (does not count toward the Brake)")
                if outcome.pause_kind == "deferred":
                    continue
                if self.budget and self.budget.reason:
                    self.end_reason = self.budget.reason
                    exit_code = 1
                    break
                if outcome.pause_kind == "night" or self.dry_run:
                    self.end_reason = ("a dry run Paused" if self.dry_run
                                       else "a Ticket Paused at the end of the Night")
                    break
                self.attempted.discard(ticket.identifier)
                self.quota_waits += 1
                self.wait_for_quota(end_at)
                continue
            else:
                if outcome.kind == "stopped":
                    stopped_in_row += 1
                else:
                    stopped_in_row = 0
                self.log(f"{outcome.ticket}: {outcome.kind}" +
                         (f" ({outcome.reason})" if outcome.reason else ""))
            if outcome.rollback:
                self.rollbacks += 1
                self.rolled_back.add(outcome.repo)
                self.log(f"repo {outcome.repo} is skipped after the rollback")
                if self.rollbacks >= 2:
                    self.end_reason = "a second rollback in the same Night"
                    self.log("Brake: " + self.end_reason + "; the Night ends")
                    exit_code = 1
                    break
            if stopped_in_row >= brake_count:
                self.end_reason = (f"the Brake ({stopped_in_row} Stopped Attempts "
                                   "in a row)")
                self.log("Brake: " + self.end_reason + "; the Night ends")
                exit_code = 1
                break
        green = sum(1 for o in self.outcomes if o.kind == "green-pr")
        shipped = sum(1 for o in self.outcomes if o.kind == "shipped")
        dry = sum(1 for o in self.outcomes if o.kind == "dry-run")
        stopped = sum(1 for o in self.outcomes if o.kind == "stopped")
        split = sum(1 for o in self.outcomes if o.kind == "split")
        paused = sum(1 for o in self.outcomes if o.kind == "paused")
        if any(o.pr_url for o in self.outcomes):
            self.capacity.refresh()  # publication can change the last admission snapshot
        self.exit_code = exit_code
        errors = sum(o.kind == "error" for o in self.outcomes)
        for action in self._actions():
            self.log("Action: " + action)
        self.log(f"Night done: {len(self.outcomes)} Attempts, {shipped} shipped, "
                 f"{green} green PRs, {split} split, {paused} paused, {dry} dry-run, "
                 f"{stopped} stopped, {errors} errors")
        self.post_report()
        self.log(f"exit={exit_code} health={self.health} report={self.report_delivery} "
                 f"reason={self.end_reason}")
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
        # Only the runtime MCP client inherits the Linear key. Web tools use Ollama
        # from the process env; never write them to a file or a command line.
        os.environ.setdefault("LINEAR_API_KEY", linear_key)
        ollama_key = setting(env, "OLLAMA_API_KEY", "")
        if ollama_key:
            os.environ.setdefault("OLLAMA_API_KEY", ollama_key)
        registry = Registry(setting(env, "NIGHTLY_REGISTRY",
                                    config.get("registry") or default_registry_path()))
        actors = setting(env, "ALLOWED_ACTOR_IDS")
        if actors:
            config.setdefault("linear", {})["allowed_actor_ids"] = [
                actor.strip() for actor in actors.split(",") if actor.strip()]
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
            log(f"Nightly M3 on {here}; config {args.config}; dry_run={args.dry_run}")
            tracker = Tracker(linear, config.get("linear"), dry_run=args.dry_run)
            night = Night(config, queue, Engine(config.get("engine")),
                          Gates(config.get("gates")), GitHub(config.get("github")),
                          os.environ.get("NIGHTLY_WORK_ROOT") or paths.get("work_root",
                          "~/nightly-work"), tracker=tracker, dry_run=args.dry_run,
                          issue=args.issue or None,
                          quota=Quota(config.get("quota"), env))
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
