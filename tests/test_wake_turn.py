"""Regression tests for paused conversations and actionable wait replies."""

import datetime as dt
import json
import os
import shlex
import subprocess
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_autonomous_wake as base
from coordlib import EXIT_OK, EXIT_TIMEOUT, cache, config, marker, snapshot, wake


class WakeTurnTests(base.WakeTestBase):
    def send(self, sender, *args, board=None):
        code, out, err = self.run_cli(
            ["send", *args, "hello"], sender, board=board,
            env_extra={"COORD_WAKE_MAX_TURNS": "1", "COORD_SEND_AUTO_WAKE": "0"},
        )
        self.assertEqual(code, EXIT_OK, err)
        payload = marker.decode(self.api.comments[-1]["body"])
        if payload.get("turn", 0) > 1:
            self.assertIn("PAUSED", out)
        return payload.get("turn"), payload.get("wake", True)

    def test_direct_cap_persists_for_followups_and_replies_until_fyi(self):
        a, b = base.AGENT_A, base.AGENT_B
        self.assertEqual(self.send(a, "--to", b), (1, True))
        self.assertEqual(self.send(b, "--to", a), (2, False))
        self.assertEqual(self.send(b, "--to", a), (2, False))
        self.assertEqual(self.send(a, "--to", b), (3, False))
        self.assertEqual(self.send(a, "--to", base.AGENT_C), (1, True))
        self.assertEqual(self.send(b, "--to", a, "--fyi"), (None, False))
        self.assertEqual(self.send(a, "--to", b), (1, True))

    def test_handoff_ack_does_not_reset_paused_or_inflight_conversations(self):
        a, b = base.AGENT_A, base.AGENT_B
        for sender, recipient, turn in ((a, b, 1), (b, a, 2), (a, b, 3)):
            self.assertEqual(self.send(sender, "--on", "42", "--handoff", "--to", recipient,
                                       board=self.api.board()), (turn, turn == 1))
            sent = self.api.comments[-1]
            code, _, err = self.run_cli(["handoff", "take", str(sent["id"])], recipient)
            self.assertEqual(code, EXIT_OK, err)
            ack = self.api.comments[-1]
            self.assertEqual(marker.decode(ack["body"])["ack"], sent["id"])
            events = [wake.event_from_comment(row, self.gh.repo) for row in (sent, ack)]
            for board, bus in ((self.api.board(), []), (None, events)):
                self.assertEqual(wake.compute_turn("on:#42", recipient, snapshot.now_utc(), board,
                                                   bus, {}, 30, repo=self.gh.repo), turn + 1)

    def test_taking_by_id_on_a_cold_machine_retains_the_original_turn(self):
        a, b = base.AGENT_A, base.AGENT_B
        self.assertEqual(self.send(a, "--handoff", "--to", b), (1, True))
        with mock.patch.dict(os.environ, {"COORD_CACHE_DIR": os.path.join(self.tmp.name, "taker")}):
            code, _, err = self.run_cli(["handoff", "take", str(self.api.comments[-1]["id"])], b)
            self.assertEqual(code, EXIT_OK, err)
            self.assertEqual(wake.wait_for_messages(self.gh, b, timeout=0.05)["items"], [])
            self.assertEqual(self.send(b, "--to", a), (2, False))

    def test_already_taken_handoff_restores_turn_history_on_another_machine(self):
        a, b = base.AGENT_A, base.AGENT_B
        self.assertEqual(self.send(a, "--handoff", "--to", b), (1, True))
        command = ["handoff", "take", str(self.api.comments[-1]["id"])]
        self.assertEqual(self.run_cli(command, b)[0], EXIT_OK)
        self.assertEqual(len(self.api.comments), 2)
        with mock.patch.dict(os.environ, {"COORD_CACHE_DIR": os.path.join(self.tmp.name, "peer")}), \
                mock.patch.object(self.api, "rest_paginated", return_value=self.api.comments):
            code, out, err = self.run_cli(command, b)
            self.assertEqual(code, EXIT_OK, err)
            self.assertIn("already yours", out)
            self.assertEqual(len(self.api.comments), 2)
            self.assertEqual(self.send(b, "--to", a), (2, False))

    def test_issue_cap_survives_board_only_read_and_explicit_resets_work(self):
        a, b = base.AGENT_A, base.AGENT_B
        self.assertEqual(self.send(a, "--on", "42"), (1, True))
        self.assertEqual(self.send(b, "--on", "42"), (2, False))
        with mock.patch.dict(os.environ, {"COORD_CACHE_DIR": os.path.join(self.tmp.name, "peer")}):
            self.assertEqual(self.send(a, "--on", "42", board=self.api.board()), (3, False))
            for flag in ("--reset-turns", "--force-wake"):
                self.assertEqual(self.send(b, "--on", "42", flag), (1, True))
                self.assertEqual(self.send(a, "--on", "42"), (2, False))
            self.assertEqual(self.send(b, "--on", "42", "--no-wake"), (None, False))
            self.assertEqual(self.send(a, "--on", "42"), (1, True))

    def test_human_input_and_expiry_reset_paused_turns(self):
        at = snapshot.iso(base.T0)
        event = {"id": 1, "on": 42, "at": at, "from": base.AGENT_A, "wake": False, "turn": 2}
        state = {"lastHumanByAgent": {base.AGENT_B: at}}
        self.assertEqual(wake.compute_turn("on:#42", base.AGENT_B, base.T0, None, [event], state, 30), 1)
        later = base.T0 + dt.timedelta(minutes=31)
        self.assertEqual(wake.compute_turn("on:#42", base.AGENT_B, later, None, [event], {}, 30), 1)

    def test_tmux_prompt_preserves_cap_until_a_human_prompt(self):
        sender, peer = base.AGENT_B, base.AGENT_A
        self.assertEqual(self.send(sender, "--to", peer), (1, True))
        event = cache.read_events(self.gh.repo)[0]
        cache.store_endpoint(self.gh.repo, peer, {"harness": "claude", "tmuxPane": "%5"})
        prompts = []

        def tmux(argv, cwd, env, timeout):
            if "-l" in argv:
                prompts.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, "%5 claude\n", "")

        with mock.patch.dict(config.get("wake"), allow_tmux=True):
            result = wake.dispatch_wakes(self.gh.repo, event, [peer], runner=tmux, env={})
        self.assertEqual(result[0]["status"], "woken")
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("`", prompts[0])

        def submit(text):
            payload = {"hook_event_name": "UserPromptSubmit", "prompt": text}
            code, out, err = self.run_cli(["hook", "user-prompt"], peer, stdin_text=json.dumps(payload))
            self.assertEqual(code, EXIT_OK, err)
            self.assertEqual(json.loads(out), {})

        submit(prompts[0])
        self.assertNotIn(peer, cache.load_wake_state(self.gh.repo)["lastHumanByAgent"])
        self.assertEqual(self.send(peer, "--to", sender), (2, False))
        submit(prompts[0] + "\nPlease investigate this wake.")
        self.assertIn(peer, cache.load_wake_state(self.gh.repo)["lastHumanByAgent"])
        self.assertEqual(self.send(peer, "--to", sender), (1, True))

    def test_generated_notices_do_not_count_as_human_input(self):
        for kind in ("message", "handoff"):
            for number, sender in ((42, base.AGENT_A), (None, "invalid sender")):
                notice = wake.wake_notice(kind, 91, number, sender, "04:05:06Z")
                for prompt in (notice, notice.replace("`", "")):
                    with self.subTest(prompt=prompt):
                        self.run_cli(["hook", "user-prompt", "--harness", "codex"], base.AGENT_B,
                                     stdin_text=json.dumps({"prompt": prompt}))
                        self.assertEqual(cache.load_wake_state(self.gh.repo)["lastHumanByAgent"], {})

    def test_broadcasts_stay_quiet_on_another_machine_but_remain_readable(self):
        broadcasts = ((), ("--to", "all"), ("--to", "all", "--force-wake"),
                      ("--to", "all", "--to", base.AGENT_C))
        for args in broadcasts:
            self.assertEqual(self.send(base.AGENT_A, *args), (None, False))
        for machine in ("local", "remote"):
            root = self.cache_dir if machine == "local" else os.path.join(self.tmp.name, machine)
            with self.subTest(machine=machine), mock.patch.dict(os.environ, {"COORD_CACHE_DIR": root}):
                code, out, err = self.run_cli(["hook", "stop", "--harness", "claude", "--check-github"],
                                              base.AGENT_B, stdin_text="{}")
                self.assertEqual(code, EXIT_OK, err)
                self.assertEqual(json.loads(out), {})
                code, _, err = self.run_cli(["wait", "--timeout", "0.05"], base.AGENT_B)
                self.assertEqual(code, EXIT_TIMEOUT, err)
                code, out, err = self.run_cli(["wait", "--timeout", "1", "--include-fyi", "--json"], base.AGENT_B)
                self.assertEqual(code, EXIT_OK, err)
                self.assertEqual([item["wake"] for item in json.loads(out)["items"]], [False] * len(broadcasts))

    def test_v1_broadcast_without_wake_flag_stays_quiet_on_cold_start(self):
        # A broadcast posted by the base branch has no wake flag.
        payload = {"kind": "msg", "v": 1, "agent": base.AGENT_A, "to": ["all"]}
        announcement = self.api.add(1001, marker.compose("FYI", payload))
        self.assertFalse(wake.event_from_comment(announcement, self.gh.repo)["wake"])
        cache.store_snapshot(self.gh.repo, self.api.board())
        code, out, err = self.run_cli(["hook", "stop", "--harness", "claude"], base.AGENT_B, stdin_text="{}")
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(json.loads(out), {})
        self.assertEqual(wake.wait_for_messages(self.gh, base.AGENT_B, timeout=0.05)["items"], [])
        result = wake.wait_for_messages(self.gh, base.AGENT_B, include_fyi=True, timeout=0.05)
        self.assertEqual([item["id"] for item in result["items"]], [announcement["id"]])

    def test_direct_wait_replies_to_sender_even_with_a_cold_cache(self):
        self.send(base.AGENT_A, "--to", base.AGENT_B)
        with mock.patch.dict(os.environ, {"COORD_CACHE_DIR": os.path.join(self.tmp.name, "peer")}):
            code, out, err = self.run_cli(["wait", "--timeout", "1"], base.AGENT_B)
            self.assertEqual(code, EXIT_OK, err)
            command = shlex.split(out.split("reply: coord ")[1].split(" (or ")[0])
            self.assertEqual(command, ["send", "--to", base.AGENT_A, "..."])
            code, _, err = self.run_cli(command, base.AGENT_B, env_extra={"COORD_SEND_AUTO_WAKE": "0"})
            self.assertEqual(code, EXIT_OK, err)
            self.assertEqual(marker.decode(self.api.comments[-1]["body"])["to"], [base.AGENT_A])

    def test_wait_preserves_issue_reply_scope(self):
        self.send(base.AGENT_A, "--on", "42", "--to", base.AGENT_B)
        code, out, err = self.run_cli(["wait", "--on", "42", "--timeout", "1"], base.AGENT_B)
        self.assertEqual(code, EXIT_OK, err)
        self.assertIn('reply: coord send --on 42 "..."', out)
        self.assertIn("keep listening: coord wait --on 42", out)

    def test_wait_distinguishes_paused_and_explicit_fyi(self):
        a, b = base.AGENT_A, base.AGENT_B
        self.send(a, "--to", b)
        self.send(b, "--to", a)
        self.send(b, "--to", a, "--fyi")
        code, out, err = self.run_cli(["wait", "--include-fyi", "--timeout", "1"], a)
        self.assertEqual(code, EXIT_OK, err)
        self.assertIn("turn 2 · wake paused", out)
        self.assertEqual(out.count(" · fyi"), 1)

    def test_mailbox_reply_never_suggests_shell_input_or_a_broadcast(self):
        cache.remember_mailboxes(self.gh.repo, [1001])
        for sender in ("alice@host;echo oops", "-f@host", "all", "codex@*"):
            with self.subTest(sender=sender):
                message = {"on": 1001, "from": sender}
                result = {"status": "message", "items": [message], "turnCapReached": False}
                with mock.patch.object(wake, "wait_for_messages", return_value=result):
                    code, out, err = self.run_cli(["wait"], base.AGENT_B)
                self.assertEqual(code, EXIT_OK, err)
                self.assertNotIn("reply: coord send", out)
                self.assertIn("keep listening: coord wait", out)

    def test_inbox_newer_than_board_caps_direct_reply_without_redelivering(self):
        a, b = base.AGENT_A, base.AGENT_B
        board = self.api.board()
        message = {"kind": "msg", "v": 1, "agent": a, "to": [b], "turn": 8}
        sent = self.api.add(1001, marker.compose("your turn", message), at=snapshot.iso(snapshot.now_utc()))
        code, out, err = self.run_cli(["inbox", "--json"], b, board=board)
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual([item["id"] for item in json.loads(out)["items"]], [sent["id"]])
        self.assertEqual(cache.load_snapshot(self.gh.repo, 60)["messages"], [])
        self.assertEqual(cache.load_mailboxes(self.gh.repo), [1001])
        code, out, err = self.run_cli(["send", "--to", a, "reply"], b, env_extra={"COORD_SEND_AUTO_WAKE": "0"})
        self.assertEqual(code, EXIT_OK, err)
        reply = marker.decode(self.api.comments[-1]["body"])
        self.assertEqual((reply["turn"], reply.get("wake", True)), (9, False))
        received = cache.read_events(self.gh.repo)[0]
        self.assertEqual(received["id"], sent["id"])
        self.assertEqual(wake.dispatch_wakes(self.gh.repo, received, [b], dry_run=True)[0]["status"], "already-read")
        self.assertEqual(json.loads(self.run_cli(["hook", "stop"], b, stdin_text="{}")[1]), {})

    def test_inbox_history_only_uses_delivered_trusted_messages_and_ignores_acks(self):
        a, b = base.AGENT_A, base.AGENT_B
        board = self.api.board()
        now = snapshot.iso(snapshot.now_utc())
        message = {"kind": "msg", "v": 1, "agent": a, "to": [b], "on": 42, "turn": 8}
        self.api.add(42, marker.compose("expired", message),
                     at=snapshot.iso(snapshot.now_utc() - dt.timedelta(hours=1)))
        sent = self.api.add(42, marker.compose("new request", dict(message, handoff=True)), at=now)
        ack = self.api.add(42, marker.compose("receipt", {"kind": "msg", "v": 1, "agent": a,
                                                          "to": [b], "on": 42, "ack": 7000}), at=now)
        self.api.add(42, marker.compose("forged", dict(message, turn=1)), at=now, login="outsider")
        other = self.api.add(42, marker.compose("unrelated", dict(message, to=[base.AGENT_C], turn=1)), at=now)
        # Review comment IDs have their own namespace. A delivered review must
        # not make an unrelated issue comment with the same ID eligible.
        review = dict(other, pull_request_url="https://api.github.com/repos/o/r/pulls/42",
                      body=marker.compose("review", dict(message, turn=1)))

        def fetch(path):
            return [review] if "pulls/comments" in path else self.api.comments

        with mock.patch.object(self.api, "rest_paginated", side_effect=fetch):
            code, out, err = self.run_cli(["inbox", "--json"], b, board=board)
        self.assertEqual(code, EXIT_OK, err)
        self.assertEqual(len(json.loads(out)["items"]), 5)
        events = cache.read_events(self.gh.repo)
        self.assertEqual([event["id"] for event in events], [sent["id"], ack["id"]])
        self.assertEqual(events[-1]["handoffRecord"]["payload"]["ack"], 7000)
        self.assertEqual(cache.load_mailboxes(self.gh.repo), [])
        self.assertEqual(self.send(b, "--on", "42"), (9, False))
