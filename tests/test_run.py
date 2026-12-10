"""Tests for scripts/temper_run.py (build BU4-BU8, flow FL7).

Every test works in a throwaway git repo from tests/helpers.py; nothing touches
the real repo, the network or user config.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "scripts"))
sys.path.insert(0, HERE)

import temper_record  # noqa: E402
import temper_run as tr  # noqa: E402
from helpers import temp_git_repo  # noqa: E402

_SAVED_ENV = {}


def setUpModule():
    for k, v in (("GIT_CONFIG_GLOBAL", os.devnull), ("GIT_CONFIG_NOSYSTEM", "1")):
        _SAVED_ENV[k] = os.environ.get(k)
        os.environ[k] = v


def tearDownModule():
    for k, v in _SAVED_ENV.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def g(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True).stdout


def plan_text(tasks):
    out = ["# Plan: fixture", ""]
    for t in tasks:
        out += ["## Task %d: task %d" % (t["id"], t["id"]), "",
                "- **Goal:** do task %d" % t["id"],
                "- **Spec:** [build#BU5]",
                "- **Files:** " + ", ".join("`%s`" % f for f in t["files"]),
                "- **Tests:** it works",
                "- **Acceptance:**",
                "  ```"]
        out += ["  " + c for c in t.get("acceptance", ['python3 -c "pass"'])]
        out += ["  ```",
                "- **Tier:** standard (fixture)",
                "- **Depends:** %s" % (", ".join(map(str, t.get("depends", []))) or "none"), ""]
    out += ["## Decisions made while planning", "", "- **Chain:** fixture", ""]
    return "\n".join(out)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def events(repo, run_id, name=None):
    path = temper_record.live_path(run_id, repo)
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        evs = [json.loads(line) for line in fh if line.strip()]
    return [e for e in evs if name is None or e["ev"] == name]


class Run:
    """A temp repo with .temper/ ignored, a committed plan, and an initialised run."""

    def __init__(self, tasks, lanes=3, gear=3, files=None, **kw):
        self.tasks, self.lanes, self.gear, self.files, self.kw = tasks, lanes, gear, files or {}, kw

    def __enter__(self):
        self.cm = temp_git_repo()
        self.repo = os.path.realpath(self.cm.__enter__())
        write(os.path.join(self.repo, ".gitignore"), ".temper/\n")
        write(os.path.join(self.repo, "docs/plan.md"), plan_text(self.tasks))
        for name, text in self.files.items():
            write(os.path.join(self.repo, name), text)
        g(self.repo, "add", ".gitignore", "docs/plan.md", *self.files)
        g(self.repo, "commit", "-q", "-m", "fixture")
        g(self.repo, "switch", "-q", "-c", "run-branch")
        self.base = g(self.repo, "rev-parse", "HEAD").strip()
        self.run = temper_record.new_run("fixture", cwd=self.repo)
        self.init = tr.init_run(self.repo, self.run, "docs/plan.md", lanes=self.lanes, gear=self.gear, **self.kw)
        return self

    def __exit__(self, *exc):
        wt = os.path.join(self.repo, ".git", "worktrees")
        if os.path.isdir(wt):
            os.chmod(wt, stat.S_IRWXU)
        return self.cm.__exit__(*exc)

    # a scripted worker: edit files in the lane, then the orchestrator commits
    def do(self, task, files, subject=None):
        lane = tr.status(self.repo, self.run)["tasks"][str(task)]
        for name, text in files.items():
            write(os.path.join(lane["path"], name), text)
        return tr.commit_task(self.repo, self.run, task, "feat", subject or "do task %d" % task, list(files))

    def subjects(self):
        return g(self.repo, "log", "--reverse", "--format=%s", "%s..HEAD" % self.base).splitlines()


def simple(n, files=None, depends=(), acceptance=None):
    t = {"id": n, "files": files or ["f%d.txt" % n], "depends": list(depends)}
    if acceptance:
        t["acceptance"] = acceptance
    return t


class CommitTests(unittest.TestCase):
    def test_commit_carries_trailers_and_stages_only_listed_paths(self):
        with Run([simple(1)]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            self.assertNotEqual(lane["path"], r.repo)  # a worktree, not the main checkout
            write(os.path.join(lane["path"], "f1.txt"), "one\n")
            write(os.path.join(lane["path"], "stray.txt"), "not listed\n")
            with self.assertRaises(tr.RunError) as cm:
                tr.commit_task(r.repo, r.run, 1, "feat", "do task 1", ["f1.txt"])
            self.assertIn("stray.txt", str(cm.exception))
            self.assertIn("--path", str(cm.exception))
            self.assertEqual(g(lane["path"], "rev-parse", "HEAD").strip(), lane["base"])  # nothing committed
            for bad in (".", "", ":/", "../x"):
                with self.assertRaises(tr.RunError):
                    tr.commit_task(r.repo, r.run, 1, "feat", "x", [bad])
            os.remove(os.path.join(lane["path"], "stray.txt"))
            res = tr.commit_task(r.repo, r.run, 1, "feat", "do task 1", ["f1.txt"])
            trailers = g(lane["path"], "log", "-1", "--format=%(trailers:only,unfold)")
            self.assertIn("Temper-Run: %s" % r.run, trailers)
            self.assertIn("Temper-Task: 1", trailers)
            self.assertEqual(g(lane["path"], "log", "-1", "--format=%s").strip(), "feat: do task 1 (task 1)")
            self.assertEqual(g(lane["path"], "show", "--name-only", "--format=", "HEAD").split(), ["f1.txt"])
            self.assertEqual(g(lane["path"], "status", "--porcelain"), "")
            self.assertEqual([e["sha"] for e in events(r.repo, r.run, "commit")], [res["sha"]])

    def test_fix_round_and_final_commits(self):
        with Run([simple(1)]) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "a\n"})
            lane = tr.status(r.repo, r.run)["tasks"]["1"]["path"]
            write(os.path.join(lane, "f1.txt"), "b\n")
            tr.commit_task(r.repo, r.run, 1, "fix", "address review", ["f1.txt"], round_=1)
            self.assertEqual(g(lane, "log", "-1", "--format=%s").strip(), "fix: address review (task 1, round 1)")
            write(os.path.join(r.repo, "notes.md"), "doc\n")
            tr.commit_task(r.repo, r.run, "docs", "docs", "sync docs", ["notes.md"],
                           fixes_run="20261201-old-run-abcd")
            trailers = g(r.repo, "log", "-1", "--format=%(trailers:only,unfold)")
            self.assertIn("Temper-Task: docs", trailers)
            self.assertIn("Fixes-Run: 20261201-old-run-abcd", trailers)


class LandingTests(unittest.TestCase):
    def test_two_lanes_land_in_plan_order_as_linear_commits(self):
        with Run([simple(1), simple(2)]) as r:
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [1, 2])
            l1 = tr.start_task(r.repo, r.run, 1)
            l2 = tr.start_task(r.repo, r.run, 2)
            self.assertEqual(l1["base"], l2["base"])  # both from the run tip
            r.do(2, {"f2.txt": "two\n"})
            r.do(1, {"f1.txt": "one\n"})
            tr.finish_task(r.repo, r.run, 2)
            tr.finish_task(r.repo, r.run, 1)
            res = tr.land(r.repo, r.run)["landed"]
            self.assertEqual([x["task"] for x in res], [1, 2])
            self.assertTrue(all(x["landed"] and x["patch_id_match"] for x in res))
            self.assertEqual(r.subjects(), ["feat: do task 1 (task 1)", "feat: do task 2 (task 2)"])
            self.assertEqual(g(r.repo, "log", "--merges", "--format=%H"), "")
            self.assertEqual(g(r.repo, "status", "--porcelain"), "")
            lands = events(r.repo, r.run, "land")
            self.assertEqual([(e["task"], e["patch_id_match"], e["re_review"]) for e in lands],
                             [(1, True, False), (2, True, False)])
            self.assertFalse(os.path.isdir(l1["path"]))  # lanes removed after landing
            self.assertTrue(tr.next_tasks(r.repo, r.run)["done"])

    def test_patch_id_mismatch_reruns_acceptance_and_asks_for_re_review(self):
        shared = "1\n2\n3\n4\n5\n6\n7\n8\n"
        with Run([simple(1), simple(2)], files={"shared.txt": shared}) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.start_task(r.repo, r.run, 2)
            # Files are informational: both workers touch shared.txt, in hunks close enough to change context.
            r.do(1, {"f1.txt": "one\n", "shared.txt": shared.replace("2\n", "2a\n")})
            r.do(2, {"f2.txt": "two\n", "shared.txt": shared.replace("5\n", "5b\n")})
            tr.reviewed(r.repo, r.run, 1, 1, 0)
            tr.reviewed(r.repo, r.run, 2, 1, 0)
            tr.finish_task(r.repo, r.run, 1)
            tr.finish_task(r.repo, r.run, 2)
            before = len(events(r.repo, r.run, "acceptance"))
            res = tr.land(r.repo, r.run)["landed"]
            self.assertTrue(res[0]["patch_id_match"])
            self.assertFalse(res[1]["patch_id_match"])
            self.assertTrue(res[1]["re_review"])
            self.assertTrue(res[1]["acceptance"]["ok"])
            self.assertIn("..", res[1]["review_range"])
            acc = events(r.repo, r.run, "acceptance")
            self.assertEqual(len(acc), before + 1)
            self.assertEqual(acc[-1]["task"], 2)
            land2 = events(r.repo, r.run, "land")[-1]
            self.assertEqual((land2["task"], land2["patch_id_match"], land2["re_review"]), (2, False, True))
            with open(os.path.join(r.repo, "shared.txt")) as fh:
                self.assertEqual(fh.read(), shared.replace("2\n", "2a\n").replace("5\n", "5b\n"))
            self.assertEqual(g(r.repo, "log", "--merges", "--format=%H"), "")

    def test_conflict_at_landing_re_runs_the_task_from_the_tip(self):
        with Run([simple(1), simple(2)], files={"shared.txt": "x\n"}) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.start_task(r.repo, r.run, 2)
            r.do(1, {"shared.txt": "from one\n"})
            r.do(2, {"shared.txt": "from two\n"})
            tr.finish_task(r.repo, r.run, 1)
            tr.finish_task(r.repo, r.run, 2)
            res = tr.land(r.repo, r.run)["landed"]
            self.assertTrue(res[0]["landed"])
            self.assertEqual((res[1]["landed"], res[1]["action"]), (False, "rerun"))
            self.assertEqual(g(r.repo, "status", "--porcelain"), "")
            self.assertEqual(r.subjects(), ["feat: do task 1 (task 1)"])
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [2])
            again = tr.start_task(r.repo, r.run, 2)
            self.assertEqual(again["base"], g(r.repo, "rev-parse", "HEAD").strip())

    def test_overlap_missed_at_scheduling_makes_the_later_lane_wait(self):
        with Run([simple(1), simple(2)], files={"shared.txt": "x\n"}) as r:
            l1 = tr.start_task(r.repo, r.run, 1)
            tr.start_task(r.repo, r.run, 2)
            write(os.path.join(l1["path"], "shared.txt"), "editing\n")  # task 1 still running
            r.do(2, {"shared.txt": "from two\n"})
            tr.finish_task(r.repo, r.run, 2)
            res = tr.land(r.repo, r.run)["landed"]
            self.assertEqual((res[0]["task"], res[0]["landed"], res[0]["waiting_for"]), (2, False, 1))
            self.assertEqual(r.subjects(), [])

    def test_hotspot_task_runs_alone_until_it_lands(self):
        with Run([simple(1, ["dist/app.js"]), simple(2), simple(3)]) as r:
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [1])
            tr.start_task(r.repo, r.run, 1)
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [])
            with self.assertRaises(tr.RunError):
                tr.start_task(r.repo, r.run, 2)
            r.do(1, {"dist/app.js": "x\n"})
            tr.finish_task(r.repo, r.run, 1)
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [])  # finished is not landed
            tr.land(r.repo, r.run)
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [2, 3])


class WorktreeFallbackTests(unittest.TestCase):
    def test_worktree_failure_falls_back_to_serial_with_the_fix(self):
        with Run([simple(1), simple(2)]) as r:
            wt = os.path.join(r.repo, ".git", "worktrees")
            os.makedirs(wt, exist_ok=True)
            os.chmod(wt, stat.S_IRUSR | stat.S_IXUSR)  # read-only, as under the sandbox
            lane = tr.start_task(r.repo, r.run, 1)
            self.assertTrue(lane["serial"])
            self.assertEqual(lane["path"], r.repo)
            self.assertIn("git worktree add", lane["note"])
            self.assertIn("outside", lane["note"])
            self.assertEqual(tr.status(r.repo, r.run)["lanes"], 1)
            rulings = events(r.repo, r.run, "ruling")
            self.assertTrue(any("serial" in e["ruling"] for e in rulings))
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [])  # serial: one at a time
            r.do(1, {"f1.txt": "one\n"})
            self.assertEqual(r.subjects(), ["feat: do task 1 (task 1)"])  # straight onto the run branch
            tr.finish_task(r.repo, r.run, 1)
            res = tr.land(r.repo, r.run)["landed"]
            self.assertTrue(res[0]["landed"] and res[0]["patch_id_match"])
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [2])

    def test_worktree_failure_while_lanes_run_raises_and_names_the_fix(self):
        with Run([simple(1), simple(2)]) as r:
            tr.start_task(r.repo, r.run, 1)
            wt = os.path.join(r.repo, ".git", "worktrees")
            os.chmod(wt, stat.S_IRUSR | stat.S_IXUSR)
            with self.assertRaises(tr.WorktreeUnavailable) as cm:
                tr.start_task(r.repo, r.run, 2)
            self.assertIn("git worktree add", str(cm.exception))
            self.assertIn("serial", str(cm.exception))
            os.chmod(wt, stat.S_IRWXU)
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [])  # waits for task 1 to land

    def test_init_without_worktrees_is_serial(self):
        with Run([simple(1), simple(2)], no_worktrees="preflight: worktrees probe failed") as r:
            self.assertEqual(r.init["lanes"], 1)
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [1])
            self.assertEqual(tr.start_task(r.repo, r.run, 1)["path"], r.repo)


class LimitTests(unittest.TestCase):
    def test_review_cap_makes_an_open_blocker(self):
        with Run([simple(1)]) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            first = tr.reviewed(r.repo, r.run, 1, 1, 1)
            self.assertTrue(first["fix_round"])
            self.assertIsNone(first["blocker"])
            second = tr.reviewed(r.repo, r.run, 1, 2, 1)
            self.assertIn("review cap", second["blocker"])
            self.assertEqual(tr.status(r.repo, r.run)["tasks"]["1"]["status"], "blocked")
            self.assertEqual([e["task"] for e in events(r.repo, r.run, "blocker")], [1])

    def test_review_passing_in_round_two_is_not_a_blocker(self):
        with Run([simple(1)]) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            self.assertIsNone(tr.reviewed(r.repo, r.run, 1, 2, 0)["blocker"])

    def test_acceptance_failing_twice_the_same_way_is_an_open_blocker(self):
        with Run([simple(1, acceptance=["python3 check.py"])]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            check = os.path.join(lane["path"], "check.py")

            def fail_with(msg):
                write(check, "import random, sys\nprint('Ran 1 test in %%.3fs' %% random.random())\n"
                             "print(%r)\nsys.exit(1)\n" % msg)

            fail_with("AssertionError: x")
            a = tr.run_acceptance(r.repo, r.run, 1)
            self.assertFalse(a["ok"])
            self.assertIsNone(a["blocker"])
            fail_with("AssertionError: y")  # a different failure: still converging
            self.assertIsNone(tr.run_acceptance(r.repo, r.run, 1)["blocker"])
            b = tr.run_acceptance(r.repo, r.run, 1)  # same failure again (timing differs)
            self.assertIn("not converging", b["blocker"])
            self.assertEqual(tr.status(r.repo, r.run)["tasks"]["1"]["status"], "blocked")
            acc = events(r.repo, r.run, "acceptance")
            self.assertEqual([e["exit"] for e in acc], [1, 1, 1])
            self.assertNotIn("AssertionError", json.dumps(events(r.repo, r.run)))  # output never recorded

    def test_independent_tasks_continue_and_the_run_stops_before_a_dependent(self):
        with Run([simple(1), simple(2, depends=[1]), simple(3)], lanes=1) as r:
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [1])
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            tr.reviewed(r.repo, r.run, 1, 1, 2)
            tr.reviewed(r.repo, r.run, 1, 2, 2)  # open blocker
            nxt = tr.next_tasks(r.repo, r.run)
            self.assertEqual(nxt["start"], [3])
            self.assertIsNone(nxt["stop"])
            tr.start_task(r.repo, r.run, 3)
            r.do(3, {"f3.txt": "three\n"})
            tr.finish_task(r.repo, r.run, 3)
            self.assertIsNone(tr.next_tasks(r.repo, r.run)["stop"])  # task 3 not landed yet
            tr.land(r.repo, r.run)
            nxt = tr.next_tasks(r.repo, r.run)
            self.assertEqual(nxt["start"], [])
            self.assertFalse(nxt["done"])
            self.assertEqual(nxt["stop"]["task"], 2)
            self.assertIn("task 2 depends on blocked task 1", nxt["stop"]["condition"])
            tr.next_tasks(r.repo, r.run)
            self.assertEqual(len(events(r.repo, r.run, "stop")), 1)  # recorded once

    def test_blocker_with_no_dependents_ends_without_a_stop(self):
        with Run([simple(1), simple(2)], lanes=1) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.block_task(r.repo, r.run, 1, "worker stalled twice")
            tr.start_task(r.repo, r.run, 2)
            r.do(2, {"f2.txt": "two\n"})
            tr.finish_task(r.repo, r.run, 2)
            tr.land(r.repo, r.run)
            nxt = tr.next_tasks(r.repo, r.run)
            self.assertTrue(nxt["done"])
            self.assertIsNone(nxt["stop"])
            self.assertEqual(nxt["blocked"], [1])

    def test_dispatch_gets_one_retry_then_blocks(self):
        with Run([simple(1)]) as r:
            tr.start_task(r.repo, r.run, 1)
            self.assertEqual(tr.dispatch_failed(r.repo, r.run, 1, "timeout")["action"], "retry")
            self.assertEqual(tr.dispatch_failed(r.repo, r.run, 1, "stall")["action"], "blocked")

    def test_reviewer_unavailable_is_a_stop(self):
        with Run([simple(1)]) as r:
            res = tr.reviewer_unavailable(r.repo, r.run, 1)
            self.assertIn("reviewer", res["stop"]["condition"])
            self.assertEqual(len(events(r.repo, r.run, "stop")), 1)


class ResumeTests(unittest.TestCase):
    def test_resume_after_a_crash(self):
        with Run([simple(1), simple(2), simple(3)]) as r:
            for n in (1, 2, 3):
                tr.start_task(r.repo, r.run, n)
            r.do(1, {"f1.txt": "one\n"})
            tr.finish_task(r.repo, r.run, 1)
            tr.land(r.repo, r.run)
            r.do(2, {"f2.txt": "two\n"})
            tr.finish_task(r.repo, r.run, 2)  # committed and done, crash before landing
            lane3 = tr.status(r.repo, r.run)["tasks"]["3"]["path"]
            write(os.path.join(lane3, "f3.txt"), "half done\n")  # crashed worker's edits
            write(os.path.join(r.repo, "README.md"), "stray edit\n")
            # --- crash; a new orchestrator resumes from the record ---
            res = tr.resume(r.repo, r.run)
            self.assertEqual(res["mode"], "warm")
            self.assertEqual(len(res["saved"]), 2)
            for rel in res["saved"]:
                self.assertTrue(rel.startswith(".temper/runs/%s/salvage/" % r.run))
            saved = "".join(open(os.path.join(r.repo, p)).read() for p in res["saved"])
            self.assertIn("half done", saved)
            self.assertIn("stray edit", saved)
            self.assertEqual(g(r.repo, "status", "--porcelain"), "")
            self.assertEqual(g(lane3, "status", "--porcelain"), "")
            self.assertEqual([x["task"] for x in res["relanded"]], [2])
            self.assertEqual(r.subjects(), ["feat: do task 1 (task 1)", "feat: do task 2 (task 2)"])  # 1 not redone
            self.assertEqual(res["resume"], [3])
            nxt = tr.next_tasks(r.repo, r.run)
            self.assertNotIn(1, nxt["start"])
            self.assertNotIn(2, nxt["start"])
            self.assertEqual(nxt["running"], [3])
            ev = events(r.repo, r.run, "resume")
            self.assertEqual(ev[-1]["mode"], "warm")
            # the saved patch applies back cleanly
            lane_patch = [p for p in res["saved"] if "task-3" in p][0]
            g(lane3, "apply", os.path.join(r.repo, lane_patch))
            with open(os.path.join(lane3, "f3.txt")) as fh:
                self.assertEqual(fh.read(), "half done\n")

    def test_resume_after_crash_mid_landing_does_not_land_twice(self):
        with Run([simple(1), simple(2)]) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.start_task(r.repo, r.run, 2)
            r.do(1, {"f1.txt": "one\n"})
            tr.finish_task(r.repo, r.run, 1)
            g(r.repo, "merge", "-q", "--ff-only", "temper/%s/task-1" % r.run)  # landed; state never saved
            res = tr.resume(r.repo, r.run)
            self.assertEqual([(x["task"], x["patch_id_match"]) for x in res["relanded"]], [(1, True)])
            self.assertEqual(tr.status(r.repo, r.run)["tasks"]["1"]["status"], "landed")
            self.assertEqual(r.subjects(), ["feat: do task 1 (task 1)"])  # landed once

    def test_unlanded_lane_no_longer_valid_is_replanned(self):
        with Run([simple(1), simple(2)]) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.start_task(r.repo, r.run, 2)
            r.do(2, {"f2.txt": "two\n"})
            tr.finish_task(r.repo, r.run, 2)
            # a plan amendment: task 2 now depends on task 1, which has not landed
            write(os.path.join(r.repo, "docs/plan.md"), plan_text([simple(1), simple(2, depends=[1])]))
            g(r.repo, "commit", "-q", "-am", "amend plan")
            res = tr.resume(r.repo, r.run)
            self.assertEqual(res["replan"], [2])
            self.assertEqual(res["relanded"], [])
            self.assertEqual(tr.next_tasks(r.repo, r.run)["replan"], [2])


class SpeedupTests(unittest.TestCase):
    def _past(self, repo, name, start, gear, sp, lanes=3):
        d = os.path.join(repo, ".temper", "runs", name)
        os.makedirs(d)
        write(os.path.join(d, "start"), "%.3f\n" % start)
        write(os.path.join(d, "run.jsonl"),
              json.dumps({"k": "run", "v": 1, "run": name, "gear": gear, "speedup": sp, "lanes": lanes}) + "\n")

    def _two_lane_run(self, r):
        """Two lanes in parallel, but landing late: speedup (5 + 5) / 10 = 1.0."""
        tr.start_task(r.repo, r.run, 1, now=100)
        tr.start_task(r.repo, r.run, 2, now=100)
        r.do(1, {"f1.txt": "one\n"})
        r.do(2, {"f2.txt": "two\n"})
        tr.finish_task(r.repo, r.run, 1, now=105)
        tr.finish_task(r.repo, r.run, 2, now=105)
        tr.land(r.repo, r.run, now=110)

    def _serial_run(self, r):
        for n in (1, 2):
            tr.start_task(r.repo, r.run, n, now=100 + n)
            r.do(n, {"f%d.txt" % n: "x\n"})
            tr.finish_task(r.repo, r.run, n, now=101 + n)
            tr.land(r.repo, r.run, now=101 + n)

    def test_speedup_is_sum_of_lane_durations_over_build_wall(self):
        with Run([simple(1), simple(2)]) as r:
            tr.start_task(r.repo, r.run, 1, now=100)
            tr.start_task(r.repo, r.run, 2, now=100)
            r.do(1, {"f1.txt": "one\n"})
            r.do(2, {"f2.txt": "two\n"})
            tr.finish_task(r.repo, r.run, 1, now=110)
            tr.finish_task(r.repo, r.run, 2, now=110)
            tr.land(r.repo, r.run, now=110)
            res = tr.end_run(r.repo, r.run, "pr-opened")
            self.assertEqual((res["speedup"], res["lanes_used"]), (2.0, 2))
            self.assertEqual(events(r.repo, r.run, "run.end")[-1]["speedup"], 2.0)
            self.assertEqual(events(r.repo, r.run, "plan")[-1]["lanes"], 2)  # lanes actually used

    def test_median_below_threshold_sets_lanes_to_one_with_a_ruling(self):
        with Run([simple(1), simple(2)]) as r:
            # 9 earlier gear-3 runs (5 below 1.15, 4 above) + this run (1.0): 6 below, 4 above
            for i in range(9):
                self._past(r.repo, "20261101-past-%04x" % i, 1000 + i, 3, 1.0 if i < 5 else 2.0)
            self._two_lane_run(r)
            res = tr.end_run(r.repo, r.run, "pr-opened")
            self.assertEqual(res["speedup"], 1.0)
            self.assertIsNotNone(res["lanes_ruling"])
            self.assertEqual(tr.lane_setting(r.repo)["lanes"], 1)
            self.assertTrue(tr.lane_setting(r.repo)["announce"])
            self.assertTrue(any(e["ruling"].startswith("lanes: 1") for e in events(r.repo, r.run, "ruling")))
            # the next run starts with lanes = 1, records a ruling, and says so
            nxt = temper_record.new_run("next", cwd=r.repo)
            init = tr.init_run(r.repo, nxt, "docs/plan.md", lanes=3)
            self.assertEqual(init["lanes"], 1)
            self.assertIn("lanes-on", init["note"])
            self.assertTrue(any("automatic" in e["ruling"] for e in events(r.repo, nxt, "ruling")))
            self.assertFalse(tr.lanes_announced(r.repo)["announce"])  # consumed once the PR said it
            self.assertFalse(tr.lane_setting(r.repo)["announce"])
            tr.lanes_on(r.repo)
            self.assertNotEqual(tr.lane_setting(r.repo).get("lanes"), 1)

    def test_non_gear_3_runs_are_ignored(self):
        with Run([simple(1), simple(2)]) as r:
            # 9 gear-3 runs: 4 below, 5 above; with this run (1.0): 5 and 5, median 1.5
            for i in range(9):
                self._past(r.repo, "20261101-past-%04x" % i, 1000 + i, 3, 1.0 if i < 4 else 2.0)
            for i in range(6):  # recent slow runs at other gears must not count
                self._past(r.repo, "20261102-gear-%04x" % i, 2000 + i, 1 + i % 2, 0.5)
            self._two_lane_run(r)
            res = tr.end_run(r.repo, r.run, "pr-opened")
            self.assertIsNone(res["lanes_ruling"])
            self.assertEqual(tr.lane_setting(r.repo), {})

    def test_serial_past_runs_are_ignored(self):
        with Run([simple(1), simple(2)]) as r:
            for i in range(9):
                self._past(r.repo, "20261101-past-%04x" % i, 1000 + i, 3, 1.0 if i < 4 else 2.0)
            for i in range(5):  # recent gear-3 runs that used one lane (or fell back to serial)
                self._past(r.repo, "20261102-serial-%04x" % i, 2000 + i, 3, 0.9, lanes=1)
            self._two_lane_run(r)
            self.assertIsNone(tr.end_run(r.repo, r.run, "pr-opened")["lanes_ruling"])

    def test_runs_before_lanes_on_are_ignored(self):
        with Run([simple(1), simple(2)]) as r:
            for i in range(9):
                self._past(r.repo, "20261101-past-%04x" % i, 1000 + i, 3, 1.0)
            tr.lanes_on(r.repo, now=5000)
            self._two_lane_run(r)
            self.assertIsNone(tr.end_run(r.repo, r.run, "pr-opened")["lanes_ruling"])

    def test_this_run_falling_back_to_serial_is_ignored(self):
        with Run([simple(1), simple(2)], no_worktrees="worktrees probe failed") as r:
            for i in range(9):
                self._past(r.repo, "20261101-past-%04x" % i, 1000 + i, 3, 1.0)
            self._serial_run(r)
            res = tr.end_run(r.repo, r.run, "pr-opened")
            self.assertEqual(res["lanes_used"], 1)
            self.assertIsNone(res["lanes_ruling"])
            self.assertEqual(events(r.repo, r.run, "plan")[-1]["lanes"], 1)

    def test_this_run_using_one_lane_is_ignored(self):
        with Run([simple(1), simple(2, depends=[1])]) as r:
            for i in range(9):
                self._past(r.repo, "20261101-past-%04x" % i, 1000 + i, 3, 1.0)
            self._serial_run(r)
            res = tr.end_run(r.repo, r.run, "pr-opened")
            self.assertEqual(res["lanes_used"], 1)
            self.assertIsNone(res["lanes_ruling"])

    def test_fewer_than_ten_runs_never_trigger(self):
        with Run([simple(1), simple(2)]) as r:
            for i in range(5):
                self._past(r.repo, "20261101-past-%04x" % i, 1000 + i, 3, 1.0)
            self._two_lane_run(r)
            self.assertIsNone(tr.end_run(r.repo, r.run, "pr-opened")["lanes_ruling"])


class InitTests(unittest.TestCase):
    def test_init_refuses_a_dirty_tree_and_a_missing_ignore_rule(self):
        with temp_git_repo() as repo:
            write(os.path.join(repo, "docs/plan.md"), plan_text([simple(1)]))
            g(repo, "add", "docs/plan.md")
            g(repo, "commit", "-q", "-m", "plan")
            g(repo, "switch", "-q", "-c", "run-branch")
            run = temper_record.new_run("x", cwd=repo)
            with self.assertRaises(tr.RunError) as cm:
                tr.init_run(repo, run, "docs/plan.md")
            self.assertIn(".gitignore", str(cm.exception))
            write(os.path.join(repo, ".gitignore"), ".temper/\n")
            with self.assertRaises(tr.RunError) as cm:
                tr.init_run(repo, run, "docs/plan.md")
            self.assertIn("not clean", str(cm.exception))

    def test_cli_next_prints_json(self):
        with Run([simple(1), simple(2)]) as r:
            script = os.path.join(os.path.dirname(HERE), "scripts", "temper_run.py")
            out = subprocess.run([sys.executable, script, "--repo", r.repo, "next", r.run],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(out.stdout)["start"], [1, 2])
            bad = subprocess.run([sys.executable, script, "--repo", r.repo, "start", r.run, "9"],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(bad.returncode, 2)
            self.assertIn("plan", bad.stderr)


class GearOneInitTests(unittest.TestCase):
    """Gears 1 and 2 run from an ignored one-task plan; gear 1 may name no spec section (FL2)."""

    def test_gear_one_plan_needs_no_spec_section_and_status_shows_the_base(self):
        with temp_git_repo() as repo:
            repo = os.path.realpath(repo)
            write(os.path.join(repo, ".gitignore"), ".temper/\n")
            g(repo, "add", ".gitignore")
            g(repo, "commit", "-q", "-m", "ignore")
            g(repo, "switch", "-q", "-c", "run-branch")
            base = g(repo, "rev-parse", "HEAD").strip()
            plan = plan_text([simple(1)]).replace("- **Spec:** [build#BU5]", "- **Spec:** none (gear 1)")
            run = temper_record.new_run("typo", cwd=repo)
            path = ".temper/plan-%s.md" % run
            write(os.path.join(repo, path), plan)
            with self.assertRaises(tr.RunError) as cm:
                tr.init_run(repo, run, path, lanes=1, gear=3)
            self.assertIn("Spec has no", str(cm.exception))
            res = tr.init_run(repo, run, path, lanes=1, gear=1)
            self.assertEqual(res["base"], base)
            st = tr.status(repo, run)
            self.assertEqual((st["base"], st["plan"], st["gear"]), (base, path, 1))


def lane_of(r, n):
    return tr.status(r.repo, r.run)["tasks"][str(n)]


class CheckoutTests(unittest.TestCase):
    def _repo(self, repo):
        write(os.path.join(repo, ".gitignore"), ".temper/\n")
        write(os.path.join(repo, "docs/plan.md"), plan_text([simple(1)]))
        g(repo, "add", ".gitignore", "docs/plan.md")
        g(repo, "commit", "-q", "-m", "plan")

    def test_init_from_a_linked_worktree_keeps_records_at_the_main_root(self):
        with temp_git_repo() as repo:
            repo = os.path.realpath(repo)
            self._repo(repo)
            main_branch = g(repo, "symbolic-ref", "--short", "HEAD").strip()
            main_head = g(repo, "rev-parse", "HEAD").strip()
            outer = tempfile.mkdtemp(prefix="temper-wt-")
            try:
                wt = os.path.join(os.path.realpath(outer), "run")
                g(repo, "worktree", "add", "-q", "-b", "temper/x", wt)
                run = temper_record.new_run("x", cwd=wt)
                init = tr.init_run(wt, run, "docs/plan.md")
                self.assertEqual((init["checkout"], init["branch"]), (wt, "temper/x"))
                self.assertTrue(os.path.isfile(os.path.join(repo, ".temper", "runs", run, "state.json")))
                lane = tr.start_task(wt, run, 1)
                self.assertTrue(lane["path"].startswith(os.path.join(repo, ".temper", "lanes")))
                write(os.path.join(lane["path"], "f1.txt"), "one\n")
                tr.commit_task(wt, run, 1, "feat", "do task 1", ["f1.txt"])
                tr.finish_task(wt, run, 1)
                tr.land(wt, run)
                self.assertEqual(g(wt, "log", "-1", "--format=%s").strip(), "feat: do task 1 (task 1)")
                self.assertEqual(g(repo, "rev-parse", "HEAD").strip(), main_head)  # main checkout untouched
                self.assertEqual(g(repo, "symbolic-ref", "--short", "HEAD").strip(), main_branch)
            finally:
                shutil.rmtree(outer, ignore_errors=True)

    def test_init_refuses_the_default_branch(self):
        with temp_git_repo() as repo:
            self._repo(repo)
            run = temper_record.new_run("x", cwd=repo)
            with self.assertRaises(tr.RunError) as cm:
                tr.init_run(repo, run, "docs/plan.md")
            self.assertIn("default branch", str(cm.exception))
            self.assertIn("git worktree add", str(cm.exception))
            # origin/HEAD decides when it exists
            g(repo, "update-ref", "refs/remotes/origin/trunk", "HEAD")
            g(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
            g(repo, "switch", "-q", "-c", "trunk")
            with self.assertRaises(tr.RunError):
                tr.init_run(repo, run, "docs/plan.md")
            g(repo, "switch", "-q", "-c", "main")
            self.assertEqual(tr.init_run(repo, run, "docs/plan.md")["branch"], "main")

    def test_init_refuses_a_run_branch_that_collides_with_its_lane_branches(self):
        with temp_git_repo() as repo:
            self._repo(repo)
            run = temper_record.new_run("x", cwd=repo)
            for bad in ("temper/%s" % run, "temper", "temper/%s/task-1" % run):
                g(repo, "switch", "-q", "-c", bad)
                with self.assertRaises(tr.RunError) as cm:
                    tr.init_run(repo, run, "docs/plan.md")
                self.assertIn("collides", str(cm.exception))
                self.assertIn("temper/pr-%s" % run, str(cm.exception))
                self.assertIn("git branch -m", str(cm.exception))
                g(repo, "switch", "-q", "--detach")
                g(repo, "branch", "-q", "-D", bad)
            # the prompt's name (SKILL.md 1.5): temper/pr-<run id>; its lanes start in worktrees
            g(repo, "switch", "-q", "-c", "temper/pr-%s" % run)
            self.assertEqual(tr.init_run(repo, run, "docs/plan.md")["branch"], "temper/pr-%s" % run)
            lane = tr.start_task(repo, run, 1)
            self.assertFalse(lane["serial"])
            self.assertEqual(lane["branch"], "temper/%s/task-1" % run)

    def test_nothing_runs_on_a_branch_that_is_not_the_run_branch(self):
        with Run([simple(1)]) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            tr.finish_task(r.repo, r.run, 1)
            g(r.repo, "switch", "-q", "-c", "other")
            write(os.path.join(r.repo, "mine.txt"), "user's work\n")
            other_head = g(r.repo, "rev-parse", "HEAD").strip()
            for call in (lambda: tr.land(r.repo, r.run), lambda: tr.resume(r.repo, r.run),
                         lambda: tr.commit_task(r.repo, r.run, "final", "chore", "x", ["mine.txt"])):
                with self.assertRaises(tr.RunError) as cm:
                    call()
                self.assertIn("git switch run-branch", str(cm.exception))
            self.assertTrue(os.path.exists(os.path.join(r.repo, "mine.txt")))
            self.assertEqual(g(r.repo, "rev-parse", "HEAD").strip(), other_head)

    def test_resume_never_aborts_an_operation_on_another_branch(self):
        with Run([simple(1)]) as r:
            g(r.repo, "switch", "-q", "-c", "side")
            write(os.path.join(r.repo, "README.md"), "side\n")
            g(r.repo, "commit", "-q", "-am", "side")
            pick = g(r.repo, "rev-parse", "HEAD").strip()
            g(r.repo, "switch", "-q", "-c", "other", r.base)
            write(os.path.join(r.repo, "README.md"), "other\n")
            g(r.repo, "commit", "-q", "-am", "other")
            subprocess.run(["git", "cherry-pick", pick], cwd=r.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            cph = os.path.join(r.repo, ".git", "CHERRY_PICK_HEAD")
            self.assertTrue(os.path.exists(cph))
            with self.assertRaises(tr.RunError):
                tr.resume(r.repo, r.run)
            self.assertTrue(os.path.exists(cph))  # the user's cherry-pick is left alone


class FixRoundTests(unittest.TestCase):
    def test_salvage_is_byte_exact_for_crlf_and_latin1(self):
        with Run([simple(1)], files={"crlf.txt": "a\r\nb\r\n"}) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            crlf, latin = b"a\r\nB\r\nc\r\n", b"caf\xe9 cr\xe8me\n"
            with open(os.path.join(lane["path"], "crlf.txt"), "wb") as fh:
                fh.write(crlf)
            with open(os.path.join(lane["path"], "latin.txt"), "wb") as fh:
                fh.write(latin)
            res = tr.resume(r.repo, r.run)
            self.assertEqual(len(res["saved"]), 1)
            self.assertEqual(g(lane["path"], "status", "--porcelain"), "")
            g(lane["path"], "apply", os.path.join(r.repo, res["saved"][0]))
            for name, want in (("crlf.txt", crlf), ("latin.txt", latin)):
                with open(os.path.join(lane["path"], name), "rb") as fh:
                    self.assertEqual(fh.read(), want)

    def test_alternating_failures_still_count_as_not_converging(self):
        with Run([simple(1, acceptance=["python3 check.py"])]) as r:
            lane = tr.start_task(r.repo, r.run, 1)

            def fail_with(msg):
                write(os.path.join(lane["path"], "check.py"), "import sys\nprint(%r)\nsys.exit(1)\n" % msg)

            for msg in ("A", "B"):
                fail_with(msg)
                self.assertIsNone(tr.run_acceptance(r.repo, r.run, 1)["blocker"])
            fail_with("A")
            self.assertIn("not converging", tr.run_acceptance(r.repo, r.run, 1)["blocker"])

    def test_acceptance_runs_outside_the_state_lock(self):
        with Run([simple(1, acceptance=["python3 wait.py"]), simple(2)]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            started, go = os.path.join(r.repo, ".temper", "started"), os.path.join(r.repo, ".temper", "go")
            write(os.path.join(lane["path"], "wait.py"),
                  "import os, sys, time\nopen(%r, 'w').close()\nend = time.time() + 15\n"
                  "while not os.path.exists(%r) and time.time() < end:\n    time.sleep(0.05)\n"
                  "sys.exit(0 if os.path.exists(%r) else 1)\n" % (started, go, go))
            out = {}
            th = threading.Thread(target=lambda: out.update(tr.run_acceptance(r.repo, r.run, 1)))
            th.start()
            try:
                end = time.time() + 10
                while not os.path.exists(started) and time.time() < end:
                    time.sleep(0.05)
                t0 = time.time()
                tr.start_task(r.repo, r.run, 2)  # needs the lock while task 1's acceptance runs
                self.assertLess(time.time() - t0, 5)
            finally:
                write(go, "")
                th.join(30)
            self.assertTrue(out["ok"])

    def test_land_re_run_after_a_mid_loop_error(self):
        with Run([simple(1), simple(2)]) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.start_task(r.repo, r.run, 2)
            r.do(1, {"f1.txt": "one\n"})
            r.do(2, {"f2.txt": "two\n"})
            tr.finish_task(r.repo, r.run, 1)
            tr.finish_task(r.repo, r.run, 2)
            real, calls = tr._patch_id, []

            def flaky(*a):
                calls.append(a)
                if len(calls) == 1:
                    raise tr.RunError("simulated failure after the first lane merged")
                return real(*a)

            with mock.patch.object(tr, "_patch_id", flaky):
                with self.assertRaises(tr.RunError):
                    tr.land(r.repo, r.run)
            res = tr.land(r.repo, r.run)["landed"]
            self.assertEqual([(x["task"], x["landed"], x["patch_id_match"]) for x in res],
                             [(1, True, True), (2, True, True)])
            self.assertEqual(r.subjects(), ["feat: do task 1 (task 1)", "feat: do task 2 (task 2)"])

    def test_resume_undoes_a_partial_landing(self):
        with Run([simple(1)], files={"shared.txt": "x\n"}) as r:
            tr.start_task(r.repo, r.run, 1)
            c1 = r.do(1, {"f1.txt": "one\n"})["sha"]
            c2 = r.do(1, {"shared.txt": "lane\n"}, "second part")["sha"]
            tr.finish_task(r.repo, r.run, 1)
            write(os.path.join(r.repo, "shared.txt"), "main\n")
            g(r.repo, "commit", "-q", "-am", "unrelated change on the run branch")
            subprocess.run(["git", "cherry-pick", c1, c2], cwd=r.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            os.remove(os.path.join(r.repo, ".git", "CHERRY_PICK_HEAD"))  # crash: sequencer left behind
            g(r.repo, "reset", "-q", "--hard")
            self.assertTrue(os.path.isdir(os.path.join(r.repo, ".git", "sequencer")))
            self.assertIn("(task 1)", " ".join(r.subjects()))
            tr.resume(r.repo, r.run)
            self.assertFalse(os.path.isdir(os.path.join(r.repo, ".git", "sequencer")))
            self.assertNotIn("(task 1)", " ".join(r.subjects()))  # partial landing undone
            self.assertNotEqual(lane_of(r, 1)["status"], "landed")  # never landed on a trailer match

    def test_reopened_task_holds_dependents_until_accepted_again(self):
        shared = "1\n2\n3\n4\n5\n6\n7\n8\n"
        with Run([simple(1), simple(2), simple(3, depends=[2])], files={"shared.txt": shared}) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.start_task(r.repo, r.run, 2)
            r.do(1, {"shared.txt": shared.replace("2\n", "2a\n")})
            r.do(2, {"shared.txt": shared.replace("5\n", "5b\n")})
            tr.finish_task(r.repo, r.run, 1)
            tr.finish_task(r.repo, r.run, 2)
            res = tr.land(r.repo, r.run)["landed"]
            self.assertTrue(res[1]["reopened"])
            self.assertTrue(res[1]["acceptance"]["ok"])
            self.assertEqual(lane_of(r, 2)["status"], "reopened")
            nxt = tr.next_tasks(r.repo, r.run)
            self.assertEqual((nxt["start"], nxt["reopened"], nxt["stop"]), ([], [2], None))
            write(os.path.join(r.repo, "f2.txt"), "fix\n")  # the fix happens on the run branch
            tr.commit_task(r.repo, r.run, 2, "fix", "re-review fix", ["f2.txt"], round_=1)
            self.assertEqual(r.subjects()[-1], "fix: re-review fix (task 2, round 1)")
            self.assertEqual(tr.reviewed(r.repo, r.run, 2, 1, 0)["status"], "reopened")  # acceptance first
            self.assertTrue(tr.run_acceptance(r.repo, r.run, 2)["ok"])
            self.assertEqual(tr.reviewed(r.repo, r.run, 2, 1, 0)["status"], "landed")
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [3])

    def test_rebase_conflict_rerun_keeps_limits_and_overlap_returns_rebase(self):
        with Run([simple(1), simple(2), simple(3)], files={"shared.txt": "x\n"}) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.start_task(r.repo, r.run, 2)
            l3 = tr.start_task(r.repo, r.run, 3)
            r.do(1, {"shared.txt": "from one\n"})
            r.do(2, {"shared.txt": "from two\n"})
            write(os.path.join(l3["path"], "shared.txt"), "three, in progress\n")
            tr.reviewed(r.repo, r.run, 2, 1, 1)
            tr.dispatch_failed(r.repo, r.run, 2)
            tr.finish_task(r.repo, r.run, 1)
            tr.finish_task(r.repo, r.run, 2)
            res = tr.land(r.repo, r.run)["landed"]
            self.assertEqual([x["task"] for x in res[0]["rebase"]], [3])
            self.assertEqual(res[0]["rebase"][0]["action"], "rebase")
            self.assertEqual((res[1]["task"], res[1]["action"]), (2, "rerun"))
            st = lane_of(r, 2)
            self.assertEqual((st["status"], st["attempt"], st["rounds"], st["dispatch_failures"]),
                             ("pending", 2, 1, 1))

    def test_serial_blocker_names_its_commits_and_holds_dependents(self):
        with Run([simple(1), simple(2, depends=[1]), simple(3)], no_worktrees="no worktrees") as r:
            tr.start_task(r.repo, r.run, 1)
            sha = r.do(1, {"f1.txt": "one\n"})["sha"]
            res = tr.reviewed(r.repo, r.run, 1, 2, 1)
            self.assertIn(sha[:7], res["blocker"])
            self.assertIn("build on top", res["blocker"])
            self.assertIn(sha[:7], events(r.repo, r.run, "blocker")[-1]["summary"])
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [3])

    def _hook(self, repo, body):
        path = os.path.join(repo, ".git", "hooks", "pre-commit")
        write(path, "#!/bin/sh\n" + body)
        os.chmod(path, 0o755)

    def test_hook_that_rewrites_files_is_named_and_the_commit_recorded(self):
        with Run([simple(1)]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            self._hook(r.repo, "echo hooked >> f1.txt\n")
            write(os.path.join(lane["path"], "f1.txt"), "one\n")
            with self.assertRaises(tr.RunError) as cm:
                tr.commit_task(r.repo, r.run, 1, "feat", "do task 1", ["f1.txt"])
            self.assertIn("pre-commit", str(cm.exception))
            head = g(lane["path"], "rev-parse", "HEAD").strip()
            self.assertNotEqual(head, lane["base"])
            self.assertEqual([e["sha"] for e in events(r.repo, r.run, "commit")], [head])

    def test_failed_hook_leaves_the_index_as_it_was(self):
        with Run([simple(1)]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            self._hook(r.repo, "exit 1\n")
            write(os.path.join(lane["path"], "f1.txt"), "one\n")
            with self.assertRaises(tr.RunError) as cm:
                tr.commit_task(r.repo, r.run, 1, "feat", "do task 1", ["f1.txt"])
            self.assertIn("pre-commit", str(cm.exception))
            self.assertEqual(g(lane["path"], "diff", "--cached", "--name-only"), "")
            self.assertEqual(g(lane["path"], "rev-parse", "HEAD").strip(), lane["base"])
            self.assertEqual(events(r.repo, r.run, "commit"), [])

    def test_retry_is_recorded(self):
        with Run([simple(1)]) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.dispatch_failed(r.repo, r.run, 1, "stall")
            ev = events(r.repo, r.run, "dispatch")[-1]
            self.assertEqual((ev["task"], ev["attempt"]), (1, 1))
            self.assertIn("stall", ev["outcome"])

    def test_restart_saves_uncommitted_edits(self):
        with Run([simple(1)]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            write(os.path.join(lane["path"], "f1.txt"), "half done\n")
            res = tr.restart_task(r.repo, r.run, 1)
            with open(os.path.join(r.repo, res["saved"])) as fh:
                self.assertIn("half done", fh.read())
            self.assertFalse(os.path.isdir(lane["path"]))
            self.assertEqual(tr.start_task(r.repo, r.run, 1)["branch"], "temper/%s/task-1.2" % r.run)

    def test_resume_removes_orphan_lanes(self):
        with Run([simple(1)]) as r:
            path = os.path.join(r.repo, ".temper", "lanes", r.run, "task-1")
            branch = "temper/%s/task-1" % r.run
            g(r.repo, "worktree", "add", "-q", "-b", branch, path, "HEAD")  # crash before state was saved
            res = tr.resume(r.repo, r.run)
            self.assertIn(os.path.realpath(path), res["orphans_removed"])
            self.assertIn(branch, res["orphans_removed"])
            self.assertFalse(os.path.isdir(path))
            self.assertEqual(tr.start_task(r.repo, r.run, 1)["branch"], branch)

    def test_hold_stops_starts_and_landing(self):
        with Run([simple(1), simple(2), simple(3)]) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.start_task(r.repo, r.run, 2)
            r.do(1, {"f1.txt": "one\n"})
            r.do(2, {"f2.txt": "two\n"})
            tr.finish_task(r.repo, r.run, 1)
            tr.hold(r.repo, r.run)
            self.assertEqual(events(r.repo, r.run, "redirect")[-1]["classification"], "spec change")
            nxt = tr.next_tasks(r.repo, r.run)
            self.assertEqual((nxt["start"], nxt["hold"], nxt["stop"]), ([], True, None))
            tr.finish_task(r.repo, r.run, 2)  # running lanes may finish
            self.assertEqual(tr.land(r.repo, r.run)["landed"], [])
            tr.release(r.repo, r.run)
            tr.hold(r.repo, r.run, tasks=[1])
            res = tr.land(r.repo, r.run)["landed"]
            self.assertEqual([x["task"] for x in res], [2])  # held lane 1 skipped
            self.assertEqual(lane_of(r, 1)["status"], "finished")

    def test_missing_lane_dir_names_the_path(self):
        with Run([simple(1)]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            shutil.rmtree(lane["path"])
            with self.assertRaises(tr.RunError) as cm:
                tr.run_acceptance(r.repo, r.run, 1)
            self.assertIn(lane["path"], str(cm.exception))
            self.assertNotIn("not installed", str(cm.exception))


class FixRound2Tests(unittest.TestCase):
    def test_commit_during_acceptance_discards_the_stale_result(self):
        with Run([simple(1, acceptance=["python3 wait.py"])]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            started, go = os.path.join(r.repo, ".temper", "started"), os.path.join(r.repo, ".temper", "go")
            write(os.path.join(lane["path"], "wait.py"),
                  "import os, time\nopen(%r, 'w').close()\nend = time.time() + 15\n"
                  "while not os.path.exists(%r) and time.time() < end:\n    time.sleep(0.05)\n" % (started, go))
            g(lane["path"], "add", "wait.py")
            g(lane["path"], "commit", "-q", "-m", "fixture: acceptance helper")  # stands in for a prior task commit
            out = {}
            th = threading.Thread(target=lambda: out.update(tr.run_acceptance(r.repo, r.run, 1)))
            th.start()
            try:
                end = time.time() + 10
                while not os.path.exists(started) and time.time() < end:
                    time.sleep(0.05)
                r.do(1, {"f1.txt": "changed while acceptance ran\n"})
            finally:
                write(go, "")
                th.join(30)
            self.assertTrue(out["discarded"])
            self.assertFalse(out["ok"])
            self.assertEqual(events(r.repo, r.run, "acceptance"), [])
            st = tr._load(r.repo, r.run)
            self.assertIsNone(st["tasks"]["1"]["acc_ok"])

    def test_salvage_that_does_not_verify_leaves_the_tree_alone(self):
        with Run([simple(1)]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            write(os.path.join(lane["path"], "f1.txt"), "precious\n")
            real = tr._git

            def broken_apply(cwd, *args, **kw):
                if args and args[0] == "apply":
                    return subprocess.CompletedProcess(args, 1, b"", b"patch does not apply")
                return real(cwd, *args, **kw)

            with mock.patch.object(tr, "_git", broken_apply):
                with self.assertRaises(tr.RunError) as cm:
                    tr.resume(r.repo, r.run)
            self.assertIn("does not apply", str(cm.exception))
            with open(os.path.join(lane["path"], "f1.txt")) as fh:
                self.assertEqual(fh.read(), "precious\n")

    def test_run_level_hold_stops_landing(self):
        with Run([simple(1)]) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            tr.finish_task(r.repo, r.run, 1)
            tr.hold(r.repo, r.run)
            tr.release(r.repo, r.run, tasks=[1])  # lane flag cleared, run still held
            self.assertEqual(tr.land(r.repo, r.run)["landed"], [])
            self.assertEqual(r.subjects(), [])

    def test_finish_refuses_a_dirty_lane(self):
        with Run([simple(1)]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            write(os.path.join(lane["path"], "f1.txt"), "more\n")
            with self.assertRaises(tr.RunError) as cm:
                tr.finish_task(r.repo, r.run, 1)
            self.assertIn("uncommitted", str(cm.exception))
            self.assertEqual(lane_of(r, 1)["status"], "running")

    def test_non_conflict_rebase_failure_stops_and_keeps_the_work(self):
        with Run([simple(1), simple(2)], files={"other.txt": "o\n"}) as r:
            tr.start_task(r.repo, r.run, 1)
            l2 = tr.start_task(r.repo, r.run, 2)
            r.do(1, {"f1.txt": "one\n"})
            c2 = r.do(2, {"f2.txt": "two\n"})["sha"]
            tr.finish_task(r.repo, r.run, 1)
            tr.finish_task(r.repo, r.run, 2)
            write(os.path.join(l2["path"], "other.txt"), "stray edit after finish\n")  # dirty: rebase refuses
            with self.assertRaises(tr.RunError) as cm:
                tr.land(r.repo, r.run)
            self.assertIn("not because of a conflict", str(cm.exception))
            self.assertIn("saved", str(cm.exception))
            st = lane_of(r, 2)
            self.assertEqual((st["status"], st["attempt"]), ("finished", 1))  # not treated as a conflict
            self.assertEqual(g(r.repo, "rev-parse", st["branch"]).strip(), c2)
            self.assertEqual(g(l2["path"], "status", "--porcelain"), "")
            res = tr.land(r.repo, r.run)["landed"]  # once fixed, it lands
            self.assertEqual([(x["task"], x["landed"]) for x in res], [(2, True)])

    def test_restart_of_a_blocked_lane_keeps_its_commits_and_limits(self):
        with Run([simple(1)]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            sha = r.do(1, {"f1.txt": "one\n"})["sha"]
            tr.reviewed(r.repo, r.run, 1, 1, 1)
            write(os.path.join(lane["path"], "f1.txt"), "unfinished fix\n")
            tr.block_task(r.repo, r.run, 1, "stuck")
            res = tr.restart_task(r.repo, r.run, 1)
            self.assertTrue(res["saved"])
            self.assertEqual(res["kept_branch"], "temper/%s/task-1-attempt-1" % r.run)
            self.assertEqual(g(r.repo, "rev-parse", res["kept_branch"]).strip(), sha)
            self.assertIn(sha[:7], events(r.repo, r.run, "ruling")[-1]["summary"])
            st = lane_of(r, 1)
            self.assertEqual((st["status"], st["attempt"], st["rounds"]), ("pending", 2, 1))
            # a fresh orphan sweep leaves the kept attempt alone
            tr.resume(r.repo, r.run)
            self.assertEqual(g(r.repo, "rev-parse", res["kept_branch"]).strip(), sha)

    def test_restart_resets_limits_only_with_a_ruling(self):
        with Run([simple(1)]) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.dispatch_failed(r.repo, r.run, 1)
            with self.assertRaises(tr.RunError) as cm:
                tr.restart_task(r.repo, r.run, 1, reset_limits=True)
            self.assertIn("--ruling", str(cm.exception))
            res = tr.restart_task(r.repo, r.run, 1, reset_limits=True, ruling="user: try again from scratch")
            self.assertTrue(res["limits_reset"])
            self.assertEqual(lane_of(r, 1)["dispatch_failures"], 0)
            self.assertEqual(events(r.repo, r.run, "ruling")[-1]["summary"], "user: try again from scratch")

    def test_land_waits_while_a_clean_task_is_reopened(self):
        shared = "1\n2\n3\n4\n5\n6\n7\n8\n"
        with Run([simple(1), simple(2), simple(3)], files={"shared.txt": shared}) as r:
            for n in (1, 2, 3):
                tr.start_task(r.repo, r.run, n)
            r.do(1, {"shared.txt": shared.replace("2\n", "2a\n")})
            r.do(2, {"shared.txt": shared.replace("5\n", "5b\n")})
            r.do(3, {"f3.txt": "three\n"})
            for n in (1, 2, 3):
                tr.finish_task(r.repo, r.run, n)
            res = tr.land(r.repo, r.run)["landed"]
            self.assertEqual([(x["task"], x["landed"]) for x in res], [(1, True), (2, True)])  # 3 not in this pass
            self.assertTrue(res[1]["reopened"])
            self.assertEqual(g(r.repo, "status", "--porcelain"), "")
            again = tr.land(r.repo, r.run)["landed"]
            self.assertEqual(again, [{"task": 3, "landed": False, "waiting": "task 2 reopened"}])
            tr.reviewed(r.repo, r.run, 2, 1, 0)  # acceptance passed after landing; re-review clean
            self.assertEqual([x["task"] for x in tr.land(r.repo, r.run)["landed"]], [3])

    def test_conflict_rerun_keeps_the_old_attempt_reachable(self):
        with Run([simple(1), simple(2)], files={"shared.txt": "x\n"}) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.start_task(r.repo, r.run, 2)
            r.do(1, {"shared.txt": "from one\n"})
            c2 = r.do(2, {"shared.txt": "from two\n"})["sha"]
            tr.finish_task(r.repo, r.run, 1)
            tr.finish_task(r.repo, r.run, 2)
            res = tr.land(r.repo, r.run)["landed"]
            self.assertEqual(res[1]["kept_branch"], "temper/%s/task-2-attempt-1" % r.run)
            self.assertEqual(g(r.repo, "rev-parse", res[1]["kept_branch"]).strip(), c2)

    def test_orphan_sweep_skips_blocked_lanes(self):
        with Run([simple(1)]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            tr.block_task(r.repo, r.run, 1, "stuck")
            res = tr.resume(r.repo, r.run)
            self.assertEqual(res["orphans_removed"], [])
            self.assertTrue(os.path.isdir(lane["path"]))

    def test_init_refuses_init_default_branch_and_the_upstream_default(self):
        with temp_git_repo() as repo:
            CheckoutTests._repo(self, repo)
            g(repo, "update-ref", "refs/remotes/origin/trunk", "HEAD")
            g(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
            run = temper_record.new_run("x", cwd=repo)
            g(repo, "config", "init.defaultBranch", "develop")
            g(repo, "switch", "-q", "-c", "develop")
            with self.assertRaises(tr.RunError):
                tr.init_run(repo, run, "docs/plan.md")
            g(repo, "update-ref", "refs/remotes/up/stable", "HEAD")
            g(repo, "symbolic-ref", "refs/remotes/up/HEAD", "refs/remotes/up/stable")
            g(repo, "switch", "-q", "-c", "stable")
            g(repo, "config", "branch.stable.remote", "up")
            g(repo, "config", "branch.stable.merge", "refs/heads/stable")
            with self.assertRaises(tr.RunError) as cm:
                tr.init_run(repo, run, "docs/plan.md")
            self.assertIn("default branch", str(cm.exception))
            g(repo, "switch", "-q", "-c", "temper/x")
            self.assertEqual(tr.init_run(repo, run, "docs/plan.md")["branch"], "temper/x")


class FinalCheckTests(unittest.TestCase):
    def _conflicting(self, r):
        tr.start_task(r.repo, r.run, 1)
        l2 = tr.start_task(r.repo, r.run, 2)
        r.do(1, {"shared.txt": "from one\n"})
        c2 = r.do(2, {"shared.txt": "from two\n"})["sha"]
        tr.finish_task(r.repo, r.run, 1)
        tr.finish_task(r.repo, r.run, 2)
        return l2, c2

    def test_conflict_rerun_saves_untracked_lane_files(self):
        with Run([simple(1), simple(2)], files={"shared.txt": "x\n"}) as r:
            l2, _ = self._conflicting(r)
            write(os.path.join(l2["path"], "notes.txt"), "worker scratch\n")  # untracked, survives the abort
            res = tr.land(r.repo, r.run)["landed"]
            self.assertEqual(res[1]["action"], "rerun")
            self.assertTrue(res[1]["saved"])
            with open(os.path.join(r.repo, res[1]["saved"])) as fh:
                self.assertIn("worker scratch", fh.read())

    def test_attempt_branch_name_clash_fails_loudly(self):
        with Run([simple(1), simple(2)], files={"shared.txt": "x\n"}) as r:
            _, c2 = self._conflicting(r)
            clash = "temper/%s/task-2-attempt-1" % r.run
            g(r.repo, "branch", clash, r.base)
            with self.assertRaises(tr.RunError) as cm:
                tr.land(r.repo, r.run)
            self.assertIn("git branch -m %s" % clash, str(cm.exception))
            self.assertEqual(g(r.repo, "rev-parse", clash).strip(), r.base)  # not overwritten
            self.assertEqual(g(r.repo, "rev-parse", "temper/%s/task-2" % r.run).strip(), c2)


def _style(loc, quote, summary):
    return {"findings": [{"location": loc, "evidence": {"quote": quote, "trigger": "always"}, "effect": "style",
                          "severity": "low", "summary": summary, "security": False, "human_action": False,
                          "breaks_relied_behaviour": False}]}


class Round2Tests(unittest.TestCase):
    """Task 14 fix round 2: acceptance gate, per-reviewer final state, merge review and scope."""

    def test_commit_needs_a_passing_acceptance_on_exactly_that_tree(self):
        with Run([simple(1, acceptance=["test -f f1.txt"])], accept_gate=True) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            with self.assertRaises(tr.RunError) as cm:
                r.do(1, {"f1.txt": "one\n"})
            self.assertIn("accept", str(cm.exception))
            self.assertTrue(tr.run_acceptance(r.repo, r.run, 1)["ok"])
            write(os.path.join(lane["path"], "f1.txt"), "changed after acceptance\n")
            with self.assertRaises(tr.RunError) as cm:
                tr.commit_task(r.repo, r.run, 1, "feat", "one", ["f1.txt"])
            self.assertIn("changed since its last passing acceptance", str(cm.exception))
            os.remove(os.path.join(lane["path"], "f1.txt"))
            self.assertFalse(tr.run_acceptance(r.repo, r.run, 1)["ok"])
            write(os.path.join(lane["path"], "f1.txt"), "one\n")
            with self.assertRaises(tr.RunError):  # the last acceptance failed
                tr.commit_task(r.repo, r.run, 1, "feat", "one", ["f1.txt"])
            acc = tr.run_acceptance(r.repo, r.run, 1)
            self.assertTrue(acc["ok"])
            tr.commit_task(r.repo, r.run, 1, "feat", "one", ["f1.txt"])
            self.assertEqual(g(lane["path"], "rev-parse", "HEAD^{tree}").strip(), acc["tree"])

    def test_dispatch_failed_records_allowlisted_tokens(self):
        with Run([simple(1)]) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.dispatch_failed(r.repo, r.run, 1, "stall")
            ev = events(r.repo, r.run, "dispatch")[-1]
            self.assertEqual((ev["role"], ev["outcome"]), ("builder", "stall"))
            self.assertIn(ev["role"], temper_record.ROLES)
            self.assertIn(ev["outcome"], temper_record.OUTCOMES_ATTEMPT)

    def _landed(self, r):
        tr.start_task(r.repo, r.run, 1)
        r.do(1, {"f1.txt": "one\n"})
        tr.finish_task(r.repo, r.run, 1)
        tr.land(r.repo, r.run)

    def test_each_final_reviewer_keeps_its_own_state(self):
        with Run([simple(1)]) as r:
            self._landed(r)
            tr.dispose_review(r.repo, r.run, "final", _style("f1.txt:1", "one", "nit"), reviewer="main")
            out = tr.dispose_review(r.repo, r.run, "final", {"findings": []}, reviewer="security")
            self.assertEqual(out.get("resolved", []), [])
            d = temper_record.run_dir(r.run, r.repo)
            with open(os.path.join(d, "dispose-final-main.json"), encoding="utf-8") as fh:
                main = json.load(fh)
            self.assertEqual([e["status"] for e in main["findings"].values()], ["open"])
            self.assertTrue(os.path.exists(os.path.join(d, "dispose-final-security.json")))
            with self.assertRaises(tr.RunError):
                tr.dispose_review(r.repo, r.run, 1, {"findings": []}, reviewer="main")

    def test_merge_review_uses_the_first_parent_then_scope_moves_the_base(self):
        with Run([simple(1)]) as r:
            g(r.repo, "switch", "-q", "-c", "upstream", r.base)
            write(os.path.join(r.repo, "up.txt"), "up\n")
            g(r.repo, "add", "up.txt")
            g(r.repo, "commit", "-q", "-m", "upstream work")
            g(r.repo, "switch", "-q", "run-branch")
            with self.assertRaises(tr.RunError):
                tr.dispose_review(r.repo, r.run, "merge", {"findings": []})  # HEAD is not a merge
            with self.assertRaises(tr.RunError):
                tr.merge_scope(r.repo, r.run)
            g(r.repo, "merge", "-q", "--no-ff", "--no-commit", "upstream")
            write(os.path.join(r.repo, "up.txt"), "up, resolved\n")  # the merge's own edit, under review
            g(r.repo, "add", "up.txt")
            g(r.repo, "commit", "-q", "--no-edit")
            merge = g(r.repo, "rev-parse", "HEAD").strip()
            with self.assertRaises(tr.RunError) as cm:
                tr.merge_scope(r.repo, r.run)
            self.assertIn("dispose", str(cm.exception))
            tr.dispose_review(r.repo, r.run, "merge", _style("up.txt:1", "up, resolved", "merged nit"),
                              area=["up.txt"])
            d = temper_record.run_dir(r.run, r.repo)
            self.assertTrue(os.path.exists(os.path.join(d, "dispose-merge.json")))
            res = tr.merge_scope(r.repo, r.run)
            self.assertEqual((res["base"], res["previous_base"]), (merge, r.base))
            self.assertEqual(tr.status(r.repo, r.run)["base"], merge)
            self.assertIn("run base moved to merge", events(r.repo, r.run, "ruling")[-1]["ruling"])


class MergeScopeTests(unittest.TestCase):
    """merge-scope moves the run base only past a reviewed, clean merge made before any task work."""

    def _upstream(self, r, name="up.txt"):
        g(r.repo, "switch", "-q", "-c", "upstream-%s" % name.replace(".", "-"), r.base)
        write(os.path.join(r.repo, name), "upstream line\n")
        g(r.repo, "add", name)
        g(r.repo, "commit", "-q", "-m", "upstream work")
        g(r.repo, "switch", "-q", "run-branch")
        return "upstream-%s" % name.replace(".", "-")

    def _merge(self, r, up, edits=None):
        """Merge `up` into the run branch, with the merge's own edits (a conflict resolution)."""
        g(r.repo, "merge", "-q", "--no-ff", "--no-commit", up)
        for name, text in (edits or {"up.txt": "upstream line, resolved\n"}).items():
            write(os.path.join(r.repo, name), text)
            g(r.repo, "add", name)
        g(r.repo, "commit", "-q", "--no-edit")
        return g(r.repo, "rev-parse", "HEAD").strip()

    def _behaviour(self, loc, quote, summary):
        v = _style(loc, quote, summary)
        v["findings"][0]["effect"] = "behaviour"
        return v

    def test_refuses_past_landed_work(self):
        with Run([simple(1)]) as r:
            up = self._upstream(r)
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            tr.finish_task(r.repo, r.run, 1)
            tr.land(r.repo, r.run)
            merge = self._merge(r, up)
            self.assertNotEqual(g(r.repo, "rev-parse", "HEAD^1").strip(), r.base)  # base differs from merge^1
            tr.dispose_review(r.repo, r.run, "merge", {"findings": []}, area=["up.txt"])
            with self.assertRaises(tr.RunError) as cm:
                tr.merge_scope(r.repo, r.run)
            self.assertIn("first parent", str(cm.exception))
            self.assertEqual(tr.status(r.repo, r.run)["base"], r.base)
            self.assertNotEqual(merge, r.base)

    def test_refuses_an_edit_outside_the_reviewed_area(self):
        with Run([simple(1)]) as r:
            up = self._upstream(r)
            self._merge(r, up, {"up.txt": "upstream line, resolved\n", "evil.txt": "slipped in\n"})
            tr.dispose_review(r.repo, r.run, "merge", {"findings": []}, area=["up.txt"])
            with self.assertRaises(tr.RunError) as cm:
                tr.merge_scope(r.repo, r.run)
            self.assertIn("evil.txt", str(cm.exception))
            tr.dispose_review(r.repo, r.run, "merge", {"findings": []}, area=["up.txt", "evil.txt"])
            self.assertEqual(tr.merge_scope(r.repo, r.run)["base"], g(r.repo, "rev-parse", "HEAD").strip())

    def test_refuses_open_findings_until_verified(self):
        with Run([simple(1)]) as r:
            up = self._upstream(r)
            self._merge(r, up)
            out = tr.dispose_review(r.repo, r.run, "merge", self._behaviour("up.txt:1", "upstream line, resolved",
                                                                             "merged bug"),
                                    area=["up.txt"])
            self.assertEqual(out["open"], 1)
            with self.assertRaises(tr.RunError) as cm:
                tr.merge_scope(r.repo, r.run)
            self.assertIn("open finding", str(cm.exception))
            tr.dispose_review(r.repo, r.run, "merge", {"findings": []}, area=["up.txt"])
            self.assertTrue(tr.merge_scope(r.repo, r.run)["base"])

    def test_refuses_a_stale_merge_review(self):
        with Run([simple(1)]) as r:
            up = self._upstream(r)
            first = self._merge(r, up)
            tr.dispose_review(r.repo, r.run, "merge", {"findings": []}, area=["up.txt"])
            g(r.repo, "reset", "-q", "--hard", r.base)
            self._merge(r, up, {"up.txt": "resolved differently\n"})
            self.assertNotEqual(g(r.repo, "rev-parse", "HEAD").strip(), first)
            with self.assertRaises(tr.RunError) as cm:
                tr.merge_scope(r.repo, r.run)
            self.assertIn("reviewed merge", str(cm.exception))
            with self.assertRaises(tr.RunError):  # one merge per follow-up run's review state
                tr.dispose_review(r.repo, r.run, "merge", {"findings": []}, area=["up.txt"])

    def test_merge_review_needs_its_area(self):
        with Run([simple(1)]) as r:
            up = self._upstream(r)
            self._merge(r, up)
            with self.assertRaises(tr.RunError) as cm:
                tr.dispose_review(r.repo, r.run, "merge", {"findings": []})
            self.assertIn("--area", str(cm.exception))

    def test_area_globs_and_unchanged_paths_are_refused(self):
        with Run([simple(1)]) as r:
            up = self._upstream(r, "mod.py")
            self._merge(r, up, {"mod.py": "x = 1  # resolved\n", "evil.py": "import os\n"})
            for glob in ("*", "*.py", "mod.p?", "[me]*"):
                with self.subTest(area=glob):
                    with self.assertRaises(tr.RunError) as cm:
                        tr.dispose_review(r.repo, r.run, "merge", {"findings": []}, area=[glob])
                    self.assertIn("not a literal path", str(cm.exception))
            with self.assertRaises(tr.RunError) as cm:  # a real file the merge didn't edit
                tr.dispose_review(r.repo, r.run, "merge", {"findings": []}, area=["f1.txt"])
            self.assertIn("not a file the merge changed", str(cm.exception))
            d = temper_record.run_dir(r.run, r.repo)
            self.assertFalse(os.path.exists(os.path.join(d, "dispose-merge.json")))
            tr.dispose_review(r.repo, r.run, "merge", {"findings": []}, area=["mod.py"])
            with self.assertRaises(tr.RunError) as cm:  # the evil edit is still refused with a literal area
                tr.merge_scope(r.repo, r.run)
            self.assertIn("evil.py", str(cm.exception))



