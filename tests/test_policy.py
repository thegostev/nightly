"""ADR 0015. Fakes at service boundaries, real supervisor and subprocesses."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_night as harness
import nightly
from nightly_policy import Capacity, NightBudget, feature_order

ticket = harness.ticket


def meter(used, reset="week"):
    return {"included": {"weekly": {"remaining_percent": 100-used, "resets_at": reset}}}


class BudgetTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "night.json"

    def budget(self, *samples):
        return NightBudget(nightly.Quota(fetch=Mock(side_effect=samples)),
                           self.path, {"poll_seconds": 0.05,
                                       "balance_poll_seconds": 0, "balance_retry_seconds": 0,
                                       "balance_attempts": 1 if len(samples) == 1 else 3})

    def test_restart_counts_delta_not_weekly_total(self):
        b = self.budget(meter(26), meter(30))
        self.assertFalse(b.check())
        self.assertFalse(b.check())
        resumed = self.budget(meter(33.9))
        self.assertIn("Night budget", resumed.check())
        self.assertEqual(resumed.spent, 7.9)

    def test_reset_regression_unavailable_or_bad_ledger_stops(self):
        self.assertFalse(self.budget(meter(33)).check())
        for data in [meter(2, "next"), meter(32), None, {}, meter(-1), meter(101)]:
            self.assertTrue(self.budget(data).check())
        self.path.write_text("bad")
        self.assertTrue(self.budget(meter(35)).check())

    def test_weekly_brake_and_invalid_configuration(self):
        self.assertIn("weekly", self.budget(meter(70)).check())
        with self.assertRaises(ValueError):
            NightBudget(None, self.path, {"nightly_cap_pct": 9})

    def test_balance_polls_on_interval_and_recovers_from_a_miss(self):
        fetch = Mock(side_effect=[meter(30), None, meter(31)])
        b = NightBudget(nightly.Quota(fetch=fetch), self.path,
                        {"poll_seconds": 0.05, "balance_poll_seconds": 60,
                         "balance_retry_seconds": 15, "balance_grace_seconds": 60})
        with patch("nightly_policy.time.monotonic", return_value=0) as clock, \
                patch("nightly_policy.time.sleep") as wait:
            self.assertFalse(b.check())
            clock.return_value = 5
            self.assertFalse(b.check())
            clock.return_value = 60
            self.assertFalse(b.check())
            wait.assert_called_once_with(15)
        self.assertEqual(fetch.call_count, 3)
        self.assertAlmostEqual(b.spent, 1.0)

    def test_outage_and_restart_never_replenish(self):
        for used, delta in [(58, .12), (25, .07), (40, .1)]:
            self.path = self.path.with_name(f"{used}.json")
            b = self.budget(meter(used-delta), meter(used), None, None, None)
            self.assertFalse(b.check())
            self.assertFalse(b.check())
            self.assertIn("transport:empty attempt=3", b.check())
            self.assertAlmostEqual(b.spent, delta)
            self.assertTrue(b.check())
            self.path.unlink()
            self.assertIn("ledger:missing", self.budget(meter(used)).check())

    def test_errors_are_classified_and_sanitized(self):
        from urllib.error import HTTPError
        failure = HTTPError("secret", 429, "secret", {}, None)
        b = self.budget(failure, TimeoutError("secret"), meter(12))
        logs = []
        b.log = logs.append
        self.assertFalse(b.check())
        self.assertIn("http:429", logs[0])
        self.assertNotIn("secret", str(logs))
        for value in [{}, meter(13, None), ValueError("secret")]:
            self.assertIn("malformed", self.budget(value).check())
        with patch("nightly_policy.os.replace", side_effect=PermissionError()):
            self.assertIn("ledger_write", self.budget(meter(14)).check())
        self.assertEqual(json.loads(self.path.read_text())["used"], 12)
        with patch.object(Path, "read_text", side_effect=PermissionError()):
            self.assertIn("ledger_read", self.budget(meter(14)).check())
        self.assertIn("deadline", self.budget(meter(15)).check(0))

    def test_active_process_recovers_without_second_launch(self):
        engine = nightly.Engine({})
        samples = iter([meter(10), None, meter(11)])
        quota = nightly.Quota(fetch=lambda: next(samples, meter(11)))
        engine.night_budget = NightBudget(quota, self.path, {
            "poll_seconds": .04, "balance_poll_seconds": 0, "balance_retry_seconds": .02})
        with patch.object(engine, "build_argv", return_value=[
                sys.executable, "-c", "import time;time.sleep(.2);print(42)"]) as build:
            self.assertEqual(engine.run("x", self.path.parent, timeout=3).status, "finished")
            self.assertEqual(build.call_count, 1)
            self.assertEqual(engine.night_budget.spent, 1)

    def test_active_process_stops_and_cannot_restart(self):
        engine = nightly.Engine({})
        engine.night_budget = self.budget(meter(10), meter(18))
        with patch.object(engine, "build_argv",
                          return_value=[sys.executable, "-c", "import time;time.sleep(10)"]) as build:
            self.assertEqual(engine.run("x", self.path.parent, timeout=2).status, "budget")
            self.assertEqual(engine.run("retry", self.path.parent, plan=True).status, "budget")
            self.assertEqual(build.call_count, 1)


def rows(count, draft=False, paths=()):
    return [{"headRefName": f"nightly/other-{i}", "isDraft": draft,
             "paths": set(paths)} for i in range(count)]


class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.repos = {key: {"github": "x/"+key} for key in "abc"}
        self.cap = Capacity(SimpleNamespace(repos=self.repos), Mock(), {})
        self.t = nightly.Ticket(ticket("LAG-1"), "a", self.repos["a"])
        self.cap.rows = {"x/a": rows(9), "x/b": rows(10), "x/c": []}

    def test_boundaries_and_standalone(self):
        self.assertFalse(self.cap.refusal(self.t))
        self.cap.rows["x/c"] = rows(1)
        self.assertIn("20/20", self.cap.refusal(self.t))
        self.cap.rows["x/b"] = []
        self.cap.rows["x/a"] = rows(10)
        self.assertIn("10/10", self.cap.refusal(self.t))
        self.assertFalse(self.cap.refusal(self.t, draft=True))

    def test_separate_drafts_and_overlap(self):
        self.cap.rows["x/a"] += rows(3, True, ["a.py"])
        self.assertFalse(self.cap.refusal(self.t, ["b.py"]))
        self.assertIn("overlap", self.cap.refusal(self.t, ["a.py"]))
        self.assertIn("draft limit", self.cap.refusal(self.t, draft=True))

    def test_refresh_and_fail_closed(self):
        self.cap.github.open_nightly_prs.side_effect = [[], None, [], [], [], []]
        self.cap.refresh()
        self.assertIn("unknown global", self.cap.refusal(self.t))
        self.cap.refresh()
        self.assertFalse(self.cap.refusal(self.t))

    def test_github_rejects_incomplete_pages_and_ignores_familiar(self):
        gh = nightly.GitHub()
        good = {"headRefName": "nightly/x", "isDraft": True,
                "files": [{"path": "x"}], "changedFiles": 1}
        for data in [[good]*500, [dict(good, changedFiles=2)], [{}], {}]:
            with patch.object(nightly, "run", return_value=(0, json.dumps(data))):
                self.assertIsNone(gh.open_nightly_prs(self.t.entry))
        with patch.object(nightly, "run", return_value=(0, json.dumps(
                [good, {"headRefName": "familiar/y"}]))):
            self.assertEqual(gh.open_nightly_prs(self.t.entry)[0]["paths"], {"x"})

    def test_parent_near_completion_then_active_family_and_pause(self):
        def unit(i, p):
            return nightly.Ticket(ticket(i, parent={"identifier": p}), "a", self.t.entry)
        a, b = unit("A-1", "A"), unit("B-1", "B")
        issues = [ticket("A", children=["A-1","A-2"]),
                  ticket("B", children=["B-1"], children_done=["B-2"])]
        ranked = [self.t, a, b]
        self.assertEqual(feature_order(ranked, issues, None), [b, a, self.t])
        self.assertEqual(feature_order(ranked, issues, "A"), [a, b, self.t])
        self.t.issue["_pause"] = {"branch": "old"}
        self.assertEqual(feature_order(ranked, issues, "B"), [self.t, b, a])


class SchedulerTests(harness.NightCase):
    def night(self, tickets, **kwargs):
        return self.make_night(tickets, harness.FixedClock(datetime(2026, 12, 18, 1)),
                               **kwargs)

    def test_meter_stops_between_plan_and_work_and_persists(self):
        samples = iter([meter(21), meter(21), meter(21), meter(29)])
        quota = nightly.Quota(fetch=lambda: next(samples, meter(29)))
        for expected in [1, 0]:
            n = self.night([ticket("LAG-1")], quota=quota)
            n.config["quota"]["ledger_dir"] = str(self.tmp)
            self.assertEqual(n.run(), 1)
            self.assertIn("Night budget", n.end_reason)
            self.assertEqual(len(n.outcomes), expected)
            self.assertEqual(self.engine_starts(), [])
            self.assertEqual(self.pr_creates(), [])

    def test_family_completion_skips_blockers(self):
        def child(name, p, priority=2, **kw):
            return ticket(name, parent={"id": p, "identifier": p},
                          priority=priority, **kw)
        n = self.night([ticket("LAG-1", priority=1),
                        child("LAG-2", "A", 1), child("LAG-3", "B", 2),
                        child("LAG-4", "A", 4), child("LAG-5", "A", blocked_by=["LAG-9"])])
        n.capacity.limit = 10
        n.run()
        self.assertEqual(self.engine_starts(), ["LAG-2", "LAG-4", "LAG-3", "LAG-1"])

    def test_full_draft_pool_keeps_a_branch(self):
        os.environ["FAKE_ENGINE_MODE"] = "notest"
        n = self.night([ticket("LAG-1")])
        n.github.open_nightly_prs = Mock(return_value=rows(3, True))
        n.run()
        self.assertEqual(self.pr_creates(), [])
        self.assertIn("pushed branch nightly/lag-1", n.outcomes[0].reason)
        body = self.comments_on("LAG-1")[-1]
        self.assertIn("Work is preserved", body)
        self.assertNotIn("No change was pushed", body)
        self.assertIn(n.outcomes[0].branch, self.origin_branches())

    def test_one_errand_then_freed_slot_preempts_next_errand(self):
        os.environ["FAKE_ENGINE_MODES"] = "LAG-2:errand,LAG-3:errand"
        n = self.night([ticket("LAG-1"), ticket("LAG-2", labels=["agent:summarize"]),
                        ticket("LAG-3", labels=["agent:summarize"])])
        n.github.open_nightly_prs = Mock(side_effect=[rows(10), [], [], rows(1)])
        n.run()
        self.assertEqual(self.engine_starts(), ["LAG-2", "LAG-1", "LAG-3"])
        self.assertEqual([e.status for e in n.errands], ["done", "done"])
        self.assertIn("claimed 2", self.project_updates()[0][1])
        self.assertEqual(sum(nightly.RESULT_MARKER in x for x in self.comments_on("LAG-2")), 1)

    def test_capped_dry_run_and_issue_filter(self):
        os.environ["FAKE_GH_OPEN_NIGHTLY"] = "10"
        tickets = [ticket("LAG-1"), ticket("LAG-2", labels=["agent:summarize"])]
        for issue, expected in [(None, 1), ("LAG-1", 0)]:
            n = self.night(tickets, dry_run=True, issue=issue)
            n.run()
            self.assertEqual(len(n.errands), expected)
            self.assertFalse(self.linear.writes)

    def test_no_loop_for_held_errands_and_rollback_switch(self):
        os.environ["FAKE_GH_OPEN_NIGHTLY"] = "10"
        tickets = [ticket("LAG-1"), ticket("LAG-2", labels=["agent:summarize"], state="started"),
                   ticket("LAG-3", labels=["agent:summarize"], delegate={"id": "someone"})]
        for disabled in [False, True]:
            if disabled:
                tickets.append(ticket("LAG-4", labels=["agent:summarize"]))
            n = self.night(tickets)
            n.fallback = not disabled
            n.run()
            self.assertFalse(n.errands)
            self.assertEqual(self.linear.calls, 1)

    def test_errand_does_not_bypass_dependency_or_live_budget(self):
        n = self.night([ticket("LAG-2", labels=["agent:summarize"], blocked_by=["A"])])
        n.run()
        self.assertFalse(n.errands)
        n = self.night([ticket("LAG-2", labels=["agent:summarize"])],
                       quota=nightly.Quota(fetch=lambda: None))
        n.config["quota"]["ledger_dir"] = str(self.tmp)
        self.assertEqual(n.run(), 1)
        self.assertFalse(n.errands)
        self.assertFalse(self.engine_lines())

    def test_errand_budget_pause_releases_claim(self):
        samples = iter([meter(10), meter(10), meter(18)])
        n = self.night([ticket("LAG-2", labels=["agent:summarize"])],
                       quota=nightly.Quota(fetch=lambda: next(samples, meter(18))))
        n.config["quota"]["ledger_dir"] = str(self.tmp)
        self.assertEqual(n.run(), 1)
        self.assertTrue(n.errands[0].claimed)
        self.assertFalse(self.engine_lines())
        self.assertTrue(any(x[:3] == ("update", "LAG-2", "st-todo") for x in self.linear.writes))
        self.assertFalse(any(nightly.RESULT_MARKER in x for x in self.comments_on("LAG-2")))

    def test_conflict_detected_at_publication_preserves_branch(self):
        n = self.night([ticket("LAG-1")])
        n.github.open_nightly_prs = Mock(side_effect=[[], rows(1, paths=["app.py"])])
        n.run()
        self.assertEqual(n.outcomes[0].pause_kind, "deferred")
        self.assertIn("overlap", n.outcomes[0].reason)
        self.assertEqual(self.pr_creates(), [])
        self.assertIn(n.outcomes[0].branch, self.origin_branches())

    def test_ten_regular_slots_beside_two_existing_drafts(self):
        n = self.night([ticket(f"LAG-{i:02d}", parent={"identifier": "A", "id": "A"})
                        for i in range(1, 12)])
        n.github.open_nightly_prs = Mock(side_effect=lambda entry:
                                         rows(2, True) + rows(len(self.pr_creates())))
        self.assertEqual(n.run(), 0)
        self.assertEqual(len(self.pr_creates()), 10)
        self.assertIn("10/10 regular, 2 drafts", n.end_reason)
        # Raw observations also include previously attempted tickets on the
        # next Linear read. The morning report excludes those from Skipped.
        report = self.project_updates()[0][1]
        self.assertIn("**Awaiting review (10)**", report)
        self.assertIn("**Skipped (1)**", report)
        self.assertIn("LAG-11", report.split("**Skipped (1)**")[1])


class AdmissionAndDeliveryTests(harness.NightCase):
    def night(self, *tickets):
        return self.make_night(tickets, harness.FixedClock(datetime(2026, 12, 28, 1)))

    def test_quarantine_once_and_recovery(self):
        self.write_registry(extra=f"""
