"""Offline regressions for the shared comments poller's page and budget boundaries."""

import datetime as dt
import os
import sys
from unittest import mock
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(__file__))
from test_autonomous_wake import T0, WakeTestBase
from coordlib import budget, cache, snapshot, wake
from coordlib.gh import GitHubError


class CommentPollTests(WakeTestBase):
    def setUp(self):
        super().setUp()
        self.gh.rest_conditional.side_effect = self.page
        self.requests = []

    def page(self, path, etag=None):
        query = parse_qs(urlsplit(path).query)
        self.assertEqual(query["per_page"], ["100"])
        number = int(query.get("page", ["1"])[0])
        since = query["since"][0]
        self.requests.append((number, since, etag))
        rows = [c for c in self.api.comments if c["created_at"] > since]
        rows = rows[(number - 1) * 100:number * 100]
        # A page-local validator deliberately cannot see changes on other pages.
        tag = f'"{number}-{rows[-1]["id"] if rows else 0}"'
        return (None if etag == tag else rows), tag, etag == tag, {}

    def poll(self, seconds=0, **kwargs):
        return wake.poll_github_comments(self.gh, "o/r", now_fn=lambda: T0.timestamp() + seconds, **kwargs)

    def exhaust(self):
        cache.store_budget("o/r", {"core": {"remaining": 10, "used": 4990, "at": T0.timestamp(),
                                             "reset": int(T0.timestamp()) + 600}})

    def test_same_second_burst_and_new_tail_return_to_idle_304(self):
        for _ in range(100):
            self.api.add(42, "same second")
        self.assertEqual(self.poll()["newEvents"], 100)
        self.assertIsNone(cache.load_poll_state("o/r")["etag"])

        for _ in range(101):
            self.api.add(42, "new tail")
        self.requests.clear()
        self.assertEqual(self.poll(15)["newEvents"], 101)
        self.assertEqual([page for page, _, _ in self.requests], [1, 2, 3])
        self.assertTrue(all(tag is None for _, _, tag in self.requests))
        self.assertEqual([e["id"] for e in cache.read_events("o/r")], [c["id"] for c in self.api.comments])

        # Even if the new last page returns an ETag, never apply it to page one.
        self.api.add(42, "another", at=snapshot.iso(T0 + dt.timedelta(seconds=30)))
        self.assertEqual(self.poll(30)["newEvents"], 1)
        self.assertEqual(self.poll(180)["newEvents"], 0)
        self.assertEqual(self.poll(195)["totalSeen"], 0)
        self.assertTrue(self.poll(210)["notModified"])

    def test_interrupted_tail_retries_same_window(self):
        for _ in range(101):
            self.api.add(42, "burst")

        def fail_tail(path, etag=None):
            if "page=2" in path:
                raise GitHubError("interrupted tail")
            return self.page(path, etag)

        self.gh.rest_conditional.side_effect = fail_tail
        self.assertEqual(self.poll()["error"], "interrupted tail")
        state = cache.load_poll_state("o/r")
        self.assertEqual(state["lastCommentId"], 0)
        self.assertEqual(state["anchor"], self.requests[0][1])
        self.assertIsNone(state["etag"])
        self.assertEqual(cache.read_events("o/r"), [])
        self.gh.rest_conditional.side_effect = self.page
        self.assertEqual(self.poll(600)["newEvents"], 101)

    def test_304_with_a_new_next_link_does_not_hide_the_tail(self):
        self.api.add(42, "first")
        self.poll()
        tail = self.api.add(42, "tail")
        self.gh.rest_conditional.side_effect = [
            (None, '"1-8001"', True, {"link": '<https://api.github.com/repos/o/r/issues/comments?page=2>; rel="next"'}),
            ([tail], '"tail"', False, {}),
        ]
        self.assertEqual(self.poll(15)["newEvents"], 1)
        self.assertIsNone(cache.load_poll_state("o/r")["etag"])
        self.assertIn("&page=2", self.gh.rest_conditional.call_args.args[0])
        self.assertIsNone(self.gh.rest_conditional.call_args.kwargs["etag"])

    def test_repeated_full_page_cannot_spin(self):
        for _ in range(100):
            self.api.add(42, "burst")
        self.gh.rest_conditional.side_effect = self.api.rest_conditional  # ignores page=
        self.assertIn("stalled", self.poll()["error"])
        self.assertEqual(self.gh.rest_conditional.call_count, 2)
        self.assertEqual(cache.load_poll_state("o/r")["lastCommentId"], 0)

    def test_write_failure_retries_the_whole_batch(self):
        first = self.api.add(42, "first")
        self.assertEqual(self.poll()["newEvents"], 1)
        self.api.add(42, "second")
        self.api.add(42, "third")
        replace = cache.compat.atomic_replace

        def fail_log(src, dst):
            if dst == cache.events_path("o/r"):
                raise OSError("disk full")
            replace(src, dst)

        with mock.patch.object(cache.compat, "atomic_replace", side_effect=fail_log):
            self.assertIn("error", self.poll(15))
        state = cache.load_poll_state("o/r")
        self.assertIsNone(state["etag"])
        self.assertEqual(state["lastCommentId"], first["id"])
        self.assertEqual([e["id"] for e in cache.read_events("o/r")], [first["id"]])
        self.assertEqual(self.poll(30)["newEvents"], 2)
        self.assertEqual([e["id"] for e in cache.read_events("o/r")], [c["id"] for c in self.api.comments])

    def test_cold_inbox_can_exceed_the_log_capacity_with_one_commit(self):
        for _ in range(cache.EVENTS_MAX_LINES + 1):
            self.api.add(42, "burst")
        full = []
        with mock.patch.object(cache, "_write_events", wraps=cache._write_events) as write:
            result = self.poll(initial_since=T0 - dt.timedelta(days=7), initial_events=full)
            write.assert_called_once()
        self.assertEqual(result["newEvents"], len(self.api.comments))
        self.assertEqual([e["id"] for e in full], [c["id"] for c in self.api.comments])
        saved = cache.read_events("o/r")
        self.assertEqual(len(saved), cache.EVENTS_MAX_LINES)
        self.assertEqual(saved[0]["seq"], 2)
        self.assertEqual(saved[-1]["seq"], len(full))
        self.api.add(42, "later")
        self.assertEqual(self.poll(15, initial_events=full)["newEvents"], 1)
        self.assertEqual(len(full), cache.EVENTS_MAX_LINES + 1)

    def test_batch_deduplicates_local_echo_and_preserves_sequence_numbers(self):
        first = self.api.add(42, "sent locally")
        self.assertEqual(cache.append_event("o/r", {"id": first["id"]}), 1)
        self.api.add(42, "second")
        last = self.api.add(42, "last")
        self.assertEqual(self.poll()["newEvents"], 2)
        self.assertEqual(cache.append_event("o/r", {"id": last["id"]}), 3)
        self.assertEqual([e["seq"] for e in cache.read_events("o/r")], [1, 2, 3])

    def test_single_event_append_reports_file_errors(self):
        with mock.patch.object(cache.os, "fsync", side_effect=OSError("disk full")):
            self.assertEqual(cache.append_event("o/r", {"id": 1}), 0)

    def test_unreadable_existing_log_is_not_replaced(self):
        cache.append_event("o/r", {"id": 1})
        with mock.patch.object(cache, "_read_events_unlocked", side_effect=PermissionError):
            self.assertEqual(cache.append_events("o/r", [{"id": 2}, {"id": 3}]), (0, 0))
        self.assertEqual(cache.read_events("o/r"), [{"id": 1, "seq": 1}])

    def test_live_budget_recovers_without_restarting_or_losing_the_window(self):
        self.exhaust()
        self.gh.budget_low = "startup warning"
        self.api.add(42, "arrived during hold")
        self.assertEqual(self.poll()["reason"], "budget-low")
        self.assertEqual(self.poll(599)["reason"], "budget-low")
        self.gh.rest_conditional.assert_not_called()
        self.assertEqual(self.poll(600)["newEvents"], 1)
        self.assertFalse(self.gh.budget_low)
        self.gh.app_unavailable = "no token"
        self.assertFalse(self.poll(620)["polled"])
        self.gh.rest_conditional.assert_called_once()

    def test_budget_drop_after_first_page_holds_tail_until_reset(self):
        for _ in range(101):
            self.api.add(42, "burst")

        def spend_last_call(path, etag=None):
            self.exhaust()
            return self.page(path, etag)

        self.gh.rest_conditional.side_effect = spend_last_call
        self.assertEqual(self.poll()["reason"], "budget-low")
        self.gh.rest_conditional.assert_called_once()
        self.assertEqual(cache.load_poll_state("o/r")["lastCommentId"], 0)
        self.assertEqual(self.poll(600)["newEvents"], 101)

    def test_uses_app_budget_and_initial_since_only_on_cold_start(self):
        self.exhaust()  # the user's counter must not block an app
        old = T0 - dt.timedelta(days=1)
        self.api.add(42, "older unread", at=snapshot.iso(old))
        with mock.patch.object(self.gh, "principal", return_value=budget.app_principal(7)):
            self.assertEqual(self.poll(initial_since=old - dt.timedelta(seconds=1))["newEvents"], 1)
            self.assertTrue(self.poll(15, initial_since=T0)["notModified"])
            self.assertEqual(self.requests[0][1], self.requests[1][1])
