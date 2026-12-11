"""A train notice read by a failed wake must reach the next CI host."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_conductor as base  # noqa: E402
from coordlib import cache, conductor, snapshot  # noqa: E402

setUpModule = base.setUpModule
tearDownModule = base.tearDownModule


class TrainTakeoverTests(unittest.TestCase):
    setUp = base.WatcherTests.setUp
    tearDown = base.WatcherTests.tearDown
    tick = base.WatcherTests.tick

    def runner(self, cmd, cwd, env, timeout):
        # The model reads its inbox first, then can stop before doing any work.
        cache.store_cursor(self.gh.repo, env["COORD_AGENT"], snapshot.iso(base.at(self.gh.clock_minutes)), [])
        return base.WatcherTests.runner(self, cmd, cwd, env, timeout)

    def queue_notices(self):
        self.tick(0)
        for minute, event in enumerate(("held", "ejected", "removed"), 1):
            self.gh.post(55, event + " notice", {
                "kind": "train", "v": 1, "agent": "train@actions", "pr": 55,
                "event": event, "hold": "ci-red", "to": ["codex@X:worker", "conductor@*"],
            }, minute)

    def takeover(self):
        standby = base.make_config(os.path.join(self.tmp.name, "standby"), "conductor@B:conductor")
        self.tick(30, config=standby)  # the first leader's lease has expired
        self.tick(35, config=standby)

    def test_failed_wake_cannot_acknowledge_the_train_notices_on_behalf_of_the_next_host(self):
        self.queue_notices()
        self.replies = [base.claude_result("stopped early")]
        self.tick(10)
        self.assertEqual(cache.load_cursor(self.gh.repo, self.config.agent), snapshot.iso(base.at(10)))
        self.takeover()
        self.assertEqual(len(self.runs), 2)
        self.assertEqual(self.runs[-1]["agent"], "conductor@B:conductor")
        for event in ("held", "ejected", "removed"):
            self.assertIn(event + " notice", self.runs[-1]["prompt"])

    def test_successful_run_releases_the_handoff_cursor(self):
        self.queue_notices()
        self.tick(10)
        self.takeover()
        self.assertEqual(len(self.runs), 1)

    def test_escalated_notice_does_not_start_another_round_on_the_standby(self):
        self.queue_notices()
        self.replies = [base.claude_result("stopped early")] * conductor.MAX_ATTEMPTS
        for minute in (6, 7, 8, 9):
            self.tick(minute)
        self.assertEqual(len(self.gh.records("conductor", "escalate")), 1)
        self.takeover()
        self.assertEqual(len(self.runs), conductor.MAX_ATTEMPTS)
