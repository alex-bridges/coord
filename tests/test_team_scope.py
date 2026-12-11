"""Multi-maintainer outage recovery and filtered board collision warnings."""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_conductor as base  # noqa: E402
from coordlib import cli, snapshot  # noqa: E402

setUpModule = base.setUpModule
tearDownModule = base.tearDownModule


class ConductorRecoveryTests(unittest.TestCase):
    setUp = base.WatcherTests.setUp
    tearDown = base.WatcherTests.tearDown
    tick = base.WatcherTests.tick
    runner = base.WatcherTests.runner
    message = base.WatcherTests.message

    def start(self, minute, until, human=None):
        payload = {"kind": "outage", "v": 1, "event": "start", "agent": "claude@host:work",
                   "harness": "claude", "until": snapshot.iso(base.at(until)), "reason": "usage limit"}
        if human:
            payload["for"] = human
        self.gh.post(900, "limit reached", payload, minute)

    def test_success_after_personal_reset_never_announces_global_recovery(self):
        self.tick(0)
        self.start(1, 5, "alice")
        for minute in (10, 15):
            self.message(minute - 1, text=f"wake at {minute}")
            self.tick(minute)
        self.assertEqual(len(self.runs), 2)
        self.assertEqual(self.gh.records("outage", "end"), [])
        self.assertTrue(all("Claude was out of usage" not in run["prompt"] for run in self.runs))

    def test_more_recent_personal_window_does_not_hide_global_recovery(self):
        self.tick(0)
        self.start(1, 5)
        self.start(2, 12, "alice")
        self.message(8)
        self.tick(10)
        self.assertEqual(len(self.gh.records("outage", "end")), 1)
        self.assertIn(snapshot.iso(base.at(5)), self.runs[0]["prompt"])
        self.message(13)
        self.tick(15)
        self.assertEqual(len(self.gh.records("outage", "end")), 1)


class BoardCollisionTests(unittest.TestCase):
    def test_filtered_claim_keeps_both_claim_and_hidden_pr_collisions(self):
        alice = {"agent": "codex@mac:a", "human": "alice", "issue": 1, "files": ["src/"], "pr": None}
        bob = {"agent": "codex@mac:b", "human": "bob", "issue": 1, "files": ["src/a.py"], "pr": None}
        hidden = {"number": 9, "branch": "other", "author": "bob", "files": ["src/a.py"]}
        overlaps = snapshot.overlaps([hidden], [alice, bob])
        self.assertEqual(len(overlaps), 3)
        board = {"prs": [hidden], "claims": [alice, bob], "overlaps": overlaps}
        for filters in ({"mine": True, "me": alice["agent"]}, {"owner": "@ALICE"}):
            with self.subTest(filters=filters), mock.patch.object(cli.identity, "human_user", return_value="alice"):
                view, _ = cli.filter_snapshot(board, **filters)
                self.assertEqual(view["claims"], [alice])
                self.assertEqual(view["prs"], [])
                self.assertEqual(view["overlaps"], [overlaps[0], overlaps[2]])

    def test_linked_claim_keeps_pr_collisions_for_expected_paths_and_secondary_owners(self):
        claims = [
            {"agent": "codex@mac:b", "human": "bob", "issue": 1, "pr": 9, "files": ["docs/a"]},
            {"agent": "codex@mac:a", "human": "alice", "issue": 2, "pr": 9, "files": ["src/a.py"]},
            {"agent": "codex@mac:c", "human": "carol", "issue": 3, "pr": None, "files": ["src/a.py"]},
        ]
        prs = [{"number": 9, "branch": "shared", "author": "bob", "files": ["docs/a"]}]
        board = {"prs": prs, "claims": claims, "overlaps": snapshot.overlaps(prs, claims)}
        self.assertEqual(len(board["overlaps"]), 1)
        view, _ = cli.filter_snapshot(board, owner="alice", path_prefix="src")
        self.assertEqual(view["claims"], [claims[1]])
        self.assertEqual(view["prs"], prs)
        self.assertEqual(view["overlaps"], board["overlaps"])