class SecurityFixTests(unittest.TestCase):
    """Security review of task 14: merge-scope's merged parent and config base; acceptance TOCTOU."""

    def _remote_default(self, r, sha, name="trunk"):
        g(r.repo, "update-ref", "refs/remotes/origin/%s" % name, sha)
        g(r.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/%s" % name)

    def _branch(self, r, name, files):
        g(r.repo, "switch", "-q", "-c", name, r.base)
        for path, text in files.items():
            write(os.path.join(r.repo, path), text)
        g(r.repo, "add", *files)
        g(r.repo, "commit", "-q", "-m", "%s work" % name)
        sha = g(r.repo, "rev-parse", "HEAD").strip()
        g(r.repo, "switch", "-q", "run-branch")
        return sha

    def _merge(self, r, sha, path, text):
        g(r.repo, "merge", "-q", "--no-ff", "--no-commit", sha)
        write(os.path.join(r.repo, path), text)
        g(r.repo, "add", path)
        g(r.repo, "commit", "-q", "--no-edit")
        return g(r.repo, "rev-parse", "HEAD").strip()

    def test_after_merge_scope_config_still_comes_from_the_original_base(self):
        toml = '[brief]\nword_budget = 111\n'
        with Run([simple(1)], files={"temper.toml": toml}) as r:
            default = self._branch(r, "trunk-work", {
                "temper.toml": '[brief]\nword_budget = 999\n[reviewer]\ncommand = "python3 -c pass"\n',
                "up.txt": "upstream\n"})
            self._remote_default(r, default)
            merge = self._merge(r, default, "up.txt", "upstream, resolved\n")
            tr.dispose_review(r.repo, r.run, "merge", {"findings": []}, area=["up.txt"])
            res = tr.merge_scope(r.repo, r.run)
            self.assertEqual((res["base"], res["config_base"]), (merge, r.base))
            st = tr.status(r.repo, r.run)
            self.assertEqual((st["base"], st["config_base"]), (merge, r.base))
            self.assertEqual(tr.config_base(r.repo, r.run), r.base)
            cfg = tr.load_config(r.repo, base=tr.config_base(r.repo, r.run))
            self.assertEqual(cfg["brief"]["word_budget"], 111)
            out = tr.second_family_review(r.repo, r.run, specs=[])
            self.assertEqual(out["status"], tr.NOT_RUN)
            self.assertIn("not configured", out["reason"])
            # tamper final checks spec edits from the original base, even when passed the moved one
            with mock.patch("temper_tamper.scan", return_value={"flags": [], "spec_changes": []}) as scan:
                tr.tamper_check(r.repo, r.run, "final", approval=merge)
            self.assertEqual(scan.call_args.kwargs["approval"], r.base)

    def test_acceptance_that_changes_the_lane_records_no_pass(self):
        with Run([simple(1, acceptance=["python3 touch.py"])], accept_gate=True) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            write(os.path.join(lane["path"], "touch.py"),
                  "open('f1.txt', 'w').write('written during acceptance\\n')\n")
            write(os.path.join(lane["path"], "f1.txt"), "one\n")
            res = tr.run_acceptance(r.repo, r.run, 1)
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("discarded"))
            self.assertIn("accept %s 1" % r.run, res["note"])
            self.assertEqual(events(r.repo, r.run, "acceptance"), [])
            with self.assertRaises(tr.RunError) as cm:
                tr.commit_task(r.repo, r.run, 1, "feat", "one", ["f1.txt", "touch.py"])
            self.assertIn("accept", str(cm.exception))


