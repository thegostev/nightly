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
        self._missed_since = None

    def _record(self, used, reset):
        if self.last is None:
            try:
                previous = json.loads(self.path.read_text())
            except FileNotFoundError:
                previous = dict(used=used, spent=0, reset=reset)
            self.last = percent(previous["used"])
            self.spent = percent(previous["spent"])
            self.reset = previous["reset"]
        # A weekly rollover can hide spend just before the reset. Never grant a
        # second allowance. A backwards reading may also be stale, so stop.
        if self.reset != reset or used < self.last:
            self.reason = "weekly meter reset or regressed during the Night"
            return
        self.spent = round(self.spent + used - self.last, 6)
        self.last = used
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent,
                                         delete=False) as f:
            json.dump(dict(used=used, spent=self.spent, reset=reset), f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, self.path)

    def check(self):
        if self.reason:
            return self.reason
        now = time.monotonic()
        due = (self._fetched_at is None or self.balance_poll <= 0
               or now - self._fetched_at >= self.balance_poll)
        if due:
            self._fetched_at = now
            try:
                data = self.quota.refresh()
            except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
                data = None
            if data is None:
                # Before the first reading there is no baseline: stop at once.
                # After one, tolerate a short unreadable window because the
                # balance endpoint returns HTTP 429 under a burst.
                if self.last is None:
                    self.reason = "cannot verify weekly balance or Night ledger"
                    return self.reason
                if self._missed_since is None:
                    self._missed_since = now
                if now - self._missed_since >= self.balance_grace:
                    self.reason = "cannot verify weekly balance or Night ledger"
                    return self.reason
                self._fetched_at = now - self.balance_poll + self.balance_retry
            else:
                try:
                    weekly = data["included"]["weekly"]
                    used = round(100 - percent(weekly["remaining_percent"]), 6)
                    self._record(used, weekly.get("resets_at"))
                except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
                    self.reason = "cannot verify weekly balance or Night ledger"
                    return self.reason
                if not self.reason:
                    self._missed_since = None
        if self.reason:
            return self.reason
        if self.last is not None and self.last >= percent(self.quota.weekly_cap_pct):
            self.reason = "weekly Ollama cap reached"
        elif self.spent >= self.cap - self.reserve:
            self.reason = f"Night budget exhausted ({self.cap:g} points including reserve)"
        return self.reason


class Capacity:
    """A fresh GitHub snapshot for every selection and publication."""

    def __init__(self, registry, github, gates):
        self.github = github
        self.registry = registry
        self.limit = int(gates.get("max_open_prs", 10))
        self.total_limit = int(gates.get("max_total_open_prs", 20))
        self.draft_limit = int(gates.get("max_draft_prs", 3))
        self.rows = {}

    def refresh(self):
        self.rows = {}
        for entry in self.registry.repos.values():
            repo = entry.get("github", "").lower()
            if repo and repo not in self.rows:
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
                continue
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
