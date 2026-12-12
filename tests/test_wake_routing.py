"""Offline regressions for cold listeners, endpoint-only routing and launchd."""
import contextlib
import datetime as dt
import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from test_autonomous_wake import AGENT_A, AGENT_B, AGENT_C, WakeTestBase
from coordlib import cache, config, marker, snapshot, wake
from coordlib.gh import GitHubError


class RoutingTests(WakeTestBase):
    def message(self, number=42, minutes=10, target=AGENT_B, login="o", **extra):
        payload = dict(kind="msg", v=1, agent=AGENT_A, to=[target], on=number, **extra)
        return self.api.add(number, marker.compose("waiting", payload),
                            at=snapshot.iso(snapshot.now_utc() - dt.timedelta(minutes=minutes)), login=login)

    def test_filtered_wait_reads_board_and_bus_once_without_skipping_unread_inbox(self):
        hidden = self.message(41, minutes=20)
        fyi = self.message(wake=False)
        old = self.message()
        duplicate = self.message(minutes=3)
        cache.store_snapshot(self.gh.repo, self.api.board())
        for comment in (duplicate, self.message(minutes=1)):
            cache.append_event(self.gh.repo, wake.event_from_comment(comment, self.gh.repo))
        result = wake.wait_for_messages(self.gh, AGENT_B, on_number=42, timeout=0.05)
        self.assertEqual([i["id"] for i in result["items"]], [old["id"], duplicate["id"], comment["id"]])
        self.assertEqual(self.api.calls, [])
        code, out, err = self.run_cli(["inbox", "--json"], AGENT_B)
        self.assertEqual(code, 0, err)
        self.assertEqual([i["id"] for i in json.loads(out)["items"]], [hidden["id"], fyi["id"]])

    def test_snapshot_honors_cursor_trust_peek_and_fyi(self):
        self.message(minutes=30)
        self.message(minutes=2, login="untrusted")
        notice = self.message(minutes=1, wake=False)
        cache.store_snapshot(self.gh.repo, self.api.board())
        original = snapshot.iso(snapshot.now_utc() - dt.timedelta(minutes=10))
        cache.store_cursor(self.gh.repo, AGENT_B, original)
        result = wake.wait_for_messages(self.gh, AGENT_B, include_fyi=True, peek=True, timeout=0.05)
        self.assertEqual([i["id"] for i in result["items"]], [notice["id"]])
        self.assertEqual(cache.load_cursor(self.gh.repo, AGENT_B), original)
        self.assertEqual(cache.load_seen_ids(self.gh.repo, AGENT_B), [])
        self.assertEqual(self.api.calls, [])

    def test_cold_wait_uses_inbox_lookback_and_does_not_force_a_second_poll(self):
        old = self.message(minutes=60)
        result = wake.wait_for_messages(self.gh, AGENT_B, timeout=0.05)
        self.assertEqual([i["id"] for i in result["items"]], [old["id"]])
        anchor = self.api.calls[0][1].split("since=")[1].split("&")[0]
        self.assertLess(anchor, old["created_at"])
        self.assertEqual(wake.wait_for_messages(self.gh, AGENT_B, timeout=0.05)["items"], [])
        self.assertEqual(len(self.api.calls), 1)

    def test_wait_widens_a_daemons_short_window_once_even_past_higher_ids(self):
        old = self.message(minutes=10)
        self.message(minutes=0, target=AGENT_C)

        def since_only(path, etag=None):
            since = path.split("since=")[1].split("&")[0]
            return [c for c in self.api.comments if c["created_at"] > since], '"tag"', False, {}

        self.gh.rest_conditional.side_effect = since_only
        self.assertEqual(wake.poll_github_comments(self.gh, self.gh.repo)["newEvents"], 1)
        result = wake.wait_for_messages(self.gh, AGENT_B, timeout=0.05)
        self.assertEqual([i["id"] for i in result["items"]], [old["id"]])
        self.assertEqual(wake.wait_for_messages(self.gh, AGENT_B, timeout=0.05)["items"], [])
        self.assertEqual(self.gh.rest_conditional.call_count, 2)

    def test_active_waiter_sees_a_watchers_board_only_refresh(self):
        daemon = self.daemon()
        self.message(target="#42", minutes=0)
        current = self.api.board(claims=[{"agent": AGENT_B, "issue": 42}])

        def tick(seconds):
            lock.close()
            self.clock += seconds
            daemon.pass_once()

        # The waiter cannot refresh while another reader owns the routing lock.
        with contextlib.ExitStack() as lock, mock.patch.object(snapshot, "build", return_value=current) as build:
            self.assertTrue(lock.enter_context(cache.routing_lock(self.gh.repo)))
            result = wake.wait_for_messages(self.gh, AGENT_B, timeout=1, now_fn=lambda: self.clock, sleep_fn=tick)
        self.assertEqual(result["status"], "message")
        build.assert_called_once()
        self.runner.assert_not_called()

    def test_standalone_waiter_refreshes_claim_once_and_shares_the_result(self):
        msg = self.message(target="#42")
        current = self.api.board(claims=[{"agent": AGENT_B, "issue": 42}])
        with mock.patch.object(snapshot, "build", return_value=current) as build:
            for _ in range(2):
                result = wake.wait_for_messages(self.gh, AGENT_B, timeout=0.05, peek=True)
                self.assertEqual([e["id"] for e in result["items"]], [msg["id"]])
        build.assert_called_once()
        self.gh.rest_conditional.assert_called_once()

    def test_standalone_waiter_replaces_invalidated_preclaim_board(self):
        msg = self.message(target="#42")
        old = self.api.board(claims=[{"agent": AGENT_C, "issue": 42}])
        cache.store_snapshot(self.gh.repo, old)
        cache.append_event(self.gh.repo, wake.event_from_comment(msg, self.gh.repo, snap=old))
        cache.invalidate_snapshot(self.gh.repo)
        current = self.api.board(claims=[{"agent": AGENT_B, "issue": 42}])
        with mock.patch.object(snapshot, "build", return_value=current) as build:
            result = wake.wait_for_messages(self.gh, AGENT_B, timeout=0.05)
            self.assertEqual([e["id"] for e in result["items"]], [msg["id"]])
            result = wake.wait_for_messages(self.gh, AGENT_C, timeout=0.05)
            self.assertEqual(result["items"], [])
        build.assert_called_once()

    def test_standalone_waiter_recovers_a_participant_from_an_empty_saved_route(self):
        prior = self.message(target=AGENT_B, minutes=10)
        msg = self.message(target="#42", minutes=0)
        event = wake.event_from_comment(msg, self.gh.repo)
        self.assertEqual(event["resolvedTo"], [])
        cache.append_event(self.gh.repo, event)
        cache.store_cursor(self.gh.repo, AGENT_B, snapshot.iso(snapshot.now_utc()), [prior["id"]])
        with mock.patch.object(snapshot, "build", return_value=self.api.board()) as build:
            result = wake.wait_for_messages(self.gh, AGENT_B, timeout=0.05)
        build.assert_called_once()
        self.assertEqual([item["id"] for item in result["items"]], [msg["id"]])

    def test_waiter_retries_routing_on_budget_recovery_without_new_events(self):
        msg = self.message(target="#42")
        cache.append_event(self.gh.repo, wake.event_from_comment(msg, self.gh.repo))
        current = self.api.board(claims=[{"agent": AGENT_B, "issue": 42}])
        clock = [0.0]
        now = snapshot.now_utc().timestamp()
        cache.store_budget(self.gh.repo, {"core": {"remaining": 2, "used": 4998, "at": now, "reset": int(now) + 10}})

        def tick(seconds):
            self.assertEqual(build.call_count, 0)
            clock[0] += seconds

        with mock.patch.object(snapshot, "build", return_value=current) as build:
            result = wake.wait_for_messages(self.gh, AGENT_B, timeout=20, interval=15,
                                            now_fn=lambda: clock[0], sleep_fn=tick)
        self.assertEqual(result["status"], "message")
        self.assertEqual(clock[0], 15)
        build.assert_called_once()

    def test_explicit_subscription_does_not_need_claim_routing(self):
        self.message(target="#42")
        with mock.patch.object(snapshot, "build") as build:
            result = wake.wait_for_messages(self.gh, AGENT_B, on_number=42, timeout=0.05)
        self.assertEqual(result["status"], "message")
        build.assert_not_called()

    def test_checked_stop_hook_refreshes_thread_ownership_without_a_daemon(self):
        self.message(target="#42", minutes=0)
        current = self.api.board(claims=[{"agent": AGENT_B, "issue": 42}])
        # The mocked CLI builds a board by calling self.api.board().
        with mock.patch.object(self.api, "board", return_value=current) as build:
            cmd = ["hook", "stop", "--harness", "claude", "--check-github"]
            code, out, err = self.run_cli(cmd, AGENT_B, stdin_text="{}")
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out).get("decision"), "block")
            self.assertEqual(json.loads(self.run_cli(cmd, AGENT_B, stdin_text="{}")[1]), {})
            build.assert_called_once()

    def test_stop_hook_refresh_obeys_opt_in_and_live_budget(self):
        msg = self.message(target="#42", minutes=0)
        cache.store_snapshot(self.gh.repo, self.api.board())
        cache.invalidate_snapshot(self.gh.repo)
        cache.append_event(self.gh.repo, wake.event_from_comment(msg, self.gh.repo))
        current = self.api.board(claims=[{"agent": AGENT_B, "issue": 42}])
        with mock.patch.object(self.api, "board", return_value=current) as build:
            cmd = ["hook", "stop", "--harness", "claude"]
            self.assertEqual(json.loads(self.run_cli(cmd, AGENT_B, stdin_text="{}")[1]), {})
            now = snapshot.now_utc().timestamp()
            cache.store_budget(self.gh.repo, {"core": {"remaining": 2, "used": 4998,
                                                       "at": now, "reset": int(now) + 300}})
            cmd.append("--check-github")
            self.assertEqual(json.loads(self.run_cli(cmd, AGENT_B, stdin_text="{}")[1]), {})
            build.assert_not_called()
            self.assertFalse(self.api.calls)
            cache.store_budget(self.gh.repo, {})
            self.assertEqual(json.loads(self.run_cli(cmd, AGENT_B, stdin_text="{}")[1]).get("decision"), "block")
            build.assert_called_once()

    def daemon(self):
        cache.store_endpoint(self.gh.repo, AGENT_B, {"harness": "codex", "codexThread": "current"})
        self.clock = snapshot.now_utc().timestamp()
        self.runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        return wake.WatchDaemon(self.gh, mock.Mock(), runner=self.runner, me=AGENT_A,
                                now_fn=lambda: self.clock, state_directory=self.relay_dir)

    def test_cold_wait_survives_compaction_during_first_poll(self):
        old = self.message()
        for _ in range(5):
            self.message(target=AGENT_C)
        with mock.patch.object(cache, "EVENTS_MAX_LINES", 4), mock.patch.object(cache, "EVENTS_KEEP_LINES", 2):
            result = wake.wait_for_messages(self.gh, AGENT_B, timeout=0.1)
        self.assertNotIn(old["id"], [item["id"] for item in cache.read_events(self.gh.repo)])
        self.assertEqual([i["id"] for i in result["items"]], [old["id"]])

    def test_terminal_handoffs_do_not_launch_an_endpoint(self):
        daemon = self.daemon()
        taken = self.message(handoff=True)
        failed = self.message(handoff=True)
        self.message(target=AGENT_A, ack=taken["id"])
        self.message(target=AGENT_A, relayGaveUp=failed["id"])
        daemon.pass_once()
        self.runner.assert_not_called()

    def test_filtered_listener_only_suppresses_its_sender(self):
        daemon = self.daemon()
        self.message(handoff=True, minutes=0)
        cache.store_session(self.gh.repo, AGENT_B, "claude-worker", snapshot.iso(snapshot.now_utc()))
        cache.register_listener(self.gh.repo, AGENT_B, os.getpid(), on=42, from_agent="claude@*")
        daemon.pass_once(snap=self.api.board())
        self.runner.assert_not_called()
        cache.register_listener(self.gh.repo, AGENT_B, os.getpid(), on=42, from_agent=AGENT_C)
        daemon.pass_once(snap=self.api.board())
        self.runner.assert_called_once()
        self.assertEqual(self.runner.call_args.args[0][:2], ["codex", "queue"])

    def test_remote_ack_stops_scheduled_relay_even_with_a_stale_board(self):
        clock = [snapshot.now_utc().timestamp()]
        cache.store_session(self.gh.repo, AGENT_B, "claude-worker", snapshot.iso(snapshot.now_utc()))
        item = self.message(handoff=True, minutes=0)
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "RELAYED", ""))
        daemon = wake.WatchDaemon(self.gh, self.fail, runner=runner, me=AGENT_A,
                                  now_fn=lambda: clock[0], state_directory=self.relay_dir)
        with mock.patch.object(snapshot, "build", return_value=self.api.board()) as build:
            daemon.pass_once()
            runner.assert_called_once()
            self.message(target=AGENT_A, ack=item["id"], wake=False, minutes=0)
            clock[0] += 30
            daemon.pass_once()
            clock[0] += 660
            daemon.pass_once()
        runner.assert_called_once()
        build.assert_called_once()

    def test_untrusted_board_participant_cannot_route_a_later_trusted_send(self):
        daemon = self.daemon()
        self.message(login="outsider", minutes=1)
        self.message(target="#42", minutes=0)
        with mock.patch.object(snapshot, "build", return_value=self.api.board()):
            daemon.pass_once()
        self.runner.assert_not_called()

    def test_endpoint_only_refresh_replaces_previous_owner_after_other_process_polled(self):
        daemon = self.daemon()
        cache.store_endpoint(self.gh.repo, AGENT_C, {"harness": "codex", "codexThread": "former"})
        cache.store_snapshot(self.gh.repo, self.api.board(claims=[{"agent": AGENT_C, "issue": 42}]))
        self.message(target="#42", minutes=0)
        wake.poll_github_comments(self.gh, self.gh.repo)
        self.assertEqual(cache.read_events(self.gh.repo)[0]["resolvedTo"], [AGENT_C])
        current = self.api.board(claims=[{"agent": AGENT_B, "issue": 42}])
        with mock.patch.object(snapshot, "build", return_value=current) as build:
            daemon.pass_once()
            self.clock += 30
            daemon.pass_once()
        build.assert_called_once()
        self.runner.assert_called_once()
        self.assertIn("current", self.runner.call_args.args[0])

    def test_cold_endpoint_retries_failed_refresh_after_interval_even_on_304(self):
        daemon = self.daemon()
        self.message(target="#42", minutes=0)
        current = self.api.board(claims=[{"agent": AGENT_B, "issue": 42}])
        with mock.patch.object(snapshot, "build", side_effect=[GitHubError("offline"), current]) as build:
            daemon.pass_once()
            self.clock += 1
            daemon.pass_once()
            self.runner.assert_not_called()
            build.assert_called_once()
            self.clock += 15
            daemon.pass_once()
        self.runner.assert_called_once()
        self.assertEqual(build.call_count, 2)

    def test_no_board_scan_for_direct_messages_untrusted_threads_or_fyi(self):
        daemon = self.daemon()
        self.message(target="#42", minutes=0, login="unknown")
        self.message(target="#42", minutes=0, wake=False)
        self.message(minutes=0)
        with mock.patch.object(snapshot, "build") as build:
            daemon.pass_once()
            self.clock += 60
            daemon.pass_once()
        build.assert_not_called()
        self.runner.assert_called_once()

    def test_idle_daemon_coalesces_work_but_not_local_delivery(self):
        daemon = self.daemon()
        start = self.clock
        item = self.message(minutes=0)
        self.api.comments.clear()

        def tick(seconds):
            self.clock += seconds
            if self.clock == start + 1:
                cache.append_event(self.gh.repo, wake.event_from_comment(item, self.gh.repo))

        daemon.sleep_fn = tick
        with mock.patch.object(wake, "_write_watch_status") as heartbeat:
            daemon.run(max_loops=9)
        self.assertEqual(heartbeat.call_count, 2)
        self.assertEqual(self.gh.rest_conditional.call_count, 1)
        self.runner.assert_called_once()

    def install(self, run=False):
        return wake.install_watch_launchd(self.gh.repo, "coord", launch_agents_dir=self.tmp.name,
                                          log_dir=self.tmp.name, run_launchctl=run)

    def test_tmux_requires_opt_in_and_never_types_at_a_shell_prompt(self):
        cache.store_endpoint(self.gh.repo, AGENT_B, {"harness": "codex", "tmuxPane": "%9"})
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "%9 zsh\n", ""))
        event = wake.event_from_comment(self.message(), self.gh.repo)
        wake.dispatch_wakes(self.gh.repo, event, [AGENT_B], runner=runner)
        runner.assert_not_called()
        with mock.patch.dict(config.get("wake"), allow_tmux=True):
            wake.dispatch_wakes(self.gh.repo, event, [AGENT_B], runner=runner)
        runner.assert_called_once()
        self.assertIn("display-message", runner.call_args.args[0])

    def test_install_defaults_to_configured_poll_interval(self):
        code, out, err = self.run_cli(["watch", "install", "--dry-run", "--json"], AGENT_B,
                                      env_extra={"COORD_WAKE_POLL_INTERVAL": "43"})
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["interval"], 43)

    def test_installed_watcher_keeps_config_state_and_safety_switches(self):
        root = Path(self.tmp.name)
        cfg = root / ".coord" / "config.json"
        cfg.parent.mkdir()
        cfg.write_text(json.dumps({"state_dir_name": "company-coord", "owner_login": "alice"}))
        del os.environ["COORD_CONFIG"]
        with mock.patch.object(config, "_repo_root", return_value=str(root)), \
                mock.patch.dict(os.environ, COORD_WAKE_TMUX="0", GH_TOKEN="private", COORD_AGENT=AGENT_A):
            job = plistlib.loads(Path(self.install()["plist"]).read_bytes())
        env = job["EnvironmentVariables"]
        self.assertEqual(job["WorkingDirectory"], os.getcwd())
        self.assertEqual(env["COORD_CONFIG"], str(cfg))
        self.assertEqual(env["COORD_CACHE_DIR"], self.cache_dir)
        self.assertEqual(env["COORD_RELAY_STATE_DIR"], self.relay_dir)
        self.assertNotIn("COORD_AGENT", env)
        self.assertNotIn("GH_TOKEN", env)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertFalse(wake.settings()["allowTmux"])
            self.assertEqual(config.get("owner_login"), "alice")
            self.assertEqual(cache.state_dir_name(), "company-coord")

    def test_install_reports_bootstrap_failure(self):
        failed = subprocess.CompletedProcess([], 5, "", "bootstrap refused")
        with mock.patch.object(wake.shutil, "which", return_value="/bin/launchctl"), \
                mock.patch.object(subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(RuntimeError, "bootstrap refused"):
                self.install(run=True)