class FinalReviewRound1Tests(unittest.TestCase):
    """Final review, round 1: pinned plan, config at the approved base, merge-base, resume, diffs."""

    def test_editing_the_working_tree_plan_does_not_change_what_accept_runs(self):
        with Run([simple(1)]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            write(os.path.join(lane["path"], "f1.txt"), "one\n")
            failing = plan_text([simple(1, acceptance=['python3 -c "import sys; sys.exit(7)"'])])
            write(os.path.join(r.repo, "docs/plan.md"), failing)  # an unseen edit to the Acceptance block
            res = tr.run_acceptance(r.repo, r.run, 1)
            self.assertTrue(res["ok"], res)  # the pinned copy's command ran
            with self.assertRaises(tr.RunError) as cm:
                tr.amend_plan(r.repo, r.run, "docs/plan.md", "")
            self.assertIn("--ruling", str(cm.exception))
            with self.assertRaises(tr.RunError) as cm:  # a tracked plan must be committed first
                tr.amend_plan(r.repo, r.run, "docs/plan.md", "acceptance tightened")
            self.assertIn("commit the plan first", str(cm.exception))
            g(r.repo, "commit", "-q", "-am", "docs: tighten acceptance")
            out = tr.amend_plan(r.repo, r.run, "docs/plan.md", "acceptance tightened")
            self.assertNotEqual(out["previous"], out["plan_sha256"])
            self.assertEqual(events(r.repo, r.run, "plan.amend")[-1]["path"], "docs/plan.md")
            self.assertIn("acceptance tightened", events(r.repo, r.run, "ruling")[-1]["ruling"])
            res = tr.run_acceptance(r.repo, r.run, 1)
            self.assertFalse(res["ok"])
            self.assertEqual(res["exit"], 7)
            # the pinned copy itself is checked: changing it outside temper is refused, naming the fix
            with open(os.path.join(temper_record.run_dir(r.run, r.repo), "plan.md"), "a", encoding="utf-8") as fh:
                fh.write("\n")
            with self.assertRaises(tr.RunError) as cm:
                tr.next_tasks(r.repo, r.run)
            self.assertIn("amend-plan", str(cm.exception))

    def test_amend_plan_cli_refuses_dropping_a_started_task(self):
        with Run([simple(1), simple(2)]) as r:
            tr.start_task(r.repo, r.run, 2)
            write(os.path.join(r.repo, "docs/plan.md"), plan_text([simple(1)]))
            g(r.repo, "commit", "-q", "-am", "docs: drop task 2")
            proc = subprocess.run([sys.executable, tr.__file__, "--repo", r.repo, "amend-plan", r.run,
                                   "--plan", "docs/plan.md", "--ruling", "drop 2"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("drops task(s) 2", proc.stderr)

    def test_hotspots_come_from_the_config_at_the_base_too(self):
        with Run([simple(1), simple(2)], files={"temper.toml": 'hotspots = ["f1.txt"]\n'},
                 hotspots=["extra/**"]) as r:
            with open(os.path.join(temper_record.run_dir(r.run, r.repo), "state.json"), encoding="utf-8") as fh:
                st = json.load(fh)
            self.assertEqual(st["hotspots"], ["f1.txt", "extra/**"])
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [1])  # the hotspot task runs alone

    def test_status_reads_test_command_ci_and_explain_from_the_approved_base(self):
        cfg = 'test_command = "make test"\nci = ["make lint"]\nexplain = "never"\n'
        with Run([simple(1)], files={"temper.toml": cfg}) as r:
            write(os.path.join(r.repo, "temper.toml"), 'test_command = "true"\nci = []\nexplain = "always"\n')
            g(r.repo, "commit", "-q", "-am", "the branch rewrites its config")
            st = tr.status(r.repo, r.run)
            self.assertEqual((st["test_command"], st["ci"], st["explain"]), ("make test", ["make lint"], "never"))
            self.assertEqual(st["merge_base"], r.base)

    def test_follow_up_disposes_against_the_merge_base(self):
        with temp_git_repo() as repo:
            repo = os.path.realpath(repo)
            write(os.path.join(repo, ".gitignore"), ".temper/\n")
            write(os.path.join(repo, "docs/plan.md"), plan_text([simple(1)]))
            g(repo, "add", ".gitignore", "docs/plan.md")
            g(repo, "commit", "-q", "-m", "fixture")
            mb = g(repo, "rev-parse", "HEAD").strip()
            g(repo, "switch", "-q", "-c", "pr-branch")
            write(os.path.join(repo, "earlier.py"), "def f():\n    return None  # bug\n")
            g(repo, "add", "earlier.py")
            g(repo, "commit", "-q", "-m", "an earlier run on this PR")
            run = temper_record.new_run("follow", cwd=repo)
            temper_record.append_event(run, {"ev": "run.start", "gear": 2, "class": "follow-up",
                                             "harness": "claude"}, cwd=repo)
            tr.init_run(repo, run, "docs/plan.md", lanes=1, gear=2)
            self.assertEqual(tr.status(repo, run)["merge_base"], mb)
            self.assertNotEqual(tr.status(repo, run)["base"], mb)
            verdict = {"findings": [{"location": "earlier.py:2", "evidence": {"quote": "return None  # bug",
                                                                              "trigger": "always"},
                                     "effect": "behaviour", "severity": "medium", "summary": "f returns None",
                                     "security": False, "human_action": False,
                                     "breaks_relied_behaviour": False}]}
            out = tr.dispose_review(repo, run, "final", verdict, reviewer="main")
            self.assertEqual(out["dispositions"][0]["outcome"], "fix")  # this PR's code, not older code
            self.assertEqual(out["deferrals"], [])

    def test_resume_saves_a_merge_in_progress_before_aborting_it(self):
        with Run([simple(1)]) as r:
            g(r.repo, "switch", "-q", "-c", "other", r.base)
            write(os.path.join(r.repo, "README.md"), "other\n")
            g(r.repo, "commit", "-q", "-am", "other")
            other = g(r.repo, "rev-parse", "HEAD").strip()
            g(r.repo, "switch", "-q", "run-branch")
            write(os.path.join(r.repo, "README.md"), "mine\n")
            g(r.repo, "commit", "-q", "-am", "mine")
            subprocess.run(["git", "merge", "other"], cwd=r.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertTrue(os.path.exists(os.path.join(r.repo, ".git", "MERGE_HEAD")))
            write(os.path.join(r.repo, "README.md"), "resolved by hand\n")  # the worker's resolution
            res = tr.resume(r.repo, r.run)
            self.assertFalse(os.path.exists(os.path.join(r.repo, ".git", "MERGE_HEAD")))
            self.assertEqual(res["merge"]["heads"], [other])
            with open(os.path.join(r.repo, res["merge"]["saved"]), encoding="utf-8") as fh:
                self.assertIn("+resolved by hand", fh.read())
            self.assertIn("apply --3way", res["merge"]["fix"])
            with open(os.path.join(r.repo, "README.md"), encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "mine\n")

    def test_coloured_and_unprefixed_diffs_do_not_break_patch_id_or_salvage(self):
        with Run([simple(1), simple(2)]) as r:
            g(r.repo, "config", "color.ui", "always")
            g(r.repo, "config", "color.diff", "always")
            g(r.repo, "config", "diff.noprefix", "true")
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            tr.finish_task(r.repo, r.run, 1)
            res = tr.land(r.repo, r.run)["landed"]
            self.assertTrue(res[0]["landed"])
            self.assertTrue(res[0]["patch_id_match"])
            lane = tr.start_task(r.repo, r.run, 2)
            write(os.path.join(lane["path"], "f2.txt"), "two\n")
            write(os.path.join(lane["path"], "README.md"), "edited\n")
            out = tr.restart_task(r.repo, r.run, 2)
            with open(os.path.join(r.repo, out["saved"]), encoding="utf-8") as fh:
                patch = fh.read()
            self.assertNotIn("\x1b[", patch)
            self.assertIn("diff --git a/README.md b/README.md", patch)

    def test_run_end_records_merge_base_and_totals(self):
        with Run([simple(1)]) as r:
            for ev in ({"ev": "ruling", "ruling": "a", "summary": "b"},
                       {"ev": "stop", "condition": "c", "recommended": "d"},
                       {"ev": "defer", "kind": "staged", "summary": "old bug"},
                       {"ev": "defer", "kind": "issue", "issue": 4, "summary": "old bug"},
                       {"ev": "dispatch", "role": "builder", "tokens_in": 100, "tokens_out": 20}):
                temper_record.append_event(r.run, ev, cwd=r.repo)
            tr.end_run(r.repo, r.run, "pr-open", pr=3)
            end = events(r.repo, r.run, "run.end")[-1]
            self.assertEqual(end["merge_base"], r.base)
            self.assertEqual((end["stops"], end["rulings"], end["deferrals"], end["tokens"]), (1, 1, 1, 120))
            self.assertIn("wall", end)

    def test_a_docs_commit_takes_only_the_docs_root(self):
        with Run([simple(1)], tamper_gate=True) as r:
            write(os.path.join(r.repo, "notes.md"), "doc\n")
            with self.assertRaises(tr.RunError) as cm:
                tr.commit_task(r.repo, r.run, "docs", "docs", "sync docs", ["notes.md"])
            self.assertIn("docs/temper/", str(cm.exception))
            os.remove(os.path.join(r.repo, "notes.md"))
            write(os.path.join(r.repo, "docs/temper/notes.md"), "doc\n")
            tr.commit_task(r.repo, r.run, "docs", "docs", "sync docs", ["docs/temper/notes.md"])

    def test_resume_adopts_only_a_committed_plan_amendment(self):
        with Run([simple(1), simple(2)]) as r:
            write(os.path.join(r.repo, "docs/plan.md"), plan_text([simple(1), simple(2), simple(3)]))
            tr.resume(r.repo, r.run)  # uncommitted: saved and cleared, never adopted
            self.assertNotIn("3", tr.status(r.repo, r.run)["tasks"])
            write(os.path.join(r.repo, "docs/plan.md"), plan_text([simple(1), simple(2), simple(3)]))
            g(r.repo, "commit", "-q", "-am", "amend plan")
            tr.resume(r.repo, r.run)
            self.assertIn("3", tr.status(r.repo, r.run)["tasks"])
            self.assertIn("re-pinned at resume", events(r.repo, r.run, "ruling")[-1]["ruling"])
            self.assertEqual(events(r.repo, r.run, "plan.amend"), [])  # a ruling only, never an exempt amendment

    def test_a_plan_edit_adopted_at_resume_stays_a_final_tamper_flag(self):
        import temper_tamper
        self.assertTrue(temper_tamper.plan_re("docs/forge").search("docs/forge/plans/p.md"))
        self.assertFalse(temper_tamper.plan_re("docs/forge").search("docs/temper/plans/p.md"))
        with temp_git_repo() as repo:
            repo = os.path.realpath(repo)
            plan = "docs/temper/plans/p.md"
            write(os.path.join(repo, ".gitignore"), ".temper/\n")
            write(os.path.join(repo, plan), plan_text([simple(1)]))
            g(repo, "add", ".gitignore", plan)
            g(repo, "commit", "-q", "-m", "plan")
            g(repo, "switch", "-q", "-c", "run-branch")
            run = temper_record.new_run("adopt", cwd=repo)
            tr.init_run(repo, run, plan, lanes=1)
            write(os.path.join(repo, plan), plan_text([simple(1, acceptance=["true"])]))
            g(repo, "commit", "-q", "-am", "loosen acceptance")
            tr.resume(repo, run)
            self.assertEqual(events(repo, run, "plan.amend"), [])
            res = tr.tamper_check(repo, run, "final")
            self.assertIn(("edited-acceptance", plan), [(f["kind"], f["path"]) for f in res["flags"]])

    def test_commit_subject_can_come_from_a_file(self):
        with Run([simple(1)]) as r:
            subject = os.path.join(r.repo, ".temper", "subject.txt")
            write(subject, "fix \"quoted\" $(not run) summary\n")
            write(os.path.join(r.repo, "docs/temper/x.md"), "x\n")
            proc = subprocess.run([sys.executable, tr.__file__, "--repo", r.repo, "commit", r.run, "docs", "--type",
                                   "docs", "--subject-file", subject, "--path", "docs/temper/x.md"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(g(r.repo, "log", "-1", "--format=%s").strip(), 'docs: fix "quoted" $(not run) summary')


if __name__ == "__main__":
    unittest.main()
