"""Multi-human team support: multi-maintainer trust, native GitHub human reviews,
self-approval guards, human-attributed claims/outages, and board filtering."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from coordlib import cli, config, handoff, identity, lease, marker, outage, render, review, reviewer, snapshot, train  # noqa: E402
from test_conductor import at  # noqa: E402
from test_coord import BOT, NOW, pr_node, reaction  # noqa: E402


class TeamConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = os.path.join(self.tmp.name, "config.json")
        self.env = mock.patch.dict(os.environ, {"COORD_CONFIG": self.cfg_path})
        self.env.start()
        self.addCleanup(self.env.stop)
        config._cache.clear()
        self.addCleanup(config._cache.clear)

    def write_cfg(self, data):
        with open(self.cfg_path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        config._cache.clear()

    def test_owner_logins_merges_and_filters_bots_and_invalid_entries(self):
        self.write_cfg({
            "owner_login": "carol",
            "owner_logins": ["alice", "@Bob", "ALICE", "some-app[bot]", "bad login", "org/sub", ""],
        })
        self.assertEqual(train.owner_logins("org/repo"), ("alice", "Bob", "carol"))
        self.assertEqual(train.owner_login("org/repo"), "alice")
        self.assertEqual(train.owner_mention("org/repo"), "@alice @Bob @carol")
        self.assertEqual(snapshot.trusted_attesters("org/repo"), frozenset({"alice", "bob", "carol"}))

    def test_owner_logins_falls_back_to_repo_owner_when_unset(self):
        self.write_cfg({})
        self.assertEqual(train.owner_logins("solo/repo"), ("solo",))
        self.assertEqual(train.owner_mention("solo/repo"), "@solo")

    def test_boolean_and_list_validation(self):
        for field in ("count_human_review_threads", "accept_github_approvals", "disallow_self_approve"):
            self.write_cfg({field: "yes"})
            with self.assertRaises(config.ConfigError) as caught:
                config.load(refresh=True)
            self.assertIn(field, str(caught.exception))
        self.write_cfg({"owner_logins": "alice"})
        with self.assertRaises(config.ConfigError) as caught:
            config.load(refresh=True)
        self.assertIn("owner_logins", str(caught.exception))

    def test_multi_maintainer_trust_for_lease_handoff_and_reviewer(self):
        self.write_cfg({"owner_logins": ["alice", "bob"]})
        self.assertEqual(reviewer.trusted_logins(), ("alice", "bob"))

        bob_user = {"login": "bob", "type": "User"}
        mallory = {"login": "mallory", "type": "User"}
        bot = {"login": "alice[bot]", "type": "Bot"}
        self.assertTrue(handoff.trusted({"author": bob_user}, "org/repo"))
        self.assertFalse(handoff.trusted({"author": mallory}, "org/repo"))
        self.assertFalse(handoff.trusted({"author": bot}, "org/repo"))

        comments = [
            {"id": 1, "createdAt": snapshot.iso(at(0)), "url": "u/1", "text": "",
             "author": bob_user,
             "payload": {"kind": "conductor", "v": 1, "event": "beat", "agent": "conductor@b:c",
                         "beat": snapshot.iso(at(0))}},
            {"id": 2, "createdAt": snapshot.iso(at(0)), "url": "u/2", "text": "",
             "author": mallory,
             "payload": {"kind": "conductor", "v": 1, "event": "beat", "agent": "conductor@m:c",
                         "beat": snapshot.iso(at(0))}},
            {"id": 3, "createdAt": snapshot.iso(at(0)), "url": "u/3", "text": "",
             "author": bob_user,
             "payload": {"kind": "conductor", "v": 1, "event": "pause", "agent": "bob",
                         "until": snapshot.iso(at(60)), "note": "maintenance"}},
        ]
        hosts = lease.hosts(comments, at(1), "org/repo")
        self.assertEqual([h["agent"] for h in hosts], ["conductor@b:c"])
        self.assertIsNotNone(lease.pause(comments, at(1), "org/repo"))

    def test_reviewer_uses_case_insensitive_team_logins_and_still_excludes_bots(self):
        self.write_cfg({"owner_logins": ["@Bob"], "reviewer_trigger": "@helper review"})
        rows = [{"id": i, "user": {"login": name, "type": kind}, "author_association": "NONE",
                 "html_url": "https://github.com/org/repo/pull/42", "body": "@helper review"}
                for i, (name, kind) in enumerate([("bob", "User"), ("Bob", "Bot"), ("bob2", "User")], 1)]
        self.assertEqual([r["id"] for r in reviewer.requests(rows)], [1])


class HumanReviewAndSelfApproveTests(unittest.TestCase):
    HEAD = "a" * 40
    OLDER = "b" * 40

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = os.path.join(self.tmp.name, "config.json")
        self.env = mock.patch.dict(os.environ, {"COORD_CONFIG": self.cfg_path})
        self.env.start()
        self.addCleanup(self.env.stop)
        config._cache.clear()
        self.addCleanup(config._cache.clear)

    def write_cfg(self, data):
        with open(self.cfg_path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        config._cache.clear()

    def make_pr(self, *, author="alice", reviews=(), threads=(), thumbs_up=True, labels=()):
        node = pr_node(
            headRefOid=self.HEAD,
            reactions={"nodes": [reaction("THUMBS_UP", 30)]} if thumbs_up else {"nodes": []},
            labels={"nodes": [{"name": l} for l in labels]},
            reviewThreads={"totalCount": len(threads), "nodes": list(threads)},
        )
        node["author"] = {"login": author}
        node["latestOpinionatedReviews"] = {"totalCount": len(reviews), "nodes": list(reviews)}
        return node

    def test_changes_requested_holds_pr_even_with_codex_approval(self):
        self.write_cfg({"owner_logins": ["alice", "bob"]})
        node = self.make_pr(reviews=[{
            "state": "CHANGES_REQUESTED",
            "author": {"login": "bob", "__typename": "User"},
            "commit": {"oid": self.HEAD},
            "submittedAt": snapshot.iso(at(0)),
            "authorAssociation": "MEMBER",
        }])
        pr = snapshot.summarize_pr(node, repo="org/repo")
        verdict, hold, reason = train.assess(pr)
        self.assertEqual((verdict, hold), (train.HOLD, train.HOLD_CHANGES_REQUESTED))
        self.assertIn("@bob", reason)
        self.assertIn("changes requested by @bob", render.codex_words(pr))

    def test_external_non_member_changes_requested_does_not_block(self):
        self.write_cfg({"owner_logins": ["alice", "bob"]})
        node = self.make_pr(reviews=[{
            "state": "CHANGES_REQUESTED",
            "author": {"login": "driveby", "__typename": "User"},
            "commit": {"oid": self.HEAD},
            "submittedAt": snapshot.iso(at(0)),
            "authorAssociation": "NONE",
        }])
        pr = snapshot.summarize_pr(node, repo="org/repo")
        self.assertEqual(train.assess(pr)[0], train.READY)

    def test_rest_reviews_reduction_handles_dismissal_and_changes_requested(self):
        reduced = snapshot.rest_opinionated_reviews([
            {"id": 1, "submitted_at": "2026-11-28T10:00:00Z", "state": "CHANGES_REQUESTED",
             "commit_id": self.HEAD, "author_association": "MEMBER", "user": {"login": "bob", "type": "User"}},
            {"id": 2, "submitted_at": "2026-11-28T11:00:00Z", "state": "DISMISSED",
             "commit_id": self.HEAD, "author_association": "MEMBER", "user": {"login": "bob", "type": "User"}},
            {"id": 3, "submitted_at": "2026-11-28T12:00:00Z", "state": "APPROVED",
             "commit_id": self.HEAD, "author_association": "OWNER", "user": {"login": "carol", "type": "User"}},
            {"id": 4, "submitted_at": "2026-11-28T12:05:00Z", "state": "CHANGES_REQUESTED",
             "commit_id": self.HEAD, "author_association": "NONE", "user": {"login": BOT, "type": "Bot"}},
        ])
        self.assertEqual(len(reduced["nodes"]), 1)
        self.assertEqual((reduced["nodes"][0]["author"]["login"], reduced["nodes"][0]["state"]), ("carol", "APPROVED"))

    def test_accept_github_approvals_requires_exact_head_and_trusted_login(self):
        self.write_cfg({"owner_logins": ["alice", "bob"], "accept_github_approvals": True})
        stale = self.make_pr(thumbs_up=False, reviews=[{
            "state": "APPROVED", "author": {"login": "bob", "__typename": "User"},
            "commit": {"oid": self.OLDER}, "submittedAt": snapshot.iso(at(0)), "authorAssociation": "MEMBER",
        }])
        self.assertEqual(train.assess(snapshot.summarize_pr(stale, repo="org/repo"))[:2],
                         (train.HOLD, train.HOLD_NO_REVIEW))

        untrusted = self.make_pr(thumbs_up=False, reviews=[{
            "state": "APPROVED", "author": {"login": "outsider", "__typename": "User"},
            "commit": {"oid": self.HEAD}, "submittedAt": snapshot.iso(at(0)), "authorAssociation": "COLLABORATOR",
        }])
        self.assertEqual(train.assess(snapshot.summarize_pr(untrusted, repo="org/repo"))[:2],
                         (train.HOLD, train.HOLD_NO_REVIEW))

        trusted = self.make_pr(thumbs_up=False, reviews=[{
            "state": "APPROVED", "author": {"login": "bob", "__typename": "User"},
            "commit": {"oid": self.HEAD}, "submittedAt": snapshot.iso(at(0)), "authorAssociation": "MEMBER",
        }])
        pr = snapshot.summarize_pr(trusted, repo="org/repo")
        self.assertEqual(train.assess(pr)[0], train.READY)
        self.assertIn("approved by @bob", render.codex_words(pr))

    def test_disallow_self_approve_blocks_github_and_coord_attestations(self):
        self.write_cfg({
            "owner_logins": ["alice", "bob"],
            "accept_github_approvals": True,
            "disallow_self_approve": True,
        })
        # Self GitHub APPROVED does not satisfy review gate
        self_gh = self.make_pr(author="alice", thumbs_up=False, reviews=[{
            "state": "APPROVED", "author": {"login": "alice", "__typename": "User"},
            "commit": {"oid": self.HEAD}, "submittedAt": snapshot.iso(at(0)), "authorAssociation": "MEMBER",
        }])
        self.assertEqual(train.assess(snapshot.summarize_pr(self_gh, repo="org/repo"))[:2],
                         (train.HOLD, train.HOLD_NO_REVIEW))

        # Self `coord train review` and `coord train approve` are blocked; teammate's work passes
        pr = snapshot.summarize_pr(self.make_pr(author="alice", thumbs_up=False, labels=["needs-owner", "owner-approved"]),
                                   repo="org/repo")
        pr["ownerApprovedHead"] = self.HEAD
        pr["ownerApprovedBy"] = "alice"
        verdict, hold, reason = train.assess(pr)
        self.assertEqual((verdict, hold), (train.HOLD, train.HOLD_NEEDS_OWNER))
        self.assertIn("cannot self-approve", reason)

        pr["ownerApprovedBy"] = "bob"
        pr["reviewedHead"] = self.HEAD
        pr["reviewedBy"] = "alice"
        verdict, hold, reason = train.assess(pr)
        self.assertEqual((verdict, hold), (train.HOLD, train.HOLD_NO_REVIEW))
        self.assertIn("cannot self-attest", reason)

        pr["reviewedBy"] = "bob"
        self.assertEqual(train.assess(pr)[0], train.READY)

    def test_self_approval_guard_requires_attribution_on_cached_records(self):
        self.write_cfg({"owner_logins": ["alice", "bob"], "disallow_self_approve": True})
        pr = snapshot.summarize_pr(self.make_pr(author="alice", thumbs_up=False,
                                               labels=["needs-owner", "owner-approved"]), repo="org/repo")
        pr.update(ownerApprovedHead=self.HEAD, ownerApprovedBy="bob", reviewedHead=self.HEAD, reviewedBy="bob")
        self.assertEqual(train.assess(pr)[0], train.READY)
        for field in ("author", "reviewedBy", "ownerApprovedBy"):
            with self.subTest(field=field):
                partial = dict(pr)
                del partial[field]
                self.assertEqual(train.assess(partial)[:2], (train.HOLD, train.HOLD_PARTIAL_DATA))

    def test_count_human_review_threads_flag(self):
        threads = [
            {"isResolved": False, "comments": {"nodes": [{"author": {"login": "bob"}}]}},
            {"isResolved": False, "comments": {"nodes": [{"author": {"login": "alice"}}]}},  # PR author's own note
            {"isResolved": False, "comments": {"nodes": [{"author": {"login": "carol"}}, {"author": {"login": "alice"}}]}},
            {"isResolved": True, "comments": {"nodes": [{"author": {"login": "bob"}}]}},
        ]
        node = self.make_pr(author="alice", threads=threads)
        self.write_cfg({"count_human_review_threads": False})
        self.assertEqual(review.unanswered_findings(node), 0)
        self.write_cfg({"count_human_review_threads": True})
        self.assertEqual(review.unanswered_findings(node), 1)
        pr = snapshot.summarize_pr(node, repo="org/repo")
        verdict, hold, reason = train.assess(pr)
        self.assertEqual((verdict, hold), (train.HOLD, train.HOLD_UNANSWERED_FINDINGS))
        self.assertIn("unanswered review finding", reason)


class PerUserOutageAndBoardFilterTests(unittest.TestCase):
    def test_bad_personal_scope_cannot_start_or_end_a_shared_outage(self):
        parser = cli.parser()
        gh = mock.Mock()
        for user in ("", " ", "@", "@@", "@ alice"):
            for command in ("start", "end"):
                with self.subTest(user=user, command=command):
                    args = parser.parse_args(["outage", command, "claude", "--for", user])
                    with self.assertRaisesRegex(cli.UsageError, "--for"):
                        args.func(args, gh)
        self.assertFalse(gh.mock_calls)
        start = {"kind": "outage", "event": "start", "harness": "claude", "until": snapshot.iso(at(60))}
        blank = {"id": 1, "createdAt": snapshot.iso(at(0)), "payload": dict(start, **{"for": "@"})}
        self.assertFalse(outage.windows([blank]))
        shared = dict(blank, payload=start)
        end = {"id": 2, "createdAt": snapshot.iso(at(1)), "payload": dict(start, event="end", **{"for": " "})}
        self.assertFalse(outage.windows([shared, end])[0]["closed"])

    def test_per_user_outage_isolates_claims_and_conductor(self):
        comments = [
            {"id": 1, "createdAt": snapshot.iso(at(0)), "url": "u/1",
             "payload": {"kind": "outage", "v": 1, "event": "start", "agent": "claude@a:1",
                         "harness": "claude", "for": "alice", "until": snapshot.iso(at(120)),
                         "reason": "Alice weekly limit"}},
        ]
        windows = outage.windows(comments)
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0]["for"], "alice")

        # Alice's agent is down; Bob's agent and shared conductor are NOT down
        self.assertIsNotNone(outage.down(windows, "claude@laptop:wt", at(30), human="alice"))
        self.assertIsNone(outage.down(windows, "claude@laptop:wt", at(30), human="bob"))
        self.assertIsNone(outage.down(windows, "claude@laptop:wt", at(30), human=""))
        self.assertIsNone(outage.down(windows, "conductor@ci:c", at(30)))

        # resolve_claims pauses Alice's stale clock but not Bob's
        claim_comments = [
            {"id": 10, "on": 1, "createdAt": snapshot.iso(at(0)), "url": "u/10",
             "author": {"login": "alice", "type": "User"},
             "payload": {"kind": "claim", "v": 1, "agent": "claude@mac:wt1", "human": "alice",
                         "issue": 1, "branch": "feat/a", "files": ["a.py"]}},
            {"id": 11, "on": 2, "createdAt": snapshot.iso(at(0)), "url": "u/11",
             "author": {"login": "bob", "type": "User"},
             "payload": {"kind": "claim", "v": 1, "agent": "claude@mac:wt2", "human": "bob",
                         "issue": 2, "branch": "feat/b", "files": ["b.py"]}},
        ]
        targets = {"issues": {1: {"state": "OPEN", "title": "A"}, 2: {"state": "OPEN", "title": "B"}}, "branches": {}}
        # At 49h later, Alice had 2h paused so 47h active (not stale); Bob had 0h paused so 49h active (stale)
        resolved = snapshot.resolve_claims(claim_comments, targets, [], at(49 * 60), windows)
        by_issue = {c["issue"]: c for c in resolved}
        self.assertFalse(by_issue[1]["stale"])
        self.assertTrue(by_issue[2]["stale"])

        # Independent end for alice closes only alice's window
        closed = outage.windows(comments + [
            {"id": 2, "createdAt": snapshot.iso(at(45)), "url": "u/2",
             "payload": {"kind": "outage", "v": 1, "event": "end", "agent": "claude@a:1",
                         "harness": "claude", "for": "alice"}},
        ])
        self.assertIsNone(outage.down(closed, "claude@laptop:wt", at(50), human="alice"))

        # Conductor state ignores per-user outages, and outage_line / brief name the user
        snap = {"repo": "org/r", "generatedAt": snapshot.iso(at(30)), "main": {"name": "main", "sha": "a" * 40},
                "prs": [], "claims": [], "overlaps": [], "train": [],
                "runs": {"running": [], "queued": []},
                "outages": [outage.serialize(w) for w in windows],
                "conductor": {"hosts": [{"agent": "conductor@ci:c", "leader": True, "alive": True}]}}
        self.assertEqual(render.conductor_state(snap, at(30)), "up")
        self.assertIn("for @alice", render.board(snap, "me"))
        self.assertIn("(@alice)", render.brief(snap, "me"))

    def test_board_filters_mine_owner_and_path(self):
        pr1 = snapshot.summarize_pr(pr_node(number=10, headRefName="feat/alice", files={"nodes": [{"path": "src/a.py"}]}))
        pr1["author"] = "alice"
        pr2 = snapshot.summarize_pr(pr_node(number=20, headRefName="feat/bob", files={"nodes": [{"path": "docs/b.md"}]}))
        pr2["author"] = "bob"
        c1 = {"issue": 1, "title": "A", "agent": "claude@mac:1", "human": "alice", "branch": "feat/alice",
              "files": ["src/a.py"], "note": "", "claimedAt": snapshot.iso(NOW), "commentId": 1, "url": "u/1",
              "pr": 10, "branchPushed": True, "lastActivity": snapshot.iso(NOW), "mergedPr": None, "stale": False, "contested": False}
        c2 = {"issue": 2, "title": "B", "agent": "claude@mac:2", "human": "bob", "branch": "feat/other",
              "files": ["docs/b.md"], "note": "", "claimedAt": snapshot.iso(NOW), "commentId": 2, "url": "u/2",
              "pr": None, "branchPushed": False, "lastActivity": snapshot.iso(NOW), "mergedPr": None, "stale": False, "contested": False}
        snap = {
            "schema": 1, "generatedAt": snapshot.iso(NOW), "repo": "org/r",
            "main": {"name": "main", "sha": "a" * 40}, "prs": [pr1, pr2], "claims": [c1, c2],
            "overlaps": [{"a": "PR #10", "b": "claim #2", "files": ["x"]}],
            "train": [{"pr": 10, "addedAt": snapshot.iso(NOW), "agent": "claude@mac:1", "headAtAdd": "a" * 40, "headMoved": False},
                      {"pr": 20, "addedAt": snapshot.iso(NOW), "agent": "claude@mac:2", "headAtAdd": "a" * 40, "headMoved": False}],
            "runs": {"running": [], "queued": []}, "messages": [], "outages": [], "conductor": {"hosts": [], "escalations": []},
        }

        with mock.patch.dict(os.environ, {"COORD_USER": "alice"}):
            mine_snap, mine_labels = cli.filter_snapshot(snap, me="claude@mac:9", mine=True)
        self.assertEqual(mine_labels, ["mine"])
        self.assertEqual([p["number"] for p in mine_snap["prs"]], [10])
        self.assertEqual([c["issue"] for c in mine_snap["claims"]], [1])
        self.assertEqual([t["pr"] for t in mine_snap["train"]], [10])

        owner_snap, owner_labels = cli.filter_snapshot(snap, owner="@Bob")
        self.assertEqual(owner_labels, ["owner=bob"])
        self.assertEqual([p["number"] for p in owner_snap["prs"]], [20])
        self.assertEqual([c["issue"] for c in owner_snap["claims"]], [2])

        path_snap, path_labels = cli.filter_snapshot(snap, path_prefix="src/")
        self.assertEqual(path_labels, ["path=src"])
        self.assertEqual([p["number"] for p in path_snap["prs"]], [10])
        self.assertEqual([c["issue"] for c in path_snap["claims"]], [1])

        # CLI `coord board --owner alice --json` emits filtered snapshot without extra API calls
        with mock.patch.object(cli, "get_snapshot", return_value=snap), \
                mock.patch.object(cli, "unread_direct", return_value=0), \
                mock.patch.object(cli, "budget_words", return_value="API: 5000 left"):
            buf = io.StringIO()
            saved = sys.stdout
            sys.stdout = buf
            try:
                rc = cli.cmd_board(cli.parser().parse_args(["board", "--owner", "alice", "--json"]), mock.Mock(repo="org/r", app=None))
            finally:
                sys.stdout = saved
        self.assertEqual(rc, cli.EXIT_OK)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["filters"], ["owner=alice"])
        self.assertEqual([p["number"] for p in parsed["prs"]], [10])

    def test_cli_outage_for_and_claim_human_markers(self):
        self.assertIn(train.HOLD_CHANGES_REQUESTED, train.HOLD_CLASSES)
        self.assertIn(train.HOLD_CHANGES_REQUESTED, train.HOLD_ACTIONS)
        posted_bodies = []

        class FakeGH:
            repo = "org/r"

            def rest(self, path, method="GET", body=None):
                if "labels=coord" in path:
                    return [{"number": 900}]
                if method == "POST" and path.endswith("/comments"):
                    posted_bodies.append(body["body"])
                    return {"id": 500, "html_url": "u/500"}
                return {}

        until_iso = snapshot.iso(snapshot.now_utc() + dt.timedelta(hours=2))
        with mock.patch.dict(os.environ, {"COORD_USER": "@alice"}), \
                mock.patch.object(cli.cache, "invalidate_snapshot"):
            out = io.StringIO()
            saved = sys.stdout
            sys.stdout = out
            try:
                rc1 = cli.cmd_outage_start(
                    cli.parser().parse_args(["outage", "start", "claude", "--for", "@alice",
                                             "--until", until_iso, "--note", "limit"]),
                    FakeGH(),
                )
                rc2 = cli.cmd_outage_end(
                    cli.parser().parse_args(["outage", "end", "claude", "--for", "alice"]),
                    FakeGH(),
                )
            finally:
                sys.stdout = saved
        self.assertEqual((rc1, rc2), (cli.EXIT_OK, cli.EXIT_OK))
        self.assertEqual(marker.decode(posted_bodies[0])["for"], "alice")
        self.assertEqual(marker.decode(posted_bodies[1])["for"], "alice")
        self.assertIn("for @alice", out.getvalue())


if __name__ == "__main__":
    unittest.main()
