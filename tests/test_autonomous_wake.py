"""Autonomous agent-to-agent wake system: identity, ETag 304 polling, local event bus,
--on #N resolution, --fyi, cross-machine turn-cap circuit breaker, pluggable adapters,
`coord wait`, `coord watch`, and `coord hook`.

All tests run offline with in-memory fakes (zero real GitHub calls or LLM runs).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from email.message import Message
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

from coordlib import EXIT_OK, EXIT_TIMEOUT, EXIT_USAGE, budget, cache, cli, compat, config, identity, marker, relay, snapshot, wake
from coordlib.gh import GitHub, GitHubError, NotFound

T0 = dt.datetime(2030, 6, 1, 12, 0, tzinfo=dt.timezone.utc)
AGENT_A = "claude@workstation:repo-aaaaaaaaaaaaaaaa"
AGENT_B = "codex@workstation:repo-bbbbbbbbbbbbbbbb"
AGENT_C = "agy@workstation:repo-cccccccccccccccc"


class FakeCommentsApi:
    """In-memory GitHub comments API supporting conditional ETag / 304 responses."""

    def __init__(self, owner_login="o"):
        self.comments = []
        self.calls = []
        self.next_id = 8000
        self.owner_login = owner_login
        self.etag_counter = 0
        self.strip_etag = False

    def current_etag(self):
        if self.strip_etag:
            return None
        return f'W/"etag-{len(self.comments)}-{self.etag_counter}"'

    def add(self, number, body, at=None, login=None, account_type="User"):
        self.next_id += 1
        self.etag_counter += 1
        comment = {
            "id": self.next_id,
            "body": body,
            "created_at": at or snapshot.iso(T0),
            "issue_url": f"https://api.github.com/repos/o/r/issues/{number}",
            "html_url": f"https://github.com/o/r/issues/{number}#issuecomment-{self.next_id}",
            "user": {"login": login or self.owner_login, "type": account_type},
        }
        self.comments.append(comment)
        return comment

    def rest(self, path, method="GET", body=None):
        self.calls.append((method, path))
        if method == "POST" and path.endswith("/comments"):
            number = int(path.split("/")[-2])
            return self.add(number, body["body"], snapshot.iso(snapshot.now_utc()))
        if method == "GET" and "/issues/comments/" in path:
            wanted = int(path.rsplit("/", 1)[-1])
            return next(c for c in self.comments if c["id"] == wanted)
        if "issues?labels=" in path:
            return [{"number": 1001}]
        return []

    def rest_paginated(self, path):
        self.calls.append(("GET", path))
        if "issues/comments" in path:
            return list(self.comments)
        return []

    def rest_conditional(self, path, etag=None):
        self.calls.append(("COND_GET", path, etag))
        cur = self.current_etag()
        if etag and cur and etag == cur:
            return None, cur, True, {"etag": cur}
        return list(self.comments), cur, False, ({"etag": cur} if cur else {})

    def board(self, claims=(), prs=()):
        messages = [
            c for c in map(snapshot.coord_comment, self.comments)
            if c is not None and (c["payload"].get("kind") == "msg" or marker.recipients(c["payload"]))
        ]
        return {
            "schema": 1,
            "generatedAt": snapshot.iso(T0),
            "repo": "o/r",
            "main": {"name": "main", "sha": "abc"},
            "prs": list(prs),
            "claims": list(claims),
            "overlaps": [],
            "train": [],
            "runs": {"running": [], "queued": []},
            "messages": messages,
            "outages": [],
            "conductor": None,
            "staleClaims": [],
            "claimComments": [],
        }


class WakeTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache_dir = os.path.join(self.tmp.name, "cache")
        self.relay_dir = os.path.join(self.tmp.name, "relay")
        self.patcher = mock.patch.dict(os.environ, {
            "COORD_CACHE_DIR": self.cache_dir,
            "COORD_RELAY_STATE_DIR": self.relay_dir,
            "COORD_CONFIG": os.devnull,
        }, clear=True)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        config._cache.clear()
        self.gh = GitHub("o/r", transport="http")
        self.api = FakeCommentsApi()
        for attr, fn in (
            ("rest", self.api.rest),
            ("rest_paginated", self.api.rest_paginated),
            ("rest_conditional", self.api.rest_conditional),
        ):
            p = mock.patch.object(self.gh, attr, side_effect=fn)
            p.start()
            self.addCleanup(p.stop)

    def run_cli(self, argv, me, *, stdin_text=None, branch="feat/test", board=None, env_extra=None):
        if board is not None:
            cache.store_snapshot(self.gh.repo, board)
        out, err = io.StringIO(), io.StringIO()
        patched_env = mock.patch.dict(os.environ, env_extra or {})
        stdin_ctx = mock.patch.object(sys, "stdin", io.StringIO(stdin_text)) if stdin_text is not None else contextlib.nullcontext()
        with patched_env, stdin_ctx, \
                mock.patch.object(self.gh, "rest", side_effect=self.api.rest), \
                mock.patch.object(self.gh, "rest_paginated", side_effect=self.api.rest_paginated), \
                mock.patch.object(self.gh, "rest_conditional", side_effect=self.api.rest_conditional), \
                mock.patch.object(cli, "gate", return_value=None), \
                mock.patch.object(cli.identity, "agent_id", return_value=me), \
                mock.patch.object(cli.identity, "git_branch", return_value=branch), \
                mock.patch.object(cli, "down_warnings", return_value=[]), \
                mock.patch.object(cli.snapshot, "build", side_effect=lambda gh, now=None: self.api.board()), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.run(cli.parser().parse_args(argv), self.gh)
        return code, out.getvalue(), err.getvalue()


class IdentityAndCompatTests(unittest.TestCase):
    def test_agy_detection_and_nested_harness_precedence(self):
        self.assertEqual(identity.detect_harness({"ANTIGRAVITY_AGENT": "1"}, "/repo"), "agy")
        self.assertEqual(identity.detect_harness({"ANTIGRAVITY_CONVERSATION_ID": "conv-1"}, "/repo"), "agy")
        self.assertEqual(identity.detect_harness({"ANTIGRAVITY_AGENT": "1", "CLAUDECODE": "1"}, "/repo"), "claude")
        self.assertEqual(identity.detect_harness({"ANTIGRAVITY_AGENT": "1", "CODEX_THREAD_ID": "t-1"}, "/repo"), "codex")

    def test_agy_conversation_id_gives_distinct_stable_addresses(self):
        with mock.patch.object(identity, "git_toplevel", return_value="/tmp/repo"), \
                mock.patch.object(identity, "detect_host", return_value="mac"):
            id1 = identity.agent_id({"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_CONVERSATION_ID": "conv-1"})
            id2 = identity.agent_id({"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_CONVERSATION_ID": "conv-2"})
            self.assertTrue(id1.startswith("agy@mac:repo-"))
            self.assertNotEqual(id1, id2)
            self.assertEqual(id1, identity.agent_id({"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_CONVERSATION_ID": "conv-1"}))

    def test_pid_alive_checks_current_and_invalid_pids(self):
        self.assertTrue(compat.pid_alive(os.getpid()))
        for bad in (0, -1, True, "123", 999_999_999):
            self.assertFalse(compat.pid_alive(bad))


class ConditionalPollingTests(WakeTestBase):
    def test_http_rest_conditional_handles_200_and_304(self):
        gh = GitHub("o/r", transport="http", token="ghp_testtoken1234567890")
        hdrs_200 = Message()
        hdrs_200["ETag"] = 'W/"abc"'
        hdrs_200["X-RateLimit-Remaining"] = "4990"
        hdrs_200["X-RateLimit-Used"] = "10"
        hdrs_200["X-RateLimit-Reset"] = str(int(T0.timestamp()) + 3600)

        class FakeResp:
            def __init__(self, body, headers):
                self._body = body
                self.headers = headers

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return self._body.encode()

        hdrs_304 = Message()
        hdrs_304["ETag"] = 'W/"abc"'
        hdrs_304["X-RateLimit-Remaining"] = "4990"
        hdrs_304["X-RateLimit-Used"] = "10"
        hdrs_304["X-RateLimit-Reset"] = str(int(T0.timestamp()) + 3600)

        err_304 = urllib.error.HTTPError("https://api.github.com/repos/o/r/issues/comments", 304, "Not Modified", hdrs_304, None)
        with mock.patch("coordlib.gh.api_open", side_effect=[FakeResp("[]", hdrs_200), err_304]):
            data1, etag1, not_mod1, _ = gh.rest_conditional("repos/{repo}/issues/comments")
            data2, etag2, not_mod2, _ = gh.rest_conditional("repos/{repo}/issues/comments", etag=etag1)
        self.assertEqual((data1, etag1, not_mod1), ([], 'W/"abc"', False))
        self.assertEqual((data2, etag2, not_mod2), (None, 'W/"abc"', True))

    def test_gh_transport_rest_conditional_handles_exit_1_on_304(self):
        raw_304 = (
            "HTTP/2.0 304 Not Modified\r\n"
            "Etag: \"abc123\"\r\n"
            "X-Ratelimit-Remaining: 4800\r\n"
            "X-Ratelimit-Used: 200\r\n"
            f"X-Ratelimit-Reset: {int(T0.timestamp()) + 3600}\r\n\r\n"
        )
        raw_200 = (
            "HTTP/2.0 200 OK\r\n"
            "Etag: \"def456\"\r\n"
            "X-Ratelimit-Remaining: 4799\r\n"
            "X-Ratelimit-Used: 201\r\n"
            f"X-Ratelimit-Reset: {int(T0.timestamp()) + 3600}\r\n\r\n"
            '[{"id": 1}]'
        )
        raw_404 = "HTTP/2.0 404 Not Found\r\n\r\n{\"message\": \"Not Found\"}"
        outputs = [
            subprocess.CompletedProcess([], 0, raw_200, ""),
            subprocess.CompletedProcess([], 1, raw_304, "gh: Not Modified (HTTP 304)"),
            subprocess.CompletedProcess([], 1, raw_404, ""),
        ]
        gh = GitHub("o/r", runner=lambda args, stdin: outputs.pop(0), transport="gh")
        data1, etag1, mod1, _ = gh.rest_conditional("repos/{repo}/issues/comments")
        data2, etag2, mod2, _ = gh.rest_conditional("repos/{repo}/issues/comments", etag=etag1)
        self.assertEqual((data1, etag1, mod1), ([{"id": 1}], '"def456"', False))
        self.assertEqual((data2, etag2, mod2), (None, '"abc123"', True))
        with self.assertRaises(NotFound):
            gh.rest_conditional("repos/{repo}/issues/comments")

    def test_poll_github_comments_pins_anchor_tracks_304_and_coalesces(self):
        self.api.add(42, marker.compose("hello", {"kind": "msg", "v": 1, "agent": AGENT_B, "to": [AGENT_A]}),
                     at=snapshot.iso(T0))
        t = [T0.timestamp()]
        r1 = wake.poll_github_comments(self.gh, "o/r", interval=15.0, now_fn=lambda: t[0])
        self.assertTrue(r1["polled"])
        self.assertFalse(r1["notModified"])
        self.assertEqual(r1["newEvents"], 1)
        anchor1 = cache.load_poll_state("o/r")["anchor"]

        # Within interval -> coalesced skip (no GitHub call)
        t[0] += 5.0
        r_skip = wake.poll_github_comments(self.gh, "o/r", interval=15.0, now_fn=lambda: t[0])
        self.assertFalse(r_skip["polled"])
        self.assertEqual(r_skip["reason"], "interval")

        # After interval with no new comments -> 304 Not Modified, pinned anchor unchanged
        t[0] += 15.0
        r2 = wake.poll_github_comments(self.gh, "o/r", interval=15.0, now_fn=lambda: t[0])
        self.assertTrue(r2["polled"])
        self.assertTrue(r2["notModified"])
        st = cache.load_poll_state("o/r")
        self.assertEqual(st["anchor"], anchor1)
        self.assertEqual(st["notModifiedCount"], 1)

        # Stripped ETag enforces 30s minimum interval
        self.api.strip_etag = True
        self.api.add(42, marker.compose("msg2", {"kind": "msg", "v": 1, "agent": AGENT_B, "to": [AGENT_A]}),
                     at=snapshot.iso(T0 + dt.timedelta(seconds=25)))
        t[0] += 15.0
        r3 = wake.poll_github_comments(self.gh, "o/r", interval=15.0, now_fn=lambda: t[0])
        self.assertTrue(r3["polled"])
        t[0] += 20.0  # >15s but <30s floor when etagSupported is False
        r4 = wake.poll_github_comments(self.gh, "o/r", interval=15.0, now_fn=lambda: t[0])
        self.assertFalse(r4["polled"])
        self.assertEqual(r4["reason"], "interval")

        # Budget low skips polling without error
        cache.store_budget("o/r", {"core": {"remaining": 10, "used": 4990,
                                             "at": t[0], "reset": int(t[0]) + 1800}})
        r5 = wake.poll_github_comments(self.gh, "o/r", interval=1.0, force=True, now_fn=lambda: t[0] + 100.0)
        self.assertFalse(r5["polled"])
        self.assertEqual(r5["reason"], "budget-low")

        # Held poll.lock skips cleanly
        with cache.poll_lock("o/r", timeout_seconds=1.0) as held:
            self.assertTrue(held)
            r6 = wake.poll_github_comments(self.gh, "o/r", interval=1.0, force=True, now_fn=lambda: t[0] + 200.0)
            self.assertFalse(r6["polled"])
            self.assertEqual(r6["reason"], "locked")

    def test_poll_advances_anchor_when_page_fills_threshold(self):
        for i in range(55):
            self.api.add(42, marker.compose(f"m{i}", {"kind": "msg", "v": 1, "agent": AGENT_B, "to": [AGENT_A]}),
                         at=snapshot.iso(T0 + dt.timedelta(seconds=i)))
        res = wake.poll_github_comments(self.gh, "o/r", interval=15.0, now_fn=lambda: T0.timestamp() + 100)
        self.assertEqual(res["newEvents"], 55)
        st = cache.load_poll_state("o/r")
        self.assertIsNone(st["etag"])  # reset because anchor moved


class LocalCacheTests(WakeTestBase):
    def test_events_dedupe_and_compaction(self):
        with mock.patch.object(cache, "EVENTS_MAX_LINES", 6), mock.patch.object(cache, "EVENTS_KEEP_LINES", 3):
            for i in range(1, 5):
                seq = cache.append_event("o/r", {"id": 100 + i, "from": AGENT_A, "to": [AGENT_B]})
                self.assertEqual(seq, i)
            dup = cache.append_event("o/r", {"id": 102, "from": AGENT_A, "to": [AGENT_B]})
            self.assertEqual(dup, 2)
            for i in range(5, 8):
                cache.append_event("o/r", {"id": 100 + i, "from": AGENT_A, "to": [AGENT_B]})
            rows = cache.read_events("o/r")
            self.assertEqual(len(rows), 3)
            self.assertEqual([r["id"] for r in rows], [105, 106, 107])

    def test_endpoints_validation_and_pruning(self):
        self.assertIsNotNone(cache.tmux_pane_error("not-a-pane"))
        self.assertIsNone(cache.tmux_pane_error("%12"))
        self.assertIsNotNone(cache.codex_thread_error("bad thread"))
        self.assertIsNotNone(cache.tmux_socket_error("relative/path"))
        old_iso = snapshot.iso(T0 - dt.timedelta(days=10))
        new_iso = snapshot.iso(T0)
        self.assertTrue(cache.store_endpoint("o/r", AGENT_A, {"harness": "codex", "codexThread": "t-old", "lastSeen": old_iso}))
        self.assertTrue(cache.store_endpoint("o/r", AGENT_B, {"harness": "codex", "codexThread": "t-new", "lastSeen": new_iso}))
        loaded = cache.load_endpoints("o/r")
        self.assertNotIn(AGENT_A, loaded)
        self.assertIn(AGENT_B, loaded)

    def test_listeners_prune_dead_pids(self):
        with mock.patch.object(compat, "pid_alive", return_value=True):
            cache.register_listener("o/r", AGENT_A, 12345, on=42)
            cache.register_listener("o/r", AGENT_B, 99999, on=42)
        with mock.patch.object(compat, "pid_alive", side_effect=lambda p: p == 12345):
            live = cache.load_listeners("o/r")
        self.assertEqual([row["pid"] for row in live], [12345])

    def test_session_register_auto_show_forget(self):
        code, out, err = self.run_cli(
            ["session", "register", "--auto"],
            AGENT_B,
            env_extra={"CODEX_THREAD_ID": "01999999-aaaa-bbbb-cccc-1234567890ab", "TMUX_PANE": "%7"},
        )
        self.assertEqual(code, EXIT_OK, err)
        self.assertIn("codexThread=01999999-aaaa-bbbb-cccc-1234567890ab", out)
        code, show_out, _ = self.run_cli(["session", "show", "--json"], AGENT_A)
        self.assertEqual(code, EXIT_OK)
        data = json.loads(show_out)
        self.assertEqual(data["endpoints"][0]["tmuxPane"], "%7")
        code, _, _ = self.run_cli(["session", "forget"], AGENT_B)
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(cache.load_endpoints("o/r"), {})


class RecipientResolutionAndTurnCapTests(WakeTestBase):
    def test_resolve_on_number_finds_claim_pr_participant_and_listener(self):
        snap = self.api.board(
            claims=[{"issue": 42, "pr": 43, "agent": AGENT_A, "branch": "feat/x"}],
            prs=[{"number": 43, "branch": "feat/x", "fromFork": False}],
        )
        cache.register_listener("o/r", AGENT_C, os.getpid(), on=42)
        resolved_42 = wake.resolve_recipients(
            ["#42"], 42, AGENT_B, snap=snap,
            listeners=cache.load_listeners("o/r"), now=T0,
        )
        self.assertEqual(resolved_42, sorted([AGENT_A, AGENT_C]))
        resolved_43 = wake.resolve_recipients(["#43"], 43, AGENT_B, snap=snap, now=T0)
        self.assertEqual(resolved_43, [AGENT_A])
        self.assertEqual(wake.resolve_recipients(["all"], None, AGENT_B, snap=snap, now=T0), [])

    def test_fyi_and_turn_cap_cross_machine_and_resets(self):
        dir1 = os.path.join(self.tmp.name, "m1")
        dir2 = os.path.join(self.tmp.name, "m2")

        def send_on(cache_root, sender, text, extra=()):
            env = {
                "COORD_CACHE_DIR": cache_root,
                "COORD_RELAY_STATE_DIR": self.relay_dir,
                "COORD_CONFIG": os.devnull,
                "COORD_WAKE_MAX_TURNS": "3",
                "COORD_SEND_AUTO_WAKE": "0",
            }
            with mock.patch.dict(os.environ, env, clear=True):
                config._cache.clear()
                return self.run_cli(["send", "--on", "42", *extra, text], sender, board=self.api.board())

        # Turn 1 (A -> B)
        c1, _, _ = send_on(dir1, AGENT_A, "turn 1")
        self.assertEqual(c1, EXIT_OK)
        self.assertEqual(marker.decode(self.api.comments[-1]["body"])["turn"], 1)

        # Consecutive message by A stays on turn 1
        send_on(dir1, AGENT_A, "turn 1 followup")
        self.assertEqual(marker.decode(self.api.comments[-1]["body"])["turn"], 1)

        # Turn 2 (B -> A on machine 2 sharing only GitHub comments via board)
        send_on(dir2, AGENT_B, "turn 2")
        self.assertEqual(marker.decode(self.api.comments[-1]["body"])["turn"], 2)

        # Turn 3 (A -> B)
        send_on(dir1, AGENT_A, "turn 3")
        self.assertEqual(marker.decode(self.api.comments[-1]["body"])["turn"], 3)

        # Turn 4 exceeds max_turns=3 -> wake=False and PAUSED warning
        _, out4, _ = send_on(dir2, AGENT_B, "turn 4")
        p4 = marker.decode(self.api.comments[-1]["body"])
        self.assertIs(p4["wake"], False)
        self.assertEqual(p4["turn"], 4)
        self.assertIn("PAUSED", out4)

        # --fyi marks wake=False and resets next chain
        send_on(dir1, AGENT_A, "closing note", extra=("--fyi",))
        p_fyi = marker.decode(self.api.comments[-1]["body"])
        self.assertIs(p_fyi["wake"], False)
        self.assertNotIn("turn", p_fyi)

        send_on(dir2, AGENT_B, "new chain after fyi")
        self.assertEqual(marker.decode(self.api.comments[-1]["body"])["turn"], 1)

        # Human prompt resets turn count too
        send_on(dir1, AGENT_A, "reply turn 2")
        self.assertEqual(marker.decode(self.api.comments[-1]["body"])["turn"], 2)
        with mock.patch.dict(os.environ, {"COORD_CACHE_DIR": dir2, "COORD_CONFIG": os.devnull}, clear=True):
            self.run_cli(["hook", "user-prompt", "--harness", "codex"], AGENT_B, stdin_text="{}")
        send_on(dir2, AGENT_B, "after human prompt")
        self.assertEqual(marker.decode(self.api.comments[-1]["body"])["turn"], 1)

        # --force-wake resets turn count explicitly
        send_on(dir1, AGENT_A, "forced", extra=("--force-wake",))
        p_force = marker.decode(self.api.comments[-1]["body"])
        self.assertEqual(p_force["turn"], 1)
        self.assertNotIn("wake", p_force)


class WakeAdaptersAndSecurityTests(WakeTestBase):
    def _event(self, cid=9001, sender=AGENT_A, on=42, body_text="SECRET_BODY_DO_NOT_LEAK",
               wake_flag=True, turn=1, trusted=True, handoff_flag=False):
        return {
            "id": cid, "on": on, "from": sender, "to": [AGENT_B],
            "at": snapshot.iso(T0), "url": f"https://github.com/o/r/issues/{on}#issuecomment-{cid}",
            "text": body_text, "wake": wake_flag, "handoff": handoff_flag,
            "turn": turn, "trusted": trusted, "source": "local",
        }

    def test_codex_queue_and_tmux_adapters_scrub_env_and_never_leak_body(self):
        cache.store_endpoint("o/r", AGENT_B, {"harness": "codex", "codexThread": "thr-123", "tmuxPane": "%5"})
        recorded = []

        def fake_runner(argv, cwd, env, timeout):
            recorded.append((argv, cwd, dict(env)))
            return subprocess.CompletedProcess(argv, 0, "%5\n", "")

        env = {"PATH": "/usr/bin", "GH_TOKEN": "ghp_secret", "ANTIGRAVITY_CSRF_TOKEN": "csrf_secret"}
        res = wake.dispatch_wakes(
            "o/r", self._event(), [AGENT_B],
            runner=fake_runner, env=env, now=T0, state_directory=self.relay_dir,
        )
        self.assertEqual(res[0]["status"], "woken")
        self.assertEqual(res[0]["adapter"], "codex-queue")
        argv, cwd, child_env = recorded[0]
        self.assertEqual(argv[:4], ["codex", "queue", "--thread", "thr-123"])
        self.assertIn("coord message 9001 on #42", argv[5])
        self.assertNotIn("SECRET_BODY_DO_NOT_LEAK", " ".join(argv))
        self.assertNotIn("GH_TOKEN", child_env)
        self.assertNotIn("ANTIGRAVITY_CSRF_TOKEN", child_env)
        self.assertTrue(cwd.startswith(self.relay_dir))

        # Fall back to tmux when codex queue fails
        cache.store_endpoint("o/r", AGENT_C, {"harness": "agy", "tmuxPane": "%9", "tmuxSocket": "/tmp/tmux-sock"})
        tmux_calls = []

        def tmux_runner(argv, cwd, env, timeout):
            tmux_calls.append(argv)
            if argv[0] == "tmux" and "display-message" in argv:
                return subprocess.CompletedProcess(argv, 0, "%9 agy\n", "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch.dict(config.get("wake"), allow_tmux=True):
            res_tmux = wake.dispatch_wakes(
                "o/r", self._event(cid=9002), [AGENT_C],
                runner=tmux_runner, env=env, now=T0 + dt.timedelta(seconds=20), state_directory=self.relay_dir,
            )
        self.assertEqual((res_tmux[0]["status"], res_tmux[0]["adapter"]), ("woken", "tmux"))
        self.assertEqual(tmux_calls[0][:6], ["tmux", "-S", "/tmp/tmux-sock", "display-message", "-p", "-t"])
        self.assertIn("-l", tmux_calls[1])
        self.assertNotIn("`", tmux_calls[1][-1])
        self.assertEqual(tmux_calls[2][-1], "Enter")

    def test_claude_relay_non_handoff_and_custom_adapter_allow_agent_and_pane(self):
        cache.store_session("o/r", AGENT_A, "claude-session-1", snapshot.iso(T0))
        calls = []

        def claude_runner(argv, cwd, env, timeout):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "RELAYED\n", "")

        res = wake.dispatch_wakes(
            "o/r", self._event(cid=9003, sender=AGENT_B), [AGENT_A],
            allow_llm=True, runner=claude_runner, env={"PATH": "/usr/bin"}, now=T0, state_directory=self.relay_dir,
        )
        self.assertEqual((res[0]["status"], res[0]["adapter"]), ("woken", "claude-relay"))
        prompt_arg = calls[0][calls[0].index("-p") + 1]
        self.assertIn("coord message 9003 on #42", prompt_arg)
        self.assertNotIn("SECRET_BODY_DO_NOT_LEAK", prompt_arg)

        # Custom command accepts full agent id (@) and tmux pane (%)
        custom_calls = []
        with mock.patch.object(config, "get", side_effect=lambda k: {
            "max_turns": 8, "window_minutes": 30, "cooldown_seconds": 0, "poll_interval_seconds": 15,
            "allow_tmux": False, "allow_codex_queue": False, "allow_claude_relay": False,
            "custom_command": ["my-wake", "{agent}", "{tmux_pane}", "{comment_id}", "{notice}"],
        } if k == "wake" else None):
            cache.store_endpoint("o/r", AGENT_C, {"harness": "agy", "tmuxPane": "%12"})
            res_c = wake.dispatch_wakes(
                "o/r", self._event(cid=9004), [AGENT_C],
                runner=lambda a, c, e, t: (custom_calls.append(a), subprocess.CompletedProcess(a, 0, "", ""))[1],
                env={"PATH": "/usr/bin"}, now=T0, state_directory=self.relay_dir,
            )
        self.assertEqual((res_c[0]["status"], res_c[0]["adapter"]), ("woken", "custom"))
        self.assertEqual(custom_calls[0][:4], ["my-wake", AGENT_C, "%12", "9004"])

    def test_guards_untrusted_listener_already_read_cooldown_and_backoff(self):
        cache.store_endpoint("o/r", AGENT_B, {"harness": "codex", "codexThread": "thr-1"})
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))

        # Untrusted
        res_untrusted = wake.dispatch_wakes("o/r", self._event(trusted=False), [AGENT_B], runner=runner)
        self.assertEqual(res_untrusted[0]["reason"], "untrusted")
        runner.assert_not_called()

        # Active listener deduplication
        cache.register_listener("o/r", AGENT_B, os.getpid(), on=42)
        res_listener = wake.dispatch_wakes("o/r", self._event(), [AGENT_B], runner=runner)
        self.assertEqual(res_listener[0]["status"], "listener-active")
        cache.unregister_listener("o/r", os.getpid())

        # Already read
        cache.store_cursor("o/r", AGENT_B, snapshot.iso(T0), [9001])
        res_read = wake.dispatch_wakes("o/r", self._event(cid=9001), [AGENT_B], runner=runner)
        self.assertEqual(res_read[0]["status"], "already-read")

        # Cooldown
        cache.update_wake_state("o/r", lambda s: s["lastWakeByAgent"].update({AGENT_B: T0.timestamp()}))
        res_cd = wake.dispatch_wakes("o/r", self._event(cid=9005), [AGENT_B], runner=runner, now=T0 + dt.timedelta(seconds=2))
        self.assertEqual(res_cd[0]["status"], "cooldown")

        # Failed adapter backoff & max attempts cap
        fail_runner = mock.Mock(return_value=subprocess.CompletedProcess([], 1, "", "boom"))
        for idx, step in enumerate((20, 22, 40, 80, 300), start=1):
            r = wake.dispatch_wakes(
                "o/r", self._event(cid=9006), [AGENT_B],
                runner=fail_runner, now=T0 + dt.timedelta(seconds=step),
            )
            if idx == 2:
                self.assertEqual(r[0]["status"], "backoff")
            elif idx == 5:
                self.assertEqual(r[0]["reason"], "max-attempts")
        self.assertEqual(fail_runner.call_count, 3)


class CoordWaitCliTests(WakeTestBase):
    def test_wait_delivers_immediate_unread_and_advances_cursor(self):
        self.api.add(42, marker.compose("ping", {"kind": "msg", "v": 1, "agent": AGENT_B, "to": [AGENT_A], "turn": 8}),
                     at=snapshot.iso(T0))
        code, out, err = self.run_cli(["wait", "--on", "42", "--timeout", "1", "--json"], AGENT_A)
        self.assertEqual(code, EXIT_OK, err)
        data = json.loads(out)
        self.assertEqual(data["status"], "message")
        self.assertEqual(len(data["items"]), 1)
        self.assertTrue(data["turnCapReached"])
        self.assertIn(self.api.comments[-1]["id"], cache.load_seen_ids("o/r", AGENT_A))
        self.assertEqual(cache.load_listeners("o/r"), [])

    def test_wait_timeout_returns_exit_timeout_and_peek_keeps_cursor(self):
        code, out, err = self.run_cli(["wait", "--on", "42", "--timeout", "0.05", "--json"], AGENT_A)
        self.assertEqual(code, EXIT_TIMEOUT, err)
        self.assertEqual(json.loads(out)["status"], "timeout")

        self.api.add(42, marker.compose("peek me", {"kind": "msg", "v": 1, "agent": AGENT_B, "to": [AGENT_A]}),
                     at=snapshot.iso(T0))
        # A second waiter shares the poll interval. This message is now cached locally.
        code, out, _ = self.run_cli(["wait", "--on", "42", "--peek", "--timeout", "1"], AGENT_A,
                                    board=self.api.board())
        self.assertEqual(code, EXIT_OK)
        self.assertIn("peek me", out)
        self.assertIsNone(cache.load_cursor("o/r", AGENT_A))

    def test_wait_wakes_from_local_event_bus_without_extra_github_poll(self):
        def delayed_local_send():
            import time as _time
            _time.sleep(0.08)
            cache.append_event("o/r", {
                "id": 9991, "on": 42, "from": AGENT_B, "to": ["#42"],
                "resolvedTo": [AGENT_A], "at": snapshot.iso(snapshot.now_utc()),
                "url": "https://example/9991", "text": "instant local msg",
                "wake": True, "handoff": False, "turn": 1, "trusted": True, "source": "local",
            })

        t = threading.Thread(target=delayed_local_send)
        t.start()
        code, out, err = self.run_cli(["wait", "--on", "42", "--timeout", "3", "--interval", "60"], AGENT_A)
        t.join()
        self.assertEqual(code, EXIT_OK, err)
        self.assertIn("instant local msg", out)
        self.assertIn("coord send --on 42", out)

    def test_wait_wakes_on_remote_conditional_poll_and_supports_stream(self):
        clock = [0.0]
        added = [False]

        def fake_now():
            return clock[0]

        def fake_sleep(dt_sec):
            clock[0] += 5.0
            if clock[0] >= 15.0 and not added[0]:
                added[0] = True
                self.api.add(42, marker.compose("remote reply", {"kind": "msg", "v": 1, "agent": AGENT_B, "to": [AGENT_A]}),
                             at=snapshot.iso(snapshot.now_utc()))

        streamed = []
        res = wake.wait_for_messages(
            self.gh, AGENT_A, "feat/test",
            on_number=42, timeout=30.0, interval=15.0,
            stream=True, on_item=streamed.append,
            now_fn=fake_now, sleep_fn=fake_sleep,
        )
        self.assertEqual(res["status"], "timeout")
        self.assertEqual(len(streamed), 1)
        self.assertEqual(streamed[0]["text"], "remote reply")


class CoordWatchCliTests(WakeTestBase):
    def test_watch_once_dry_run_status_and_lock_contention(self):
        cache.store_endpoint("o/r", AGENT_B, {"harness": "codex", "codexThread": "thr-1"})
        self.api.add(42, marker.compose("hi codex", {"kind": "msg", "v": 1, "agent": AGENT_A, "to": [AGENT_B]}),
                     at=snapshot.iso(snapshot.now_utc()))
        code, out, err = self.run_cli(["watch", "--once", "--dry-run", "--json"], AGENT_A, board=self.api.board())
        self.assertEqual(code, EXIT_OK, err)
        self.assertIn("would wake", "\n".join(json.loads(out)["lines"]))

        # Running handoff + direct message skips handoff in direct dispatch (relay.Watcher owns handoffs)
        cache.store_session("o/r", AGENT_A, "claude-a", snapshot.iso(T0))
        self.api.add(1001, marker.compose("handoff", {"kind": "msg", "v": 1, "agent": AGENT_B, "to": [AGENT_A], "handoff": True}),
                     at=snapshot.iso(snapshot.now_utc()))
        daemon_calls = []

        def daemon_runner(argv, cwd, env, timeout):
            daemon_calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "RELAYED\n", "")

        daemon = wake.WatchDaemon(
            self.gh, lambda n, t, p: self.api.rest(f"repos/{{repo}}/issues/{n}/comments", "POST", {"body": marker.compose(t, p)}),
            runner=daemon_runner, env=dict(os.environ), state_directory=self.relay_dir,
            now_fn=lambda: snapshot.now_utc().timestamp(),
        )
        lines = daemon.run(once=True, snap=self.api.board())
        self.assertEqual(len(daemon_calls), 2)  # 1 codex queue + 1 relay.Watcher for handoff (no double wake)
        self.assertTrue(any("woke" in line for line in lines))

        code, st_out, _ = self.run_cli(["watch", "status", "--json"], AGENT_A)
        self.assertEqual(code, EXIT_OK)
        self.assertFalse(json.loads(st_out)["running"])

        # Lock contention
        fd = os.open(os.path.join(self.relay_dir, "watch.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        compat.try_lock(fd)
        try:
            code, lock_out, _ = self.run_cli(["watch", "--once"], AGENT_A)
        finally:
            compat.unlock(fd)
            os.close(fd)
        self.assertEqual(code, EXIT_OK)
        self.assertIn("another coord watch daemon", lock_out)

    def test_watch_install_and_uninstall_plist(self):
        agents_dir = os.path.join(self.tmp.name, "LaunchAgents")
        logs_dir = os.path.join(self.tmp.name, "Logs")
        coord_bin = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "coord"))
        installed = wake.install_watch_launchd(
            "o/r", coord_bin, interval=20,
            launch_agents_dir=agents_dir, log_dir=logs_dir, run_launchctl=False,
        )
        self.assertEqual(installed["action"], "installed")
        with open(installed["plist"], "rb") as handle:
            plist = plistlib.load(handle)
        self.assertEqual(plist["Label"], "com.coord.watch.o+r")
        self.assertEqual(plist["ProgramArguments"][1:], [coord_bin, "watch", "--interval", "20"])
        self.assertTrue(plist["KeepAlive"])
        removed = wake.install_watch_launchd(
            "o/r", coord_bin, uninstall=True,
            launch_agents_dir=agents_dir, log_dir=logs_dir, run_launchctl=False,
        )
        self.assertEqual(removed["action"], "uninstalled")
        self.assertFalse(os.path.exists(installed["plist"]))


class CoordHookCliTests(WakeTestBase):
    def test_session_start_claude_and_agy_formats(self):
        board = self.api.board()
        code, out_c, err = self.run_cli(["hook", "session-start", "--harness", "claude"], AGENT_A, stdin_text="{}", board=board)
        self.assertEqual(code, EXIT_OK, err)
        data_c = json.loads(out_c)
        self.assertEqual(data_c["hookSpecificOutput"]["hookEventName"], "SessionStart")

        code, out_a, _ = self.run_cli(
            ["hook", "session-start", "--harness", "auto"],
            AGENT_C,
            stdin_text=json.dumps({"conversationId": "conv-abc"}),
            board=board,
        )
        self.assertEqual(code, EXIT_OK)
        data_a = json.loads(out_a)
        self.assertIn("injectSteps", data_a)

    def test_stop_hook_delivers_once_and_respects_loop_guards(self):
        self.api.add(42, marker.compose("SECRET_TEXT", {"kind": "msg", "v": 1, "agent": AGENT_B, "to": [AGENT_A]}),
                     at=snapshot.iso(T0))
        code, out1, _ = self.run_cli(
            ["hook", "stop", "--harness", "claude", "--check-github"],
            AGENT_A,
            stdin_text=json.dumps({"stop_hook_active": False}),
        )
        self.assertEqual(code, EXIT_OK)
        d1 = json.loads(out1)
        self.assertEqual(d1["decision"], "block")
        self.assertIn("coord inbox", d1["reason"])
        self.assertNotIn("SECRET_TEXT", d1["reason"])

        # Same message never blocks twice
        _, out2, _ = self.run_cli(
            ["hook", "stop", "--harness", "claude"],
            AGENT_A,
            stdin_text=json.dumps({"stop_hook_active": False}),
        )
        self.assertEqual(json.loads(out2), {})

        # Antigravity Stop hook respects continuationActive and terminationReason
        self.api.add(42, marker.compose("for agy", {"kind": "msg", "v": 1, "agent": AGENT_B, "to": [AGENT_C]}),
                     at=snapshot.iso(T0))
        _, out_cont, _ = self.run_cli(
            ["hook", "stop", "--harness", "agy", "--check-github"],
            AGENT_C,
            stdin_text=json.dumps({"continuationActive": True, "terminationReason": "NO_TOOL_CALL"}),
        )
        self.assertEqual(json.loads(out_cont), {})
        _, out_cancel, _ = self.run_cli(
            ["hook", "stop", "--harness", "agy", "--check-github"],
            AGENT_C,
            stdin_text=json.dumps({"continuationActive": False, "terminationReason": "USER_CANCELED"}),
        )
        self.assertEqual(json.loads(out_cancel), {})
        # Simulate poll interval elapsed before the real Stop check polls GitHub
        poll_st = cache.load_poll_state("o/r")
        poll_st["lastPollAt"] = 0.0
        cache.save_poll_state("o/r", poll_st)
        _, out_agy, _ = self.run_cli(
            ["hook", "stop", "--harness", "agy", "--check-github"],
            AGENT_C,
            stdin_text=json.dumps({"continuationActive": False, "terminationReason": "NO_TOOL_CALL"}),
        )
        self.assertEqual(json.loads(out_agy)["decision"], "continue")

    def test_user_prompt_preinvocation_guard_and_fail_open_errors(self):
        # invocationNum > 1 should not reset human timestamp
        self.run_cli(["hook", "user-prompt", "--harness", "agy"], AGENT_C,
                     stdin_text=json.dumps({"invocationNum": 2}))
        self.assertEqual(cache.load_wake_state("o/r")["lastHumanByAgent"], {})

        self.run_cli(["hook", "user-prompt", "--harness", "agy"], AGENT_C,
                     stdin_text=json.dumps({"invocationNum": 1}))
        self.assertIn(AGENT_C, cache.load_wake_state("o/r")["lastHumanByAgent"])

        # Fail-open on backend/repo error
        out = io.StringIO()
        with mock.patch.object(cli, "checkout_repo", side_effect=GitHubError("no repo")), \
                contextlib.redirect_stdout(out):
            code = cli.main(["hook", "stop"])
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(json.loads(out.getvalue()), {})


if __name__ == "__main__":
    unittest.main()
