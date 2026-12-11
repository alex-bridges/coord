"""Shared delivery guards for a sender, the daemon and a standalone handoff watcher."""

import datetime as dt
import os
import subprocess
import sys
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from coordlib import budget, cache, handoff, marker, relay, snapshot, wake
from test_autonomous_wake import AGENT_A, AGENT_B, T0, WakeTestBase

OK = subprocess.CompletedProcess([], 0, "RELAYED\n", "")
FAILED = subprocess.CompletedProcess([], 1, "", "failed")


class DeliveryTests(WakeTestBase):
    def setUp(self):
        super().setUp()
        self.runner = mock.Mock(return_value=OK)
        self.repo = self.gh.repo
        self.event = {"id": 42, "from": AGENT_B, "on": 7, "at": snapshot.iso(T0), "trusted": True}
        cache.store_endpoint(self.repo, AGENT_A, {"harness": "claude", "codexThread": "thr-a"})

    def send(self, **kwargs):
        return wake.dispatch_wakes(self.repo, self.event, [AGENT_A], runner=self.runner, now=T0, **kwargs)[0]

    def test_simultaneous_dispatches_share_one_reservation_and_release_the_lock_before_run(self):
        gate = threading.Barrier(2)
        release = threading.Event()
        load = cache.load_wake_state
        seen = threading.local()

        def same_first_read(repo):
            state = load(repo)
            if not getattr(seen, "started", False):
                seen.started = True
                gate.wait(timeout=5)
            return state

        def runner(*args):
            return OK if release.wait(5) else FAILED

        self.runner.side_effect = runner
        with mock.patch.object(cache, "load_wake_state", side_effect=same_first_read), ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(self.send) for _ in range(2)]
            try:
                done, pending = wait(jobs, timeout=3, return_when=FIRST_COMPLETED)
                self.assertEqual(len(done), 1)
                self.assertEqual(done.pop().result()["reason"], "in-flight")
            finally:
                release.set()
            self.assertEqual(pending.pop().result()["status"], "woken")
        self.runner.assert_called_once()
        self.assertEqual(self.send()["reason"], "woken")

    def test_abandoned_lease_expires_and_a_late_result_cannot_erase_the_success(self):
        old = wake.Delivery(self.repo, self.event, AGENT_A, T0, wake.settings())
        self.assertIsNone(old.reserve(check_only=False, relay_timeout=0))
        self.assertEqual(self.send()["reason"], "in-flight")
        expiry = cache.load_wake_state(self.repo)["woken"][old.key]["expires"]
        with mock.patch.object(wake.time, "time", return_value=expiry + 1):
            self.assertEqual(self.send()["status"], "woken")
        old.finish("codex-queue", "failed", "late result")
        self.assertEqual(self.send()["reason"], "woken")
        self.runner.assert_called_once()

    def test_no_adapter_without_a_persisted_reservation(self):
        self.assertEqual(self.send(dry_run=True)["status"], "dry-run")
        self.assertFalse(os.path.exists(cache.wake_state_path(self.repo)))
        with mock.patch.object(cache, "_write"):
            self.assertEqual(self.send()["reason"], "reservation-failed")
        with mock.patch.object(cache, "update_wake_state", return_value={}):
            self.assertEqual(self.send()["reason"], "reservation-failed")
        self.runner.assert_not_called()

    def test_raising_adapter_clears_its_lease_and_honors_backoff(self):
        self.runner.side_effect = OSError("no adapter")
        self.assertEqual(self.send()["status"], "failed")
        self.assertEqual(self.send()["status"], "backoff")
        self.runner.assert_called_once()

    def test_cooldown_also_serializes_different_comments_for_the_same_agent(self):
        pending = wake.Delivery(self.repo, dict(self.event, id=41), AGENT_A, T0, wake.settings())
        self.assertIsNone(pending.reserve(check_only=False, relay_timeout=0))
        self.assertEqual(self.send()["status"], "cooldown")
        pending.finish("codex-queue", "failed", "unavailable")
        self.assertEqual(self.send()["status"], "woken")
        self.runner.assert_called_once()

    def add_handoff(self, **flags):
        cache.store_session(self.repo, AGENT_A, "worker-a", snapshot.iso(T0))
        payload = dict(kind="msg", v=1, agent=AGENT_B, to=[AGENT_A], handoff=True, on=7, **flags)
        comment = self.api.add(7, marker.compose("handoff", payload))
        self.event = wake.event_from_comment(comment, self.repo)

    def standalone(self, at=T0):
        watcher = relay.Watcher(self.gh, self.fail, self.runner, now=at, me=AGENT_B)
        watcher.run(self.api.board())

    def daemon(self):
        daemon = wake.WatchDaemon(self.gh, self.fail, runner=self.runner, now_fn=T0.timestamp, me=AGENT_B)
        daemon.pass_once(snap=self.api.board())

    def test_suppressed_handoffs_remain_available_for_manual_take(self):
        self.add_handoff(wake=False)
        self.add_handoff(turn=9)
        self.daemon()
        self.standalone()
        self.runner.assert_not_called()
        self.assertEqual(len(handoff.open_for(self.api.board(), AGENT_A, T0)), 2)
        self.assertFalse(relay.load_state(self.relay_dir)["handoffs"])

    def test_listener_then_read_cursor_cover_both_wake_paths(self):
        self.add_handoff()
        cache.register_listener(self.repo, AGENT_A, os.getpid(), on=7)
        self.daemon()
        self.standalone()
        cache.store_cursor(self.repo, AGENT_A, snapshot.iso(T0), [self.event["id"]])
        cache.unregister_listener(self.repo, os.getpid())
        self.daemon()
        self.standalone()
        self.runner.assert_not_called()
        self.assertFalse(relay.load_state(self.relay_dir)["handoffs"])

    def test_local_ack_after_board_read_suppresses_fast_and_relay_delivery(self):
        self.add_handoff()
        cache.remember_acked(self.repo, self.event["id"], {"at": snapshot.iso(T0)})
        self.assertEqual(self.send()["reason"], "acknowledged")
        self.daemon()
        self.standalone()
        self.runner.assert_not_called()

    def test_fast_success_prevents_relay_even_after_cooldown(self):
        self.add_handoff()
        self.daemon()
        self.standalone(T0 + dt.timedelta(hours=1))
        self.runner.assert_called_once()
        self.assertEqual(self.runner.call_args.args[0][:2], ["codex", "queue"])
        self.assertFalse(relay.load_state(self.relay_dir)["handoffs"])

    def test_standalone_relay_blocks_fast_delivery_but_keeps_its_durable_retries(self):
        self.add_handoff()
        self.standalone()
        self.assertEqual(self.send()["reason"], "woken")
        self.daemon()
        self.runner.assert_called_once()
        self.standalone(T0 + dt.timedelta(minutes=11))
        self.assertEqual(self.runner.call_count, 2)

    def test_relay_cannot_race_a_fast_adapter_then_can_recover_its_failure(self):
        self.add_handoff()

        def fast(*args):
            self.standalone()
            return FAILED

        self.runner.side_effect = fast
        self.assertEqual(self.send()["status"], "failed")
        self.runner.assert_called_once()
        self.runner.side_effect = None
        self.standalone()
        self.assertEqual(self.runner.call_count, 2)
        self.assertEqual(self.send()["reason"], "woken")

    def test_relay_toggle_and_exception_do_not_consume_fast_attempts(self):
        self.add_handoff()
        with mock.patch.dict(os.environ, {"COORD_WAKE_CLAUDE_RELAY": "0"}):
            self.standalone()
        self.runner.assert_not_called()
        self.runner.side_effect = OSError("relay failed")
        self.standalone()
        self.runner.side_effect = None
        self.assertEqual(self.send()["status"], "woken")
        self.assertEqual(self.runner.call_count, 2)

    def test_relay_defers_reads_and_first_posts_during_budget_hold_but_wakes_locally(self):
        cache.forget_endpoint(self.repo, AGENT_A)
        self.add_handoff()
        interrupted = str(self.event["id"])
        self.add_handoff()
        due = str(self.event["id"])
        self.add_handoff()
        local = str(self.event["id"])
        cache.store_snapshot(self.repo, self.api.board())
        entries = {interrupted: {"attempts": 3, "givingUp": snapshot.iso(T0), "givingUpPosts": 1},
                   due: {"attempts": 3}}
        relay.save_state(self.relay_dir, {"handoffs": entries})
        cache.store_budget(self.repo, {"core": {"remaining": 10, "used": 4990, "at": T0.timestamp(),
                                                 "reset": int(T0.timestamp()) + 60}})
        read, post = mock.Mock(return_value=[]), mock.Mock(return_value={})
        seconds = 0
        daemon = wake.WatchDaemon(self.gh, post, read=read, runner=self.runner, me=AGENT_B,
                                  now_fn=lambda: T0.timestamp() + seconds)
        for seconds in (0, 5, 10):
            self.assertEqual(daemon.pass_once()["poll"]["reason"], "budget-low")
        self.gh.rest_conditional.assert_not_called()
        read.assert_not_called()
        post.assert_not_called()
        self.runner.assert_called_once()
        state = relay.load_state(self.relay_dir)["handoffs"]
        self.assertEqual(state[local]["attempts"], 1)
        self.assertEqual(state[interrupted], entries[interrupted])
        self.assertEqual(state[due], entries[due])

        seconds = 60
        self.gh.app_unavailable = "token unavailable"
        daemon.pass_once()
        read.assert_not_called()
        post.assert_not_called()
        self.gh.app_unavailable = None
        daemon.pass_once()
        read.assert_called_once()
        self.assertEqual([c.args[2]["relayGaveUp"] for c in post.call_args_list], [int(interrupted), int(due)])

    def test_relay_rechecks_app_budget_between_reconciliation_and_post(self):
        cache.forget_endpoint(self.repo, AGENT_A)
        self.add_handoff()
        key = str(self.event["id"])
        entries = {key: {"attempts": 3, "givingUp": snapshot.iso(T0), "givingUpPosts": 1}}
        relay.save_state(self.relay_dir, {"handoffs": entries})
        app = budget.app_principal(7)
        window = {"used": 4000, "at": T0.timestamp(), "reset": int(T0.timestamp()) + 60}
        cache.store_principal(self.repo, app, {"core": {"windows": [window]}})
        read, post = mock.Mock(), mock.Mock(return_value={})
        seconds = 0
        daemon = wake.WatchDaemon(self.gh, post, read=read, runner=self.runner, me=AGENT_B,
                                  now_fn=lambda: T0.timestamp() + seconds)
        with mock.patch.object(self.gh, "principal", return_value=None) as principal:
            def identify_installation(*args):
                principal.return_value = app
                return []

            read.side_effect = identify_installation
            daemon.pass_once(snap=self.api.board())
            seconds = 5  # No conditional poll due, but reconciliation still needs a live budget check.
            daemon.pass_once(snap=self.api.board())
            read.assert_called_once()
            post.assert_not_called()
            self.assertEqual(relay.load_state(self.relay_dir)["handoffs"], entries)
            seconds = 60
            daemon.pass_once(snap=self.api.board())
        self.assertEqual(read.call_count, 2)
        post.assert_called_once()
