"""Supervisor policies shared by planning, development and Errands (ADR 0015)."""
import json
import math
import os
import tempfile
import time
from pathlib import Path


def percent(n):
    if type(n) not in (int, float) or not 0 <= n <= 100:
        raise ValueError("invalid quota percentage")
    return n


class NightBudget:
    """One ledger per local Night, under the supervisor's exclusive lock."""

    def __init__(self, quota, path, cfg):
        self.quota = quota
        self.path = Path(path).expanduser()
        self.cap = percent(cfg.get("nightly_cap_pct", 8))
        self.reserve = percent(cfg.get("reserve_pct", 0.1))
        self.poll = float(cfg.get("poll_seconds", 5))
        # The balance endpoint rate-limits a burst (HTTP 429). Read it at most
        # this often; local checks and the process poll still run every poll.
        self.balance_poll = float(cfg.get("balance_poll_seconds", 60))
        self.balance_retry = float(cfg.get("balance_retry_seconds", 15))
        self.balance_grace = float(cfg.get("balance_grace_seconds", 60))
        if not (0 <= self.reserve < self.cap <= 8 and 0 < self.poll <= 15
                and 0 <= self.balance_poll <= 300 and 0 <= self.balance_retry <= 60
                and 0 <= self.balance_grace <= 300):
            raise ValueError("invalid Night budget, reserve or polling interval")
        self.spent = 0
        self.reason = ""
        self.last = None
        self._fetched_at = None
        self.attempts = cfg.get("balance_attempts", 3)
        if type(self.attempts) is not int or not 1 <= self.attempts <= 5:
            raise ValueError("invalid balance_attempts")
        self.deadline = math.inf
        self.log = lambda message: None
        self.code = ""
        self.marker = self.path.with_suffix(".started")

    def due(self):
        return bool(self.reason or self._fetched_at is None or
                    time.monotonic() - self._fetched_at >= self.balance_poll)

    def _event(self, code, attempt, action):
        age = ("unknown" if self._fetched_at is None else
               f"{time.monotonic() - self._fetched_at:.1f}s")
        detail = f"{code} attempt={attempt} last_used={self.last} age={age} action={action}"
        self.log("quota " + detail)
        return detail

    def _halt(self, code, attempt, message="cannot verify balance or ledger"):
        self.code = code
        self.reason = message + " (" + self._event(code, attempt, "stop") + ")"
        return self.reason

    def _record(self, used, reset, attempt):
        # A separate existence witness prevents a deleted ledger from
        # silently granting another budget on restart. Adopt legacy ledgers.
        try:
            try:
                previous = json.loads(self.path.read_text())
            except FileNotFoundError:
                if self.last is not None or self.marker.exists():
                    return self._halt("ledger:missing", attempt)
                previous = dict(used=used, spent=0, reset=reset)
            last, spent = percent(previous["used"]), percent(previous["spent"])
            identity = previous["reset"]
            if not isinstance(identity, str) or not identity.strip() or spent > last:
                raise ValueError()
            if self.last is not None and (last, spent, identity) != (
                    self.last, self.spent, self.reset):
                return self._halt("ledger:changed", attempt)
        except OSError as exc:
            return self._halt("ledger_read:" + type(exc).__name__, attempt)
        except (ValueError, TypeError, KeyError) as exc:
            return self._halt("ledger_invalid:" + type(exc).__name__, attempt)
        if identity != reset or used < last:
            return self._halt("meter:reset" if identity != reset else "meter:regression",
                              attempt, "weekly meter reset or regressed during the Night")
        spent = round(spent + used - last, 6)
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent,
                                             delete=False) as f:
                tmp = Path(f.name)
                json.dump(dict(used=used, spent=spent, reset=reset), f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            self.marker.touch(mode=0o600)
        except OSError as exc:
            if tmp:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            return self._halt("ledger_write:" + type(exc).__name__, attempt)
        self.last, self.spent, self.reset = used, spent, reset
        self._fetched_at = time.monotonic()
        if used >= percent(self.quota.weekly_cap_pct):
            return self._halt("weekly_cap", attempt, "weekly Ollama cap reached")
        if spent >= self.cap - self.reserve:
            return self._halt("night_cap", attempt,
                              f"Night budget exhausted ({self.cap:g} points including reserve)")
        self._event("balance:ok", attempt, "continue")
        return ""

    def check(self, deadline=math.inf):
        if self.reason or not self.due():
            return self.reason
        # Synchronous by design. No new launch and no cached authorization
        # during recovery. Never retry ledger errors or malformed readings.
        end = min(deadline, self.deadline,
                  time.monotonic() + (self.balance_grace or 10))
        for attempt in range(1, self.attempts + 1):
            left = end - time.monotonic()
            if left <= 0:
                return self._halt("balance:deadline", attempt)
            self.quota.timeout = min(10, left)
            data = self.quota.refresh()
            if time.monotonic() >= end:
                return self._halt("balance:deadline", attempt)
            if data is not None:
                try:
                    weekly = data["included"]["weekly"]
                    used = round(100 - percent(weekly["remaining_percent"]), 6)
                    reset = weekly["resets_at"]
                    if not isinstance(reset, str) or not reset.strip():
                        raise ValueError()
                except (KeyError, TypeError, ValueError, OverflowError) as exc:
                    return self._halt("malformed:" + type(exc).__name__, attempt)
                return self._record(used, reset, attempt)
            code = self.quota.failure
            transient = code.startswith(("transport:", "http:5")) or code in (
                "http:408", "http:429")
            delay = self.balance_retry * 2 ** (attempt - 1)
            if (not transient or attempt == self.attempts or not self.balance_grace
                    or time.monotonic() + delay >= end):
                return self._halt(code, attempt)
            self._event(code, attempt, "retry")
            time.sleep(delay)


class Capacity:
    """A fresh GitHub snapshot for every selection and publication."""

    def __init__(self, registry, github, gates):
        self.github = github
        self.registry = registry
        self.limit = int(gates.get("max_open_prs", 10))
        self.total_limit = int(gates.get("max_total_open_prs", 20))
        self.draft_limit = int(gates.get("max_draft_prs", 3))
        self.observed = {}
        self.rows = {}

    def refresh(self):
        self.observed = {}
        self.rows = {}
        for entry in self.registry.repos.values():
            repo = entry.get("github", "").lower()
            if repo and repo not in self.rows:
                self.observed[repo] = time.monotonic()
                self.rows[repo] = self.github.open_nightly_prs(entry)

    def refusal(self, ticket, files=(), draft=False):
        repo = ticket.entry.get("github", "").lower()
        rows = self.rows.get(repo)
        if rows is None:
            return f"unknown PR capacity for {repo or ticket.repo}"
        drafts = sum(r["isDraft"] for r in rows)
        if draft:
            if drafts >= self.draft_limit:
                return f"draft limit on {repo} ({drafts}/{self.draft_limit})"
            return ""
        if any(group is None for group in self.rows.values()):
            return "unknown global PR capacity"
        count = len(rows) - drafts
        total = sum(not r["isDraft"] for group in self.rows.values() for r in group)
        if count >= self.limit or total >= self.total_limit:
            return (f"{repo} waits at the cap ({count}/{self.limit} regular, "
                    f"{drafts} drafts, {total}/{self.total_limit} global regular)")
        for row in rows:
            head = row["headRefName"]
            if head == ticket.pause.get("branch"):
                return f"existing PR on {head}"
            if (head + "-").startswith(f"nightly/{ticket.identifier.lower()}-"):
                return f"existing PR on {head}"
            overlap = set(files).intersection(row["paths"])
            if overlap:
                return f"overlap with {head} on {sorted(overlap)[0]}"
        return ""


def feature_order(ranked, issues, active):
    """Stable ties preserve the queue's tier, Linear priority and age order."""
    remaining = {}
    for issue in issues:
        children = (issue.get("children") or {}).get("nodes") or []
        if children:
            remaining[issue["identifier"]] = sum(
                (c.get("state") or {}).get("type") not in {"completed", "canceled"}
                for c in children)

    def score(ticket):
        parent = ticket.parent.get("identifier")
        if ticket.paused:
            return (0, 0)
        if parent and parent == active:
            return (1, 0)
        if parent:
            return (2, remaining.get(parent, math.inf))
        return (3, 0)

    return sorted(ranked, key=score)
