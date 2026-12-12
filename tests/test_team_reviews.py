"""Merge decisions on partial review data, using synthetic GraphQL and REST responses."""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_coord import BOT, pr_node, reaction  # noqa: E402
from coordlib import config, review, snapshot, train  # noqa: E402


class TeamReviewDataTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, COORD_CONFIG=os.devnull)
        env.start()
        self.addCleanup(env.stop)
        options = mock.patch.dict(config.load(), count_human_review_threads=True, owner_logins=["bob"])
        options.start()
        self.addCleanup(options.stop)

    def node(self, **kwargs):
        return pr_node(author={"login": "alice"}, reactions={"nodes": [reaction("THUMBS_UP", 30)]}, **kwargs)

    def test_partial_reviews_hold_even_when_codex_approved(self):
        for reviews in (None, {"totalCount": 1, "nodes": [None]},
                        {"totalCount": 1, "nodes": [{"author": None, "state": "CHANGES_REQUESTED"}]}):
            with self.subTest(reviews=reviews):
                node = self.node(latestOpinionatedReviews=reviews)
                snapshot.complete_pr_node(None, node)
                self.assertTrue(node["incomplete"])
                summary = snapshot.summarize_pr(node, repo="org/repo")
                self.assertTrue(summary["codex"]["approved"])
                self.assertEqual(train.assess(summary)[:2], (train.HOLD, train.HOLD_PARTIAL_DATA))

    def test_rest_cannot_silently_discard_an_anonymous_change_request(self):
        for entry in (None, {"user": None, "state": "CHANGES_REQUESTED"}):
            reviews = snapshot.rest_opinionated_reviews([entry])
            summary = snapshot.summarize_pr(self.node(latestOpinionatedReviews=reviews), repo="org/repo")
            self.assertEqual(train.assess(summary)[:2], (train.HOLD, train.HOLD_PARTIAL_DATA))

    def test_bot_reply_without_suffix_does_not_clear_an_unanswered_thread(self):
        threads = snapshot.rest_review_threads([
            {"id": 1, "user": {"login": "bob", "type": "User"}},
            {"id": 2, "in_reply_to_id": 1, "user": {"login": "build-helper", "type": "Bot"}},
        ])
        node = self.node(reviewThreads={"nodes": threads})
        self.assertEqual(review.finding_status(node), (0, True))
        threads[0]["isResolved"] = False
        self.assertEqual(review.finding_status(node), (1, False))
        threads[0]["isResolved"] = True
        self.assertEqual(review.finding_status(node), (0, False))

    def test_unknown_pr_author_cannot_receive_self_approval_exemption(self):
        node = self.node(latestOpinionatedReviews={"nodes": [
            {"state": "APPROVED", "author": {"login": "bob"}, "commit": {"oid": "a" * 40}}
        ]})
        node["author"] = None
        with mock.patch.dict(config.load(), accept_github_approvals=True, disallow_self_approve=True):
            summary = snapshot.summarize_pr(node, repo="org/repo")
            self.assertEqual(summary["humanReviews"]["approvedAtHeadBy"], [])
            self.assertEqual(train.assess(summary)[:2], (train.HOLD, train.HOLD_PARTIAL_DATA))
        self.assertEqual(train.assess(snapshot.summarize_pr(node, repo="org/repo"))[0], train.READY)

    def rest_node(self, *authors):
        comments = [{"id": i + 1, "user": {"login": login}, "in_reply_to_id": 1 if i else None}
                    for i, login in enumerate(authors)]
        node = self.node(reviewThreads={"nodes": snapshot.rest_review_threads(comments)})
        return node

    def test_rest_only_human_thread_requires_confirmation_instead_of_claiming_unresolved(self):
        for env in ({"COORD_REST_ONLY": "1"}, {"CLAUDE_CODE_REMOTE": "true"}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                gh = mock.Mock(repo="org/repo")
                gh.rest.return_value = {"mergeable": True}
                gh.rest_paginated.side_effect = lambda path: (
                    [{"id": 1, "user": {"login": "bob"}}] if "pulls/101/comments" in path else [])
                pull = {"number": 101, "user": {"login": "alice"}, "base": {"ref": "main"},
                        "head": {"sha": "a" * 40, "repo": {"full_name": gh.repo}}}
                node = snapshot.with_rest_fallback(gh, gh.graphql, lambda: snapshot.rest_pr_node(gh, pull))
                gh.graphql.assert_not_called()
                self.assertIsNone(node["reviewThreads"]["nodes"][0]["isResolved"])
                summary = snapshot.summarize_pr(node, repo=gh.repo)
                self.assertEqual(summary["unansweredFindings"], 0)
                verdict, hold, why = train.assess(summary)
                self.assertEqual((verdict, hold), (train.HOLD, train.HOLD_PARTIAL_DATA))
                self.assertIn("GraphQL", why)
                self.assertIn("REST", why)
                with mock.patch.dict(config.load(), count_human_review_threads=False):
                    self.assertEqual(snapshot.summarize_pr(node, repo=gh.repo)["incomplete"], [])

    def test_real_resolution_and_replies_clear_the_hold(self):
        node = self.rest_node("bob")
        thread = node["reviewThreads"]["nodes"][0]
        for resolved, verdict in ((False, train.HOLD), (True, train.READY)):
            thread["isResolved"] = resolved
            summary = snapshot.summarize_pr(node, repo="org/repo")
            self.assertFalse(summary["incomplete"])
            self.assertEqual(train.assess(summary)[0], verdict)
        for authors in (("alice",), ("bob", "alice"), (BOT, "alice")):
            summary = snapshot.summarize_pr(self.rest_node(*authors), repo="org/repo")
            self.assertEqual(train.assess(summary)[0], train.READY)
        self.assertEqual(review.unanswered_findings(self.rest_node(BOT)), 1)
        for authors in (("bob", "bob"), ("bob", BOT)):
            summary = snapshot.summarize_pr(self.rest_node(*authors), repo="org/repo")
            self.assertEqual(train.assess(summary)[:2], (train.HOLD, train.HOLD_PARTIAL_DATA))