[repos.other]
path = "{self.tmp}/missing"
github = "x/other"
linear_projects = ["other"]
""")
        jobs = [ticket("LAG-1", slug="other"), ticket("LAG-2", slug="other")]
        n = self.night(*jobs, ticket("LAG-3"))
        self.assertEqual(n.run(), 0)
        self.assertEqual(self.engine_starts(), ["LAG-3"])
        self.assertEqual(n.health, "atRisk")
        self.assertEqual(len(self.comments_on("LAG-1")), 1)
        self.assertEqual(len(self.comments_on("LAG-2")), 0)
        n = self.night(*jobs)
        n.run()
        self.assertEqual(n.outcomes, [])
        self.assertEqual(self.comments_on("LAG-1"), [])
        n = self.night(*jobs)
        n.queue.registry.repos["other"]["path"] = str(self.src)
        with patch.object(nightly.Attempt, "run", return_value=nightly.Outcome("LAG-1", "error")):
            n.run()
        self.assertIn("other", n.recovered)

    def test_nested_folder_worktree_missing_tool_and_transient_fetch(self):
        entry = dict(path=str(self.src/".github"), github="x/demo")
        self.assertEqual(nightly.readiness(entry), "wrong Git root")
        tree = self.tmp / "linked"
        harness.git(self.src, "worktree", "add", "--detach", str(tree), "HEAD")
        entry["path"] = str(tree)
        self.assertIn("executable", nightly.readiness(dict(entry, setup="nonexistent_demo_4371")))
        original = nightly.git
        fetches = []
        def flaky(args, cwd, **kw):
            if args[0] == "fetch":
                fetches.append(args)
                if len(fetches) == 1:
                    return 128, "unavailable"
            return original(args, cwd, **kw)
        with patch.object(nightly, "git", side_effect=flaky):
            self.assertFalse(nightly.readiness(entry))
        self.assertEqual(len(fetches), 2)
        harness.git(self.src, "remote", "set-url", "--push", "origin", "wrong")
        self.assertIn("wrong origin", nightly.readiness(entry))

    def test_protected_target_and_structured_plan_never_push(self):
        unit = dict(title="Change", delivers="X", files=[".github/workflows/test.yml"],
                    test_target="tests/test.py", depends_on=[], est_lines=12)
        os.environ["FAKE_PLAN_JSON"] = json.dumps({"units": [unit]})
        n = self.night(ticket("LAG-1", description="Target file: .github/dependabot.yml"),
                       ticket("LAG-2", description="See .github in the docs."))
        n.run()
        self.assertEqual([o.ticket for o in n.outcomes], ["LAG-2"])
        self.assertIn("protected target", n.outcomes[0].reason)
        self.assertEqual(self.engine_starts(), [])
        self.assertEqual(self.origin_branches(), ["main"])
        self.assertFalse(self.linear.created)
        self.assertEqual(len(self.comments_on("LAG-1")), 1)

    def test_required_ci_absent_never_merges_or_retries_model(self):
        self.write_registry(auto_merge=True, smoke=["true"])
        os.environ["FAKE_GH_CHECKS"] = "absent"
        n = self.night(ticket("LAG-1"))
        with patch.object(nightly.GitHub, "CI_REGISTRATION_GRACE_SECONDS", 0):
            self.assertEqual(n.run(), 0)
        self.assertEqual(self.linear.health, "atRisk")
        self.assertEqual(n.report_delivery, "acknowledged")
        self.assertIn("CI absent", self.project_updates()[0][1])
        self.assertFalse(any(c[:2] == ["pr", "merge"] for c in self.gh_calls()))
        self.assertEqual(self.engine_starts(), ["LAG-1"])

    def test_no_checks_message_and_unknown_are_not_green(self):
        gh = nightly.GitHub()
        for code, out, expected in [(1, "no checks reported", "absent"),
                                    (0, "[]", "absent"), (1, "offline", "unknown"),
                                    (0, '[{"bucket":"skipping"}]', "absent")]:
            with patch.object(nightly, "run", return_value=(code, out)), \
                    patch.object(gh, "CI_REGISTRATION_GRACE_SECONDS", 0):
                self.assertEqual(gh.wait_checks(Mock(), "pr")[0], expected)

    def test_check_registration_grace_then_pass(self):
        gh = nightly.GitHub()
        elapsed = [0]
        with patch.object(nightly.time, "monotonic", side_effect=lambda: elapsed[0]), \
                patch.object(nightly.time, "sleep", side_effect=lambda n: elapsed.__setitem__(0, elapsed[0]+n)), \
                patch.object(nightly, "run", side_effect=[
                    (1, "no checks reported"), (8, '[{"bucket":"pending"}]'),
                    (0, '[{"bucket":"pass"}]')]):
            self.assertEqual(gh.wait_checks(Mock(), "pr")[0], "passed")
        self.assertEqual(elapsed[0], 20)

    def test_check_registration_absent_for_full_grace(self):
        gh = nightly.GitHub()
        elapsed = [0]
        with patch.object(nightly.time, "monotonic", side_effect=lambda: elapsed[0]), \
                patch.object(nightly.time, "sleep", side_effect=lambda n: elapsed.__setitem__(0, elapsed[0]+n)), \
                patch.object(nightly, "run", return_value=(1, "no checks reported")) as checks:
            self.assertEqual(gh.wait_checks(Mock(), "pr")[0], "absent")
        self.assertEqual(elapsed[0], 90)
        self.assertEqual(checks.call_count, 10)

    def test_capacity_exact_full_over_unknown_and_existing_pr(self):
        for count in (3, 4, None, 1):
            n = self.night(ticket("LAG-1"))
            n.capacity.limit = 3
            group = rows(count) if count else None
            if count:
                group[0].update(url="https://github.com/x/demo/pull/42")
                if count == 1:
                    group[0].update(headRefName="nightly/lag-1-old")
            n.github.open_nightly_prs = Mock(return_value=group)
            self.assertEqual(n.run(), 0)
            report = self.project_updates()[0][1]
            self.assertIn(f"{count or 'unknown'}/3 regular", report)
            self.assertIn("1 deferred", report)
            if count:
                self.assertIn("pull/42", report)
            self.assertEqual(self.linear.health, "onTrack" if count else "atRisk")
            self.assertFalse(n.outcomes)
            self.assertFalse(self.pr_creates())

    def test_two_passes_keep_private_lookup_and_seven_pr_only_outcomes(self):
        jobs = [ticket(f"LAG-{i}", title="unrelated title", labels=()) for i in range(540)]
        n = self.night(*jobs, ticket("LAG-900"))
        n.run()
        self.assertTrue(any("540 unchanged" in message for message in self.logs))
        n.outcomes = [nightly.Outcome(f"LAG-{i}", "green-pr", pr_url=f"pr/{i}")
                      for i in range(894, 901)]
        report = "\n".join(n.report_lines())
        self.assertIn("**Awaiting review (7)**", report)
        self.assertIn("0 shipped", report)
        self.assertNotIn("unrelated title", report)
        self.assertLess(len(report.splitlines()), 50)
        detail = next((self.work_root/".reports").glob("*.json"))
        self.assertEqual(detail.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(json.loads(detail.read_text())), 540)

    def test_error_health_distinct_from_exit_and_delivery(self):
        n = self.night(ticket("LAG-2"))
        with patch.object(nightly.Attempt, "run", return_value=nightly.Outcome(
                "LAG-2", "error", "worktree failed")):
            self.assertEqual(n.run(), 0)
        self.assertEqual(self.linear.health, "atRisk")
        self.assertTrue(any("1 errors" in m for m in self.logs))
        n = self.night()
        n.tracker.project_update = Mock(side_effect=RuntimeError())
        n.run()
        self.assertEqual(n.health, "onTrack")
        self.assertEqual(n.report_delivery, "failed")

    def test_outage_preserves_commit_and_restart_resumes_once(self):
        clock = harness.FixedClock(datetime(2026, 12, 28, 1))
        def balance():
            return None if any(x.startswith("end LAG-1 ") for x in self.engine_lines()) else meter(20)
        n = self.make_night([ticket("LAG-1")], clock, quota=nightly.Quota(fetch=balance))
        n.config["quota"]["ledger_dir"] = str(self.tmp)
        self.assertEqual(n.run(), 1)
        self.assertEqual(self.linear.health, "atRisk")
        self.assertEqual(n.outcomes[0].kind, "paused")
        branch = n.outcomes[0].branch
        self.assertIn(branch, self.origin_branches())
        self.assertFalse(self.pr_creates())
        resumed = self.make_night([ticket("LAG-1")], clock, linear=self.linear,
                                  quota=nightly.Quota(fetch=lambda: meter(21)))
        resumed.config["quota"]["ledger_dir"] = str(self.tmp)
        self.assertEqual(resumed.run(), 0)
        self.assertEqual(resumed.budget.spent, 1)
        self.assertEqual(resumed.outcomes[0].branch, branch)
        self.assertEqual(len(self.pr_creates()), 1)
        self.assertEqual(sum(nightly.PAUSE_MARKER in x for x in self.comments_on("LAG-1")), 1)


class RegistryIdentityTests(unittest.TestCase):
    def test_exact_github_remote(self):
        for url in ["git@github.com:x/demo.git", "https://github.com/x/demo",
                    "ssh://git@github.com/X/demo.git"]:
            self.assertTrue(nightly.matches_remote(url, "x/demo"))
        for url in ["https://github.com/x/other.git", "https://other.invalid/x/demo",
                    "https://github.com/x/demo.git\nhttps://github.com/x/demo.git"]:
            self.assertFalse(nightly.matches_remote(url, "x/demo"))
