"""Live train transitions in real disposable git repositories, with fake Actions."""

import datetime as dt
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_train as base  # noqa: E402
from coordlib import cli, config, marker, snapshot, train  # noqa: E402
from coordlib.gh import GitHubError  # noqa: E402

setUpModule = base.setUpModule


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.git = base.StepTests()
        self.addCleanup(self.git.doCleanups)
        self.git.setUp()
        self.h1 = self.git.pr_branch(1, "a.txt", "first\n")
        self.h2 = self.git.pr_branch(2, "b.txt", "second\n")
        self.fake = base.FakeGitHub([base.ready_node(1, self.h1, "pr1"), base.ready_node(2, self.h2, "pr2")],
                                    self.git.main)
        self.git.queue(self.fake, 1, self.h1, 50)
        self.git.queue(self.fake, 2, self.h2, 40)
        override = mock.patch.dict(config.load(), ci_recovery_lanes="all", reviewer_bot_login="example-reviewer[bot]")
        override.start()
        self.addCleanup(override.stop)

    def main_run(self, conclusion, **kwargs):
        run = dict(id=200, status="completed", event="push", head_sha=self.git.main, head_branch="main",
                   conclusion=conclusion, html_url="main-run")
        self.fake.main_runs.append(dict(run, **kwargs))

    def repair(self, author=base.ALEX, **fields):
        entry = self.fake.issue_comments[2][0]
        payload = marker.decode(entry["body"])
        entry.update(body=marker.compose("repair", dict(payload, repair=True, **fields)), user=author)

    def build(self, lanes):
        self.git.step(self.fake).run()
        [(workflow, name, inputs)] = self.fake.dispatched
        self.assertEqual((workflow, inputs), ("ci.yml", {"lanes": lanes}))
        if lanes == "all":
            self.assertFalse(self.fake.posted(train.OVERTAKEN_EVENT))
        tip = base.sh(self.git.origin, "rev-parse", name)
        plan = train.read_plan(base.sh(self.git.origin, "log", "-1", "--format=%B", tip), name)
        self.fake.dispatched.clear()
        self.fake.writes.clear()
        return name, tip, plan

    def test_red_main_only_accepts_a_ready_trusted_repair_alone(self):
        self.main_run("failure")
        self.main_run("success", id=202, event="schedule")
        self.main_run("success", id=203, event="workflow_dispatch")
        self.main_run("success", id=204, head_sha=self.h1)
        self.main_run("success", id=205, head_branch="other")
        self.repair(author={"login": "someone", "type": "User"})
        self.git.step(self.fake).run()
        self.assertFalse(self.fake.dispatched)
        self.repair()
        self.fake.nodes[1]["isDraft"] = True
        self.git.step(self.fake).run()
        self.assertFalse(self.fake.dispatched)
        self.fake.nodes[1]["isDraft"] = False
        name, tip, plan = self.build("all")
        self.assertEqual([m["pr"] for m in plan["members"]], [2])
        self.assertTrue(plan["repair"])
        self.assertEqual(plan["lanePlan"]["class"], "heavy")
        self.git.run_on(self.fake, name, tip, conclusion="success")
        self.git.step(self.fake).run()
        self.assertEqual(self.fake.posted("merged"), [2])
        self.assertIn(("PATCH", "repos/{repo}/git/refs/heads/main", {"sha": tip, "force": False}), self.fake.writes)

    def test_failed_repair_does_not_loop_on_the_shared_failure(self):
        self.main_run("failure")
        self.fake.add_job(200, "Android")
        self.repair(author={"login": "example-reviewer[bot]", "type": "Bot"})
        name, tip, _ = self.build("all")
        self.git.run_on(self.fake, name, tip, conclusion="failure", run_attempt=2)
        self.fake.add_job(77, "Android")
        self.git.step(self.fake).run()
        self.assertEqual(self.fake.posted("ejected"), [2])
        self.assertFalse(self.fake.posted("split"))

    def test_different_head_cannot_inherit_repair(self):
        self.main_run("failure")
        self.repair(head=self.h1)
        self.git.step(self.fake).run()
        self.assertFalse(self.fake.dispatched)
        self.assertEqual(self.fake.posted("removed"), [2])

    def test_pending_push_waits_then_verified_push_uses_the_diff(self):
        self.main_run(None, status="in_progress")
        self.git.step(self.fake).run()
        self.assertFalse(self.fake.dispatched)
        self.main_run("success", id=201)
        _, _, plan = self.build("changed")
        self.assertEqual(plan["coverage"], "verified")

    def test_green_diff_waits_for_a_new_pending_push_before_promoting(self):
        self.main_run("success")
        name, tip, _ = self.build("changed")
        self.git.run_on(self.fake, name, tip, conclusion="success")
        self.fake.main_runs[0].update(status="in_progress", conclusion=None)
        self.git.step(self.fake).run()
        self.assertFalse(self.fake.writes)
        self.fake.main_runs[0].update(status="completed", conclusion="success")
        self.git.step(self.fake).run()
        self.assertIn(("PATCH", "repos/{repo}/git/refs/heads/main", {"sha": tip, "force": False}), self.fake.writes)

    def test_green_diff_cannot_cover_a_new_red_push_even_with_an_older_receipt(self):
        self.main_run("success")
        name, tip, _ = self.build("changed")
        self.git.run_on(self.fake, name, tip, conclusion="success")
        self.fake.main_runs[0]["conclusion"] = "failure"
        self.fake.add_job(200, "Android")
        with mock.patch.object(base.train_step.Step, "proven_tip", return_value=True):
            self.git.step(self.fake).run()
        self.assertEqual(self.fake.posted("rebuilt"), [1])
        self.assertIn(("DELETE", f"repos/{{repo}}/git/refs/heads/{name}", None), self.fake.writes)
        self.assertFalse(any(method == "PATCH" or "/labels" in path for method, path, _ in self.fake.writes))

    def test_diff_losing_coverage_neither_redispatches_nor_spends_a_retry(self):
        self.main_run("success")
        name, tip, _ = self.build("changed")
        self.fake.main_runs.clear()
        self.git.step(self.fake, now=snapshot.now_utc() + dt.timedelta(hours=1)).run()
        self.assertEqual(self.fake.posted("rebuilt"), [1])
        self.assertFalse(any(workflow == "ci.yml" for workflow, _, _ in self.fake.dispatched))

    def test_diff_cannot_retry_on_a_red_base(self):
        self.main_run("success")
        name, tip, _ = self.build("changed")
        self.git.run_on(self.fake, name, tip, conclusion="failure")
        self.fake.add_job(77, "Android")
        self.fake.main_runs[0]["conclusion"] = "failure"
        self.git.step(self.fake).run()
        self.assertEqual(self.fake.posted("rebuilt"), [1])
        self.assertFalse(any("/labels" in path or "/actions/runs" in path for _, path, _ in self.fake.writes))

    def test_unproven_main_takes_heavy_budget_and_redispatch_keeps_the_full_gate(self):
        self.main_run("cancelled")
        step = self.git.step(self.fake)
        step.daily_budget_left = lambda kind: 0 if kind == train.HEAVY else 1
        step.run()
        self.assertFalse(self.fake.dispatched)
        name, tip, plan = self.build("all")
        self.assertEqual(plan["coverage"], "full")
        self.assertEqual(plan["lanePlan"]["class"], train.HEAVY)
        self.git.step(self.fake, now=snapshot.now_utc() + dt.timedelta(hours=1)).run()
        self.assertEqual(self.fake.dispatched, [("ci.yml", name, {"lanes": "all"})])

    def test_only_a_trusted_successful_promotion_proves_a_train_tip(self):
        name, tip, _ = self.build("all")
        self.git.run_on(self.fake, name, tip, conclusion="success")
        step = self.git.step(self.fake)
        step.run()
        self.assertTrue(step.proven_tip(tip))
        record = self.fake.issue_comments[1][-1]
        payload = marker.decode(record["body"])
        with mock.patch.dict(record, user={"login": "mallory"}):
            self.assertFalse(step.proven_tip(tip))
        payload["receipt"]["run"]["conclusion"] = "failure"
        record["body"] = marker.compose("failed", payload)
        self.assertFalse(step.proven_tip(tip))

    def test_live_main_move_cancels_only_own_run_and_preserves_queue(self):
        name, tip, _ = self.build("all")
        self.git.run_on(self.fake, name, tip, status="in_progress")
        self.fake.runs[name].append(dict(self.fake.runs[name][0], id=88, actor={"login": "human"}))
        self.git.write("manual", "manual merge")
        self.git.commit("manual merge")
        base.sh(self.git.work, "push", "-q", "origin", "main")
        self.git.step(self.fake).run()
        self.assertEqual(self.fake.posted("rebuilt"), [1])
        self.assertEqual([p for _, p, _ in self.fake.writes if p.endswith("/cancel")],
                         ["repos/{repo}/actions/runs/77/cancel"])
        self.assertTrue(all("/labels" not in path and method != "PATCH" for method, path, _ in self.fake.writes))
        self.assertIn(("DELETE", f"repos/{{repo}}/git/refs/heads/{name}", None), self.fake.writes)
        self.assertEqual(self.fake.dispatched, [("merge-train.yml", "main", None)])

    def test_obsolete_failure_never_retries_splits_or_ejects(self):
        name, tip, _ = self.build("all")
        self.fake.nodes[1]["headRefOid"] = "f" * 40
        for attempt in (1, 2):
            self.git.run_on(self.fake, name, tip, conclusion="failure", run_attempt=attempt)
            self.git.step(self.fake).run()
        self.assertEqual(self.fake.posted("rebuilt"), [1])
        self.assertFalse(any("/labels" in path or "/actions/runs" in path for _, path, _ in self.fake.writes))

    def test_cancellation_error_keeps_recovery_record_and_ref(self):
        name, tip, _ = self.build("all")
        self.git.run_on(self.fake, name, tip, status="queued")
        removed = self.fake.nodes.pop()
        original = self.fake.rest

        def fail_cancel(path, **kwargs):
            if path.endswith("/cancel"):
                raise GitHubError("HTTP 502")
            return original(path, **kwargs)

        with mock.patch.object(self.fake, "rest", side_effect=fail_cancel):
            self.git.step(self.fake).run()
        self.assertFalse(any(method == "DELETE" for method, _, _ in self.fake.writes))
        self.assertEqual(self.fake.posted("rebuilt"), [1])
        # A restored label and late green cannot undo the retirement.
        self.fake.nodes.append(removed)
        self.git.run_on(self.fake, name, tip, conclusion="success")
        self.git.step(self.fake).run()
        self.assertEqual(self.fake.posted("rebuilt"), [1])
        self.assertIn(("DELETE", f"repos/{{repo}}/git/refs/heads/{name}", None), self.fake.writes)

        self.assertFalse(any(method == "PATCH" for method, _, _ in self.fake.writes))

    def test_pending_main_prevents_a_premature_split_after_a_registration_race(self):
        name, tip, _ = self.build("all")
        self.git.run_on(self.fake, name, tip, conclusion="failure", run_attempt=2)
        self.fake.add_job(77, "Android")
        self.main_run(None, status="queued")
        self.git.step(self.fake).run()
        self.assertFalse(self.fake.writes)
        self.main_run("failure", id=202)
        self.fake.add_job(202, "Android")
        self.git.step(self.fake).run()
        self.assertEqual(self.fake.posted("abandoned"), [1])
        self.assertFalse(self.fake.posted("split"))

    def test_full_gate_fills_slots_without_charging_a_light_overtake(self):
        with mock.patch.object(base.train_step.Step, "lane_classes", return_value={1: train.HEAVY, 2: train.LIGHT}):
            _, _, plan = self.build("all")
        self.assertEqual([m["pr"] for m in plan["members"]], [1, 2])

    def test_partial_recovery_configuration_is_rejected(self):
        for lanes in ("changed", "docs", " ", [], True):
            with self.assertRaises(config.ConfigError):
                config._merge(config.DEFAULTS, {"ci_recovery_lanes": lanes}, "config.json")

    def test_corrupt_recovery_receipts_cannot_prove_coverage(self):
        _, _, plan = self.build("all")
        for fields in ({"coverage": []}, {"recoveryLanes": "docs"}, {"repair": True},
                       {"repair": "no"}, {"lanePlan": {"class": "light", "lanes": ["docs"]}}):
            self.assertFalse(train.valid_plan(dict(plan, **fields)))

    def test_repair_command_publishes_an_exact_head_marker(self):
        args = cli.parser().parse_args(["train", "add", "2", "--repair"])
        prs = [snapshot.summarize_pr(self.fake.nodes[1])]
        with mock.patch.object(cli, "get_snapshot", return_value={"prs": prs}), \
                mock.patch.object(cli, "confirmed_add_head", return_value=self.h2), \
                mock.patch.dict(os.environ, COORD_USER="@alice"), \
                mock.patch.object(cli, "post_comment") as post, mock.patch.object(cli.cache, "invalidate_snapshot"):
            self.assertEqual(cli.cmd_train_add(args, self.fake), 0)
            payload = post.call_args.args[3]
            self.assertEqual((payload["head"], payload["repair"]), (self.h2, True))
            self.assertEqual(payload["human"], "alice")
