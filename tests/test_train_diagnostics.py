"""A tagged source error can skip a retry, never the train's shared-main check."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_train as base  # noqa: E402
from coordlib import train  # noqa: E402


def setUpModule():
    base.setUpModule()


SWIFT = "coord:compile: Tests/Clock.swift:93:67: error: cannot find 'usleep' in scope"
TYPE_CHECK = ("coord:compile: Tests/Audio.swift:105:20: error: the compiler is unable to type-check this "
              "expression in reasonable time; try breaking up the expression into distinct sub-expressions")
MEMBER = "coord:compile: Sources/Host.swift:275:14: error: value of type 'Host' has no member 'makeEngine'"
CLANG = ("coord:compile: src/rounding.cpp:12:10: fatal error: module 'Engine' is needed but has not been "
         "provided, and implicit use of module files is disabled")


def detail(message=SWIFT, level="failure", **fields):
    job = dict(name="Build", conclusion="failure", runner_id=21,
               steps=[{"name": "Compile", "conclusion": "failure"}])
    job.update(fields)
    return train.job_detail(job, [{"message": "Process completed with exit code 1."},
                                  {"message": message, "annotation_level": level}])


class DiagnosticTests(unittest.TestCase):
    def test_only_explicit_failure_annotations_with_a_known_source_error_qualify(self):
        for message in (SWIFT, TYPE_CHECK, MEMBER, CLANG):
            with self.subTest(message=message):
                self.assertEqual(train.classify([detail(message)]), train.COMPILE)
        for message in (SWIFT.split("coord:compile: ")[1], SWIFT + "\nextra", SWIFT.replace("93:67", "0:67"),
                        SWIFT.replace(".swift", ".txt"), "coord:compile: Build failed",
                        "coord:compile: Tests/T.swift:1:2: error: XCTAssertEqual failed",
                        "coord:compile: A.swift:1:2: error: no such module 'Package'",
                        "coord:compile: source.cpp:1:2: fatal error: file not found"):
            with self.subTest(message=message):
                self.assertEqual(train.classify([detail(message)]), train.REAL)
        self.assertEqual(train.classify([detail(level="warning")]), train.REAL)
        self.assertEqual(train.classify([detail(level=None)]), train.REAL)
        self.assertEqual(train.classify([detail(runner_id=None)]), train.REAL)
        self.assertEqual(train.classify([detail(steps=[{"name": "Compile", "conclusion": "success"}])]), train.REAL)
        self.assertEqual(train.classify([detail(steps=[{"name": "Compile", "conclusion": "cancelled"}])]), train.REAL)
        self.assertEqual(train.classify([detail(conclusion="cancelled")]), train.REAL)
        self.assertEqual(train.classify([detail(runner_id=0)]), train.INFRA)
        self.assertEqual(train.classify([detail(conclusion="timed_out")]), train.TIMEOUT)

    def test_ambiguous_and_mixed_failures_retain_their_retry(self):
        run = dict(status="completed", run_attempt=1, conclusion="failure")
        for other in (base.failed_job(), detail(runner_id=0), detail(conclusion="timed_out")):
            reason = train.classify([detail(), other])
            self.assertEqual(reason, train.REAL)
            self.assertEqual(train.run_action(run, 1, reason), "rerun")
        cancelled = base.failed_job(annotations=("The run was canceled by @owner.",))
        self.assertEqual(train.classify([detail(), cancelled]), train.USER_CANCEL)
        for conclusion in ("cancelled", "timed_out"):
            self.assertEqual(train.run_action(dict(run, conclusion=conclusion), 1, train.COMPILE), "rerun")
        self.assertEqual(train.run_action(dict(run, status="in_progress"), 1, train.COMPILE), "wait")

    def test_every_failed_job_must_qualify_except_aggregate_checks(self):
        reason = train.classify([detail(), detail(CLANG), base.failed_job(train.VERDICT_JOB)])
        self.assertEqual(reason, train.COMPILE)
        run = dict(status="completed", run_attempt=1, conclusion="failure")
        self.assertEqual(train.run_action(run, 2, reason), "split")
        self.assertEqual(train.run_action(run, 1, reason), "eject")


class DiagnosticStepTests(unittest.TestCase):
    def setUp(self):
        self.git = base.StepTests()
        self.addCleanup(self.git.doCleanups)
        self.git.setUp()
        head = self.git.pr_branch(1, "c.txt", "c\n")
        self.fake, name, tip = self.git.build_batch([(1, head)])
        self.git.run_on(self.fake, name, tip, conclusion="failure")
        job = self.fake.add_job(77, "Android")
        self.fake.annotations[job["id"]].append({"annotation_level": "failure", "message": SWIFT})

    def test_one_attempt_reaches_the_existing_ejection_path(self):
        self.git.step(self.fake).run()
        self.assertEqual(self.fake.posted("ejected"), [1])
        _, message = self.git.receipt(self.fake, "ejected")
        self.assertIn("compiler error", message)
        self.assertNotIn("twice", message)
        self.assertFalse(any("rerun-failed-jobs" in path for _, path, _ in self.fake.writes))

    def test_main_failing_the_same_job_still_protects_an_unrelated_pr(self):
        self.fake.main_runs = [{"id": 900, "event": "push", "head_branch": "main", "head_sha": self.git.main,
                                "status": "completed", "conclusion": "failure", "html_url": "main-run"}]
        self.fake.add_job(900, "Android")
        self.git.step(self.fake).run()
        self.git.untouched(self.fake)
        self.assertFalse(any("rerun-failed-jobs" in path for _, path, _ in self.fake.writes))
