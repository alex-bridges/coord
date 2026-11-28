"""A read GitHub drops or answers with a gateway error is tried again; a write never is.

Run: python3 -m unittest tests.test_transient_retry

The merge train's step exited 3 on the first such blip (HTTP 502/504, IncompleteRead,
a timed-out `git fetch`), on errors a second try a few seconds later clears. Every
GitHub and git here is local.
"""

from __future__ import annotations

import email.message
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from coordlib import gh as ghmodule  # noqa: E402
from coordlib import train_step  # noqa: E402
from coordlib.gh import GitHub, GitHubError, NotFound  # noqa: E402

REPO = "o/r"


class FakeResponse:
    def __init__(self, body):
        self._body = json.dumps(body).encode()
        self.headers = email.message.Message()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(url, code):
    return urllib.error.HTTPError(url, code, "err", email.message.Message(), io.BytesIO(b'{"message":"Server Error"}'))


class HTTPRetryTests(unittest.TestCase):
    def setUp(self):
        self.cache_root = tempfile.mkdtemp()
        self.saved_cache = os.environ.get("COORD_CACHE_DIR")
        os.environ["COORD_CACHE_DIR"] = self.cache_root
        self.sleeps = []
        original_sleep, original_open = ghmodule._sleep, ghmodule.api_open
        ghmodule._sleep = self.sleeps.append
        self.addCleanup(setattr, ghmodule, "_sleep", original_sleep)
        self.addCleanup(setattr, ghmodule, "api_open", original_open)

    def tearDown(self):
        shutil.rmtree(self.cache_root, ignore_errors=True)
        if self.saved_cache is None:
            os.environ.pop("COORD_CACHE_DIR", None)
        else:
            os.environ["COORD_CACHE_DIR"] = self.saved_cache

    def serve(self, *answers):
        """api_open that gives `answers` in order: an exception is raised, anything else returned."""
        calls = []

        def opener(request, timeout=None):
            calls.append((request.get_method(), request.full_url))
            answer = answers[len(calls) - 1]
            if isinstance(answer, BaseException):
                raise answer
            return FakeResponse(answer)

        ghmodule.api_open = opener
        return calls

    def github(self):
        return GitHub(REPO, transport="http", token="t")

    def test_a_502_then_success_is_one_answer(self):
        url = "https://api.github.com/repos/o/r/actions/runs/1/jobs"
        calls = self.serve(http_error(url, 502), {"jobs": []})
        gh = self.github()
        self.assertEqual(gh.rest("repos/{repo}/actions/runs/1/jobs"), {"jobs": []})
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.sleeps, [2.0])
        self.assertEqual(gh.calls, 2)

    def test_an_incomplete_read_is_tried_again(self):
        calls = self.serve(http.client.IncompleteRead(b"x" * 10, 5), [{"filename": "a"}])
        self.assertEqual(self.github().rest("repos/{repo}/pulls/1/files"), [{"filename": "a"}])
        self.assertEqual(len(calls), 2)

    def test_a_graphql_query_is_a_read(self):
        url = "https://api.github.com/graphql"
        calls = self.serve(http_error(url, 504), {"data": {"ok": True}})
        self.assertEqual(self.github()._http("POST", "graphql", {"query": "{ viewer { login } }"})[0],  # noqa: SLF001
                         {"data": {"ok": True}})
        self.assertEqual(len(calls), 2)

    def test_three_failures_fail_the_call(self):
        url = "https://api.github.com/repos/o/r/pulls/1/files"
        calls = self.serve(http_error(url, 502), http_error(url, 502), http_error(url, 502))
        with self.assertRaises(GitHubError) as caught:
            self.github().rest("repos/{repo}/pulls/1/files")
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.sleeps, [2.0, 5.0])

    def test_a_write_is_never_sent_twice(self):
        url = "https://api.github.com/repos/o/r/issues/1/comments"
        calls = self.serve(http_error(url, 502))
        with self.assertRaises(GitHubError):
            self.github().rest("repos/{repo}/issues/1/comments", method="POST", body={"body": "hi"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sleeps, [])

    def test_a_404_or_403_is_not_transient(self):
        url = "https://api.github.com/repos/o/r/pulls/9"
        calls = self.serve(http_error(url, 404))
        with self.assertRaises(NotFound):
            self.github().rest("repos/{repo}/pulls/9")
        calls = self.serve(http_error(url, 403))
        with self.assertRaises(GitHubError):
            self.github().rest("repos/{repo}/pulls/9")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sleeps, [])


class FetchRetryTests(unittest.TestCase):
    def setUp(self):
        self.sleeps = []
        original_sleep, original_run = train_step._sleep, train_step.subprocess.run
        train_step._sleep = self.sleeps.append
        self.addCleanup(setattr, train_step, "_sleep", original_sleep)
        self.addCleanup(setattr, train_step.subprocess, "run", original_run)

    def fake_git(self, *results):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            code, stderr = results[len(calls) - 1]
            return subprocess.CompletedProcess(argv, code, "", stderr)

        train_step.subprocess.run = run
        return calls

    TIMEOUT = ("fatal: unable to access 'https://github.com/o/r.git/': "
               "Recv failure: Operation timed out")

    def test_a_timed_out_fetch_is_tried_again(self):
        calls = self.fake_git((128, self.TIMEOUT), (0, ""))
        train_step.Git(tempfile.gettempdir()).out("fetch", "--quiet", "origin", "+refs/heads/main:refs/remotes/origin/main")
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.sleeps, [2.0])

    def test_a_fetch_that_keeps_failing_raises(self):
        calls = self.fake_git((128, self.TIMEOUT), (128, self.TIMEOUT), (128, self.TIMEOUT))
        with self.assertRaises(train_step.GitError):
            train_step.Git(tempfile.gettempdir()).out("fetch", "--quiet", "origin")
        self.assertEqual(len(calls), 3)

    def test_a_missing_ref_or_a_push_is_not_repeated(self):
        calls = self.fake_git((128, "fatal: couldn't find remote ref refs/pull/9/head"))
        with self.assertRaises(train_step.GitError):
            train_step.Git(tempfile.gettempdir()).out("fetch", "--quiet", "origin", "+refs/pull/9/head:refs/coord/pr/9")
        calls = self.fake_git((128, self.TIMEOUT))
        with self.assertRaises(train_step.GitError):
            train_step.Git(tempfile.gettempdir()).out("push", "origin", "HEAD:refs/heads/train/x")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.sleeps, [])


if __name__ == "__main__":
    unittest.main()
