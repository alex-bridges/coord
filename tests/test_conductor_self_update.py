"""The conductor's self-update (#1406): untracked files no longer stall it, a collision with an
incoming path blocks it without touching the file, ignored build stubs stay ignored, a checkout
stuck for a day goes to the owner, and a checkout that moves catches up the review requests it
may have missed. The update paths run against real Git repositories in a temporary directory."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from coordlib import cache, cli, conductor, lease, marker, render  # noqa: E402
import conductor_config_fixture  # noqa: E402
from test_conductor import FakeGitHub, at, make_config  # noqa: E402


def setUpModule():
    conductor_config_fixture._module_path = conductor_config_fixture.use_example_config()


def tearDownModule():
    conductor_config_fixture.restore(conductor_config_fixture._module_path)


def git(cwd: Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env).stdout.strip()


@unittest.skipUnless(shutil.which("git"), "needs git")
class SelfUpdateTests(unittest.TestCase):
    """update_checkout against a bare origin, a seed clone that pushes to it, and the
    conductor's checkout, detached at origin/main as install.sh leaves it."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.origin, self.seed, self.checkout = root / "origin.git", root / "seed", root / "checkout"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.seed)], check=True)
        (self.seed / ".gitignore").write_text("/.build/\n")
        (self.seed / "README.md").write_text("one\n")
        self.commit("first")
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.checkout)], check=True)
        git(self.checkout, "checkout", "-q", "--detach", "origin/main")
        self.config = conductor.Config(home=str(self.checkout), state_dir=str(root / "state"), claude="unused",
                                       agent="conductor@Tycho:conductor", host="Tycho")

    def commit(self, message: str) -> str:
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", message)
        if not git(self.seed, "remote"):
            git(self.seed, "remote", "add", "origin", str(self.origin))
        git(self.seed, "push", "-q", "origin", "main")
        return git(self.seed, "rev-parse", "HEAD")

    def update(self) -> conductor.Watcher:
        watcher = conductor.Watcher(self.config, gh=None, now=at(0))
        watcher.update_checkout()
        return watcher

    def head(self) -> str:
        return git(self.checkout, "rev-parse", "HEAD")

    def test_an_unrelated_untracked_file_no_longer_blocks_the_update(self):
        (self.checkout / "notes.txt").write_text("mine\n")
        (self.seed / "Tools").mkdir()
        (self.seed / "Tools" / "new.py").write_text("x = 1\n")
        self.commit("second")
        main = self.commit_more("third")
        watcher = self.update()
        self.assertEqual(self.head(), main)
        self.assertEqual((self.checkout / "notes.txt").read_text(), "mine\n")
        record = watcher.state["checkout"]
        self.assertEqual((record["sha"], record["behind"], record["updatedAt"]), (main, 0, conductor.iso(at(0))))
        self.assertNotIn("failure", record)
        self.assertEqual(watcher.lines, [])

    def commit_more(self, message: str) -> str:
        (self.seed / "README.md").write_text(message + "\n")
        return self.commit(message)

    def test_an_untracked_file_the_update_would_overwrite_blocks_it_and_is_left_alone(self):
        before = self.head()
        (self.checkout / "incoming.txt").write_text("local bytes\n")
        (self.seed / "incoming.txt").write_text("from main\n")
        main = self.commit("adds incoming.txt")
        self.commit_more("and one more")
        watcher = self.update()
        self.assertEqual(self.head(), before, "not moved")
        self.assertEqual((self.checkout / "incoming.txt").read_text(), "local bytes\n", "never overwritten or cleaned")
        record = watcher.state["checkout"]
        self.assertIn("incoming.txt", record["failure"])
        self.assertIn("would overwrite untracked files", record["failure"])
        self.assertEqual((record["sha"], record["behind"], record["failingSince"]), (before, 2, conductor.iso(at(0))))
        self.assertNotIn("updatedAt", record, "never updated")
        self.assertTrue(any("incoming.txt" in line for line in watcher.lines))
        self.assertNotEqual(main, before)

    def test_an_untracked_directory_in_the_way_of_an_incoming_file_blocks_it(self):
        before = self.head()
        (self.checkout / "tool").mkdir()
        (self.checkout / "tool" / "draft.md").write_text("draft\n")
        (self.seed / "tool").write_text("a file now\n")
        self.commit("adds tool as a file")
        watcher = self.update()
        self.assertEqual(self.head(), before)
        self.assertEqual((self.checkout / "tool" / "draft.md").read_text(), "draft\n")
        self.assertIn("tool/draft.md", watcher.state["checkout"]["failure"])

    def ignore_locally(self, pattern: str) -> None:
        """An ignore rule only the checkout has, so the seed commits the path normally."""
        with open(self.checkout / ".git" / "info" / "exclude", "a", encoding="utf-8") as exclude:
            exclude.write(pattern + "\n")

    def test_an_ignored_file_the_update_would_overwrite_blocks_it_and_is_left_alone(self):
        # Git overwrites ignored files on checkout without a word, so this is the case
        # collisions() alone guards.
        self.ignore_locally("*.o")
        before = self.head()
        (self.checkout / "x.o").write_text("LOCAL\n")
        self.assertEqual(git(self.checkout, "status", "--porcelain"), "", "x.o is ignored, not untracked")
        (self.seed / "x.o").write_text("MAIN\n")
        self.commit("adds x.o")
        watcher = self.update()
        self.assertEqual(self.head(), before)
        self.assertEqual((self.checkout / "x.o").read_text(), "LOCAL\n")
        self.assertIn("x.o", watcher.state["checkout"]["failure"])

    def test_an_ignored_file_differing_only_in_case_from_an_incoming_path_blocks_it(self):
        # On a case-insensitive file system (macOS/Windows) main adding Y.o would overwrite y.o.
        self.ignore_locally("*.o")
        before = self.head()
        (self.checkout / "y.o").write_text("LOCAL\n")
        (self.seed / "Y.o").write_text("MAIN\n")
        self.commit("adds Y.o")
        watcher = self.update()
        self.assertEqual(self.head(), before)
        self.assertEqual((self.checkout / "y.o").read_text(), "LOCAL\n")
        self.assertIn("y.o", watcher.state["checkout"]["failure"])

    def test_an_ignored_directory_with_a_non_ascii_name_in_the_way_blocks_it(self):
        # Git quotes non-ASCII paths by default (core.quotePath): compared as "caf\303\251/"
        # against "caf\303\251", the collision went unseen and the checkout deleted the
        # ignored directory's files (Codex on #2029). The untracked scratch file no longer
        # blocks the update by itself, which is what exposed the directory.
        self.ignore_locally("café/")
        before = self.head()
        (self.checkout / "café").mkdir()
        (self.checkout / "café" / "notes.txt").write_text("LOCAL\n")
        (self.checkout / "scratch.txt").write_text("untracked\n")
        (self.seed / "café").write_text("MAIN\n")
        self.commit("adds café as a file")
        watcher = self.update()
        self.assertEqual(self.head(), before)
        self.assertEqual((self.checkout / "café" / "notes.txt").read_text(), "LOCAL\n")
        self.assertIn("café", watcher.state["checkout"]["failure"])

    def test_an_unreadable_status_is_recorded_as_a_failure(self):
        watcher = conductor.Watcher(self.config, gh=None, now=at(0))
        real = watcher.git
        watcher.git = lambda args: (128, "") if args[0] == "status" else real(args)
        watcher.update_checkout()
        self.assertIn("git status", watcher.state["checkout"]["failure"])
        self.assertEqual(watcher.state["checkout"]["failingSince"], conductor.iso(at(0)))

    def test_a_tracked_edit_still_blocks_the_update(self):
        before = self.head()
        (self.checkout / "README.md").write_text("edited by hand\n")
        self.commit_more("second")
        watcher = self.update()
        self.assertEqual(self.head(), before)
        self.assertEqual((self.checkout / "README.md").read_text(), "edited by hand\n")
        self.assertIn("local changes to tracked files", watcher.state["checkout"]["failure"])
        self.assertEqual(watcher.state["checkout"]["behind"], 1, "the lag is reported while blocked")

    def test_a_branch_still_blocks_the_update(self):
        before = self.head()
        git(self.checkout, "checkout", "-q", "-b", "work")
        self.commit_more("second")
        watcher = self.update()
        self.assertEqual(self.head(), before)
        self.assertIn("on a branch", watcher.state["checkout"]["failure"])

    def test_the_root_build_stub_that_stalled_it_is_ignored(self):
        stub = self.checkout / ".build"
        stub.mkdir()
        (stub / ".buildSystem_debug").write_text("")
        (stub / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
        self.assertEqual(git(self.checkout, "status", "--porcelain"), "", "the root .gitignore covers /.build/")
        main = self.commit_more("second")
        watcher = self.update()
        self.assertEqual(self.head(), main)
        self.assertTrue((stub / "CACHEDIR.TAG").exists())
        self.assertNotIn("failure", watcher.state["checkout"])

    def test_a_later_success_clears_the_failure(self):
        (self.checkout / "incoming.txt").write_text("local\n")
        (self.seed / "incoming.txt").write_text("main\n")
        main = self.commit("adds incoming.txt")
        watcher = conductor.Watcher(self.config, gh=None, now=at(0))
        watcher.update_checkout()
        self.assertIn("failingSince", watcher.state["checkout"])
        (self.checkout / "incoming.txt").unlink()  # owner moves it by hand
        later = conductor.Watcher(self.config, gh=None, now=at(60))
        later.state = watcher.state
        later.update_checkout()
        self.assertEqual(self.head(), main)
        self.assertNotIn("failure", later.state["checkout"])
        self.assertNotIn("failingSince", later.state["checkout"])
        self.assertEqual(later.state["checkout"]["updatedAt"], conductor.iso(at(60)))


class FakeCheckout:
    """A scripted `git` for the watcher's tick: the checkout is at `head`, origin/main at
    `main`, and `untracked` lists the checkout's untracked files."""

    def __init__(self, head="a" * 40, main="b" * 40, added="incoming.txt\n", untracked="incoming.txt\n"):
        self.head, self.main, self.added, self.untracked = head, main, added, untracked
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        if args[:1] == ["status"]:
            return 0, ""
        if args[:1] == ["symbolic-ref"]:
            return 1, ""
        if args[:1] == ["ls-remote"]:
            return 0, f"ref: refs/heads/main\tHEAD\n{self.main}\tHEAD\n"
        if args[:1] == ["check-ref-format"]:
            return 0, ""
        if args[:1] == ["fetch"]:
            return 0, ""
        if args[:1] == ["rev-parse"]:
            target = args[-1]
            return 0, (self.main if target.startswith("refs/remotes/origin/") else self.head) + "\n"
        if args[:1] == ["rev-list"]:
            return 0, "3\n"
        if args[:1] == ["diff"]:
            return 0, self.nul(args, self.added)
        if args[:1] == ["ls-files"]:
            return 0, "" if "--ignored" in args else self.nul(args, self.untracked)
        if args[:1] == ["checkout"]:
            self.head = self.main
            return 0, ""
        return 1, ""

    @staticmethod
    def nul(args, listing: str) -> str:
        """The listings are written one path per line; with -z Git separates them with NUL."""
        return listing.replace("\n", "\0") if "-z" in args else listing


class SelfUpdateWatcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"COORD_CACHE_DIR": os.path.join(self.tmp.name, "cache")})
        env.start()
        self.addCleanup(env.stop)
        snap = mock.patch.object(cli, "get_snapshot", return_value={"prs": [], "claims": [], "train": []})
        snap.start()
        self.addCleanup(snap.stop)
        self.gh = FakeGitHub()
        self.config = make_config(os.path.join(self.tmp.name, "state"))
        self.config.update_checkout = True
        self.git = FakeCheckout()

    def tick(self, minutes):
        self.gh.clock_minutes = minutes
        watcher = conductor.Watcher(self.config, self.gh, now=at(minutes), git=self.git,
                                    runner=lambda *a, **k: self.fail("no model run"), disk=lambda path: 100.0)
        watcher.app_gh_factory = lambda: None
        return watcher.tick()

    def escalations(self):
        return self.gh.records("conductor", "escalate")

    def test_a_checkout_stuck_for_a_day_goes_to_owner_once_a_day(self):
        lines = self.tick(0)
        self.assertTrue(any("would overwrite untracked files" in line for line in lines))
        self.assertEqual(self.escalations(), [], "a fresh failure is on the board, not a page")
        self.tick(23 * 60)
        self.assertEqual(self.escalations(), [])
        self.tick(24 * 60 + 1)
        self.assertEqual(len(self.escalations()), 1)
        text = [c["body"] for c in self.gh.issue_comments
                if (marker.decode(c["body"]) or {}).get("event") == "escalate"][0]
        self.assertIn("incoming.txt", text)
        self.assertIn("3 commits behind", text)
        self.assertIn("Nothing was cleaned", text)
        self.tick(26 * 60)
        self.assertEqual(len(self.escalations()), 1, "at most once per REMIND_AFTER")
        self.assertEqual(self.git.head, "a" * 40, "never moved past the collision")
        self.assertFalse(any(args[:1] in (["clean"], ["reset"], ["checkout"]) for args in self.git.calls))

    def test_the_beat_and_the_board_show_the_sha_lag_and_failure(self):
        self.tick(0)
        beat = self.gh.records("conductor", "beat")[0]
        self.assertEqual(beat["checkout"]["sha"], "a" * 40)
        self.assertEqual(beat["checkout"]["behind"], 3)
        self.assertIn("incoming.txt", beat["checkout"]["failure"])
        comments = [dict(c, payload=marker.decode(c["body"]), author={"login": "example-owner", "type": "User"})
                    for c in self.gh.issue_comments]
        hosts = lease.hosts(comments, at(90), self.gh.repo)
        self.assertEqual(hosts[0]["checkout"]["failingSince"], conductor.iso(at(0)))
        board = "\n".join(render.conductor_lines({"conductor": {"hosts": hosts}}, at(90)))
        self.assertIn("checkout aaaaaaaaa, 3 behind main", board)
        self.assertIn("CHECKOUT NOT UPDATING for 1h30m", board)

    def test_a_successful_update_is_reported_at_main(self):
        self.git.untracked = "unrelated.txt\n"
        self.tick(0)
        beat = self.gh.records("conductor", "beat")[0]
        self.assertEqual((beat["checkout"]["sha"], beat["checkout"]["behind"]), ("b" * 40, 0))
        self.assertEqual(beat["checkout"]["updatedAt"], conductor.iso(at(0)))
        self.assertNotIn("failure", beat["checkout"])

    def test_malformed_checkout_fields_render_nothing(self):
        for value in (None, "x", {}, {"sha": 5}, {"sha": "abc", "behind": "many", "updatedAt": "never"}):
            parsed = lease._checkout(value)
            if parsed is not None:
                self.assertEqual((parsed["behind"], parsed["updatedAt"]), (None, None))

    def request(self, minutes):
        comment = self.gh.raw(marker.compose("@example-reviewer review",
                                             {"kind": "msg", "v": 1, "agent": "codex@E:x", "to": ["#7"]}), minutes)
        comment["html_url"] = f"https://github.com/o/r/pull/7#issuecomment-{comment['id']}"
        comment["issue_url"] = "https://api/repos/o/r/issues/7"
        self.gh.repo_comments.append(comment)
        return comment

    def pending_reviews(self):
        return {key for key, record in (conductor.load_state(self.config).get("reviews") or {}).items()
                if record.get("status") == "pending"}

    def run_with_a_missed_request(self, moved: bool):
        self.git = FakeCheckout(head="a" * 40, main="a" * 40, untracked="")
        self.tick(0)  # leader from here on: the takeover rescan is spent
        self.tick(20)
        # A request the cursor has already passed and this state never held: it was seen by
        # a run on the old code, whose state did not survive.
        self.assertGreater(cache.load_cursor(self.gh.repo, self.config.agent), conductor.iso(at(-30)))
        missed = self.request(-30)
        if moved:
            self.git.main = "c" * 40  # main moves; the next slow tick updates the checkout
        self.tick(40)
        self.tick(60)
        return str(missed["id"])

    def test_after_the_checkout_moves_missed_review_requests_are_caught_up(self):
        missed = self.run_with_a_missed_request(moved=True)
        self.assertIn(missed, self.pending_reviews())

    def test_the_first_tick_after_upgrading_catches_up_missed_review_requests(self):
        # A conductor upgraded from the code before #1406 is already the leader (no takeover
        # rescan) and has no checkout record, so there is no SHA to compare (Codex on #2029).
        self.git = FakeCheckout(head="a" * 40, main="a" * 40, untracked="")
        self.tick(0)
        self.tick(20)
        state = conductor.load_state(self.config)
        self.assertTrue(state.get("wasLeader"))
        state.pop("checkout", None)
        conductor.save_state(self.config, state)
        missed = self.request(-30)
        self.tick(40)
        self.tick(60)
        self.assertIn(str(missed["id"]), self.pending_reviews())

    def test_without_a_move_no_extra_rescan_runs(self):
        missed = self.run_with_a_missed_request(moved=False)
        self.assertNotIn(missed, self.pending_reviews())


if __name__ == "__main__":
    unittest.main()
