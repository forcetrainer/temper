"""Tests for scripts/temper_run.py (build BU4-BU8, flow FL7).

Every test works in a throwaway git repo from tests/helpers.py; nothing touches
the real repo, the network or user config.
"""

import json
import os
import shlex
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
                "- **Tier:** %s (fixture)" % t.get("tier", "standard"),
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

    def __init__(self, tasks, gear=3, files=None, **kw):
        self.tasks, self.gear, self.files, self.kw = tasks, gear, files or {}, kw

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
        self.init = tr.init_run(self.repo, self.run, "docs/plan.md", gear=self.gear, **self.kw)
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


def simple(n, files=None, depends=(), acceptance=None, tier="standard"):
    t = {"id": n, "files": files or ["f%d.txt" % n], "depends": list(depends), "tier": tier}
    if acceptance:
        t["acceptance"] = acceptance
    return t


class CommitTests(unittest.TestCase):
    def test_commit_carries_trailers_and_stages_only_listed_paths(self):
        with Run([simple(1)]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            self.assertEqual(lane["path"], r.repo)  # the run checkout: no worktree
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


class StartTests(unittest.TestCase):
    def test_next_names_the_first_task_whose_depends_are_finished(self):
        with Run([simple(1), simple(2, depends=[1]), simple(3)]) as r:
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [1])
            with self.assertRaises(tr.RunError) as cm:
                tr.start_task(r.repo, r.run, 3)  # one at a time, in plan order
            self.assertIn("temper_run.py next", str(cm.exception))
            tr.start_task(r.repo, r.run, 1)
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [])  # task 1 holds the checkout
            r.do(1, {"f1.txt": "one\n"})
            tr.finish_task(r.repo, r.run, 1)
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [2])

    def test_next_skips_a_task_behind_an_open_blocker_then_stops(self):
        with Run([simple(1), simple(2, depends=[1]), simple(3)]) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.block_task(r.repo, r.run, 1, "stuck")
            nxt = tr.next_tasks(r.repo, r.run)
            self.assertEqual((nxt["start"], nxt["stop"]), ([3], None))
            tr.start_task(r.repo, r.run, 3)
            r.do(3, {"f3.txt": "three\n"})
            tr.finish_task(r.repo, r.run, 3)
            nxt = tr.next_tasks(r.repo, r.run)
            self.assertEqual(nxt["start"], [])
            self.assertEqual(nxt["stop"]["task"], 2)
            self.assertIn("task 2 depends on blocked task 1", nxt["stop"]["condition"])

    def test_start_returns_the_run_checkout_and_creates_no_worktree(self):
        with Run([simple(1)]) as r:
            before = g(r.repo, "worktree", "list", "--porcelain")
            lane = tr.start_task(r.repo, r.run, 1)
            self.assertEqual((lane["path"], lane["branch"]), (r.repo, "run-branch"))
            self.assertEqual(g(r.repo, "worktree", "list", "--porcelain"), before)
            self.assertFalse(os.path.exists(os.path.join(r.repo, ".temper", "lanes")))
            self.assertEqual(g(r.repo, "branch", "--list", "temper/*"), "")

    def test_init_takes_no_lane_options(self):
        with Run([simple(1)]) as r:
            script = os.path.join(os.path.dirname(HERE), "scripts", "temper_run.py")
            run = temper_record.new_run("again", cwd=r.repo)
            for flag in (["--lanes", "1"], ["--hotspot", "x"], ["--no-worktrees", "why"]):
                out = subprocess.run([sys.executable, script, "--repo", r.repo, "init", run,
                                      "--plan", "docs/plan.md"] + flag,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
                self.assertEqual(out.returncode, 2, flag)
            with self.assertRaises(TypeError):
                tr.init_run(r.repo, run, "docs/plan.md", lanes=1)

    def test_the_hotspots_key_in_temper_toml_is_not_read(self):
        with Run([simple(1)], files={"temper.toml": 'hotspots = "not even a list"\n'}) as r:
            self.assertNotIn("hotspots", tr.load_config(r.repo))
            self.assertNotIn("hotspots", tr.status(r.repo, r.run))
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [1])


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
        with Run([simple(1), simple(2, depends=[1]), simple(3)]) as r:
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
            nxt = tr.next_tasks(r.repo, r.run)
            self.assertEqual(nxt["start"], [])
            self.assertFalse(nxt["done"])
            self.assertEqual(nxt["stop"]["task"], 2)
            self.assertIn("task 2 depends on blocked task 1", nxt["stop"]["condition"])
            tr.next_tasks(r.repo, r.run)
            self.assertEqual(len(events(r.repo, r.run, "stop")), 1)  # recorded once

    def test_blocker_with_no_dependents_ends_without_a_stop(self):
        with Run([simple(1), simple(2)]) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.block_task(r.repo, r.run, 1, "worker stalled twice")
            tr.start_task(r.repo, r.run, 2)
            r.do(2, {"f2.txt": "two\n"})
            tr.finish_task(r.repo, r.run, 2)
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
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            tr.finish_task(r.repo, r.run, 1)
            tr.start_task(r.repo, r.run, 2)
            r.do(2, {"f2.txt": "two\n"})
            tr.finish_task(r.repo, r.run, 2)  # committed and finished, then a crash
            write(os.path.join(r.repo, "README.md"), "stray edit\n")
            # --- crash; a new orchestrator resumes from the record ---
            res = tr.resume(r.repo, r.run)
            self.assertEqual(res["mode"], "warm")
            self.assertEqual(len(res["saved"]), 1)
            self.assertTrue(res["saved"][0].startswith(".temper/runs/%s/salvage/" % r.run))
            with open(os.path.join(r.repo, res["saved"][0])) as fh:
                self.assertIn("stray edit", fh.read())
            self.assertEqual(g(r.repo, "status", "--porcelain"), "")
            self.assertEqual(res["finished"], [1, 2])  # finished tasks stay finished
            self.assertEqual(r.subjects(), ["feat: do task 1 (task 1)", "feat: do task 2 (task 2)"])  # 1 not redone
            self.assertEqual(res["resume"], [])
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [3])
            # task 3 crashes half done: its edits are saved, and it resumes as running
            tr.start_task(r.repo, r.run, 3)
            write(os.path.join(r.repo, "f3.txt"), "half done\n")
            res = tr.resume(r.repo, r.run)
            self.assertEqual(res["resume"], [3])
            self.assertEqual(len(res["saved"]), 1)
            self.assertIn("checkout", res["saved"][0])
            nxt = tr.next_tasks(r.repo, r.run)
            self.assertEqual(nxt["start"], [])
            self.assertEqual(nxt["running"], [3])
            self.assertEqual(events(r.repo, r.run, "resume")[-1]["mode"], "warm")
            # the saved patch applies back cleanly
            g(r.repo, "apply", os.path.join(r.repo, res["saved"][0]))
            with open(os.path.join(r.repo, "f3.txt")) as fh:
                self.assertEqual(fh.read(), "half done\n")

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
            self.assertEqual(json.loads(out.stdout)["start"], [1])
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
                tr.init_run(repo, run, path, gear=3)
            self.assertIn("Spec has no", str(cm.exception))
            res = tr.init_run(repo, run, path, gear=1)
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
                self.assertEqual(lane["path"], wt)  # the run checkout, no lane worktree
                write(os.path.join(lane["path"], "f1.txt"), "one\n")
                tr.commit_task(wt, run, 1, "feat", "do task 1", ["f1.txt"])
                tr.finish_task(wt, run, 1)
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

    def test_nothing_runs_on_a_branch_that_is_not_the_run_branch(self):
        with Run([simple(1)]) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            g(r.repo, "switch", "-q", "-c", "other")
            write(os.path.join(r.repo, "mine.txt"), "user's work\n")
            other_head = g(r.repo, "rev-parse", "HEAD").strip()
            for call in (lambda: tr.finish_task(r.repo, r.run, 1), lambda: tr.resume(r.repo, r.run),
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
                tr.next_tasks(r.repo, r.run)  # needs the lock while task 1's acceptance runs
                self.assertLess(time.time() - t0, 5)
            finally:
                write(go, "")
                th.join(30)
            self.assertTrue(out["ok"])

    def test_serial_blocker_names_its_commits_and_holds_dependents(self):
        with Run([simple(1), simple(2, depends=[1]), simple(3)]) as r:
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
            self.assertEqual(g(r.repo, "status", "--porcelain"), "")  # cleared in the run checkout
            self.assertEqual(tr.start_task(r.repo, r.run, 1)["branch"], "run-branch")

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

    def test_finish_records_its_event_and_is_terminal(self):
        with Run([simple(1), simple(2)]) as r:
            tr.start_task(r.repo, r.run, 1)
            with self.assertRaises(tr.RunError) as cm:
                tr.finish_task(r.repo, r.run, 1)
            self.assertIn("no commits", str(cm.exception))
            r.do(1, {"f1.txt": "one\n"})
            res = tr.finish_task(r.repo, r.run, 1)
            self.assertEqual(res["status"], "finished")
            fin = events(r.repo, r.run, "finish")
            self.assertEqual([{k: v for k, v in e.items() if k not in ("t", "v")} for e in fin],
                             [{"ev": "finish", "task": 1}])
            self.assertEqual(lane_of(r, 1)["status"], "finished")
            for call in (lambda: tr.finish_task(r.repo, r.run, 1), lambda: tr.restart_task(r.repo, r.run, 1),
                         lambda: tr.reviewed(r.repo, r.run, 1, 1, 0)):
                with self.assertRaises(tr.RunError):
                    call()
            write(os.path.join(r.repo, "f1.txt"), "after finish\n")
            with self.assertRaises(tr.RunError) as cm:  # a finished task takes no more commits
                tr.commit_task(r.repo, r.run, 1, "fix", "late", ["f1.txt"])
            self.assertIn("not running", str(cm.exception))

    def test_land_hold_and_release_are_gone(self):
        script = os.path.join(os.path.dirname(HERE), "scripts", "temper_run.py")
        for cmd in ("land", "hold", "release"):
            out = subprocess.run([sys.executable, script, cmd, "x"], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(out.returncode, 2, cmd)
            self.assertIn("invalid choice", out.stderr, cmd)
        for name in ("land", "hold", "release", "LANDED", "REOPENED", "REPLAN"):
            self.assertFalse(hasattr(tr, name), name)

    def test_block_and_dispatch_failed_refuse_a_task_that_is_not_running(self):
        with Run([simple(1), simple(2)]) as r:
            for call in (lambda: tr.block_task(r.repo, r.run, 2, "x"),
                         lambda: tr.dispatch_failed(r.repo, r.run, 2, "stall")):
                with self.assertRaises(tr.RunError) as cm:  # pending: never started
                    call()
                self.assertIn("temper_run.py start", str(cm.exception))
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            tr.finish_task(r.repo, r.run, 1)
            with self.assertRaises(tr.RunError) as cm:
                tr.block_task(r.repo, r.run, 1, "late")
            self.assertIn("task 1 is finished; nothing to block", str(cm.exception))
            with self.assertRaises(tr.RunError) as cm:
                tr.dispatch_failed(r.repo, r.run, 1, "stall")
            self.assertIn("task 1 is finished", str(cm.exception))
            self.assertEqual((lane_of(r, 1)["status"], lane_of(r, 1)["dispatch_failures"]), ("finished", 0))
            self.assertEqual(events(r.repo, r.run, "blocker"), [])
            self.assertEqual(events(r.repo, r.run, "dispatch"), [])

    def test_restart_refuses_while_another_task_runs_and_keeps_its_edits(self):
        with Run([simple(1), simple(2)]) as r:
            tr.start_task(r.repo, r.run, 1)
            tr.block_task(r.repo, r.run, 1, "stuck")
            tr.start_task(r.repo, r.run, 2)
            write(os.path.join(r.repo, "f2.txt"), "task 2 half done\n")
            with self.assertRaises(tr.RunError) as cm:
                tr.restart_task(r.repo, r.run, 1)
            self.assertIn("task 2 is running", str(cm.exception))
            self.assertIn("temper_run.py finish %s 2" % r.run, str(cm.exception))
            with open(os.path.join(r.repo, "f2.txt")) as fh:
                self.assertEqual(fh.read(), "task 2 half done\n")  # not salvaged or cleared
            self.assertEqual(lane_of(r, 1)["status"], "blocked")
            r.do(2, {"f2.txt": "two\n"})
            tr.finish_task(r.repo, r.run, 2)
            self.assertEqual(tr.restart_task(r.repo, r.run, 1)["saved"], None)  # nothing running: allowed

    def test_finish_refuses_a_dirty_lane(self):
        with Run([simple(1)]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            write(os.path.join(lane["path"], "f1.txt"), "more\n")
            with self.assertRaises(tr.RunError) as cm:
                tr.finish_task(r.repo, r.run, 1)
            self.assertIn("uncommitted", str(cm.exception))
            self.assertEqual(lane_of(r, 1)["status"], "running")

    def test_restart_of_a_blocked_lane_keeps_its_commits_and_limits(self):
        with Run([simple(1)]) as r:
            lane = tr.start_task(r.repo, r.run, 1)
            sha = r.do(1, {"f1.txt": "one\n"})["sha"]
            tr.reviewed(r.repo, r.run, 1, 1, 1)
            write(os.path.join(lane["path"], "f1.txt"), "unfinished fix\n")
            tr.block_task(r.repo, r.run, 1, "stuck")
            res = tr.restart_task(r.repo, r.run, 1)
            self.assertTrue(res["saved"])
            self.assertEqual(res["commits_on_branch"], [sha[:7]])
            self.assertIn(sha[:7], events(r.repo, r.run, "ruling")[-1]["summary"])
            st = lane_of(r, 1)
            self.assertEqual((st["status"], st["attempt"], st["rounds"]), ("pending", 2, 1))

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

    def _finished(self, r):
        tr.start_task(r.repo, r.run, 1)
        r.do(1, {"f1.txt": "one\n"})
        tr.finish_task(r.repo, r.run, 1)

    def test_each_final_reviewer_keeps_its_own_state(self):
        with Run([simple(1)]) as r:
            self._finished(r)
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
            tr.start_task(r.repo, r.run, 1)
            write(os.path.join(r.repo, "docs/plan.md"), plan_text([simple(2)]))
            g(r.repo, "commit", "-q", "-am", "docs: drop task 1")
            proc = subprocess.run([sys.executable, tr.__file__, "--repo", r.repo, "amend-plan", r.run,
                                   "--plan", "docs/plan.md", "--ruling", "drop 1"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("drops task(s) 1", proc.stderr)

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
            tr.init_run(repo, run, "docs/plan.md", gear=2)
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

    def test_coloured_and_unprefixed_diffs_do_not_break_salvage(self):
        with Run([simple(1), simple(2)]) as r:
            g(r.repo, "config", "color.ui", "always")
            g(r.repo, "config", "color.diff", "always")
            g(r.repo, "config", "diff.noprefix", "true")
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            tr.finish_task(r.repo, r.run, 1)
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
            tr.init_run(repo, run, plan)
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


class FinalReviewRound2Tests(unittest.TestCase):
    """Final-review fixes: the review gate on finish, older run state, no lane fields."""

    def test_finish_needs_a_review_with_nothing_open_that_covers_head(self):
        with Run([simple(1)], review_gate=True) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            with self.assertRaises(tr.RunError) as cm:
                tr.finish_task(r.repo, r.run, 1)
            self.assertIn("never reviewed", str(cm.exception))
            self.assertTrue(tr.reviewed(r.repo, r.run, 1, 1, 1)["fix_round"])
            with self.assertRaises(tr.RunError) as cm:
                tr.finish_task(r.repo, r.run, 1)
            self.assertIn("1 real defect(s) open", str(cm.exception))
            write(os.path.join(r.repo, "f1.txt"), "one, fixed\n")
            tr.commit_task(r.repo, r.run, 1, "fix", "fix round", ["f1.txt"], round_=2)
            with self.assertRaises(tr.RunError) as cm:
                tr.finish_task(r.repo, r.run, 1)
            self.assertIn("commits after its last review", str(cm.exception))
            self.assertIn("temper_run.py reviewed %s 1 --round" % r.run, str(cm.exception))
            self.assertEqual(tr.status(r.repo, r.run)["tasks"]["1"]["status"], "running")
            tr.reviewed(r.repo, r.run, 1, 2, 0)
            self.assertEqual(tr.finish_task(r.repo, r.run, 1)["status"], "finished")

    def test_a_trivial_task_skips_review_and_finishes_without_one(self):
        with Run([simple(1, tier="trivial"), simple(2)], review_gate=True) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            self.assertEqual(tr.finish_task(r.repo, r.run, 1)["status"], "finished")
            tr.start_task(r.repo, r.run, 2)
            r.do(2, {"f2.txt": "two\n"})
            with self.assertRaises(tr.RunError):
                tr.finish_task(r.repo, r.run, 2)

    def test_the_review_gate_is_on_for_runs_started_with_run_start(self):
        with Run([simple(1)]) as r:
            self.assertFalse(tr._load(r.repo, r.run)["review_gate"])
            run = temper_record.new_run("started", cwd=r.repo)
            write(os.path.join(temper_record.run_dir(run, r.repo), "models.json"), "{}\n")
            tr.init_run(r.repo, run, "docs/plan.md")
            self.assertTrue(tr._load(r.repo, run)["review_gate"])

    def edit_state(self, r, task, **fields):
        path = os.path.join(temper_record.run_dir(r.run, r.repo), "state.json")
        with open(path, encoding="utf-8") as fh:
            st = json.load(fh)
        st["tasks"][str(task)].update(fields)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(st, fh)

    def test_older_state_with_a_landed_task_counts_it_as_finished(self):
        with Run([simple(1), simple(2, depends=[1])]) as r:
            self.edit_state(r, 1, status="landed")
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [2])
            self.assertEqual(tr.status(r.repo, r.run)["tasks"]["1"]["status"], "finished")
            self.assertEqual(tr.resume(r.repo, r.run)["finished"], [1])

    def test_older_state_with_a_reopened_task_fails_with_the_fix(self):
        with Run([simple(1), simple(2, depends=[1])]) as r:
            self.edit_state(r, 1, status="reopened")
            for call in (lambda: tr.next_tasks(r.repo, r.run), lambda: tr.resume(r.repo, r.run),
                         lambda: tr.status(r.repo, r.run)):
                with self.assertRaises(tr.RunError) as cm:
                    call()
                self.assertIn("'reopened'", str(cm.exception))
                self.assertIn("start a new run", str(cm.exception))

    def test_older_state_with_a_task_running_in_a_lane_worktree_fails_with_the_fix(self):
        with Run([simple(1), simple(2)]) as r:
            lane = os.path.join(r.repo, ".temper", "lanes", "1")
            self.edit_state(r, 1, status="running", path=lane, branch="temper/lane-1")
            for call in (lambda: tr.next_tasks(r.repo, r.run), lambda: tr.resume(r.repo, r.run)):
                with self.assertRaises(tr.RunError) as cm:
                    call()
                self.assertIn("lane worktree %s" % lane, str(cm.exception))
                self.assertIn("start a new run", str(cm.exception))

    def test_init_status_and_start_carry_no_lane_fields(self):
        with Run([simple(1)]) as r:
            for out in (r.init, tr.status(r.repo, r.run), tr.start_task(r.repo, r.run, 1)):
                self.assertNotIn("lanes", out)
                self.assertNotIn("serial", out)


class FinalReviewRound3Tests(unittest.TestCase):
    """Old lanes whose work is not on the run branch are refused; the CLI turns the review gate on."""

    edit_state = FinalReviewRound2Tests.edit_state

    def lane_commit(self, r, branch="lane-1"):
        """An old lane branch with one commit that is not on the run branch."""
        g(r.repo, "switch", "-q", "-c", branch)
        write(os.path.join(r.repo, "f1.txt"), "lane work\n")
        g(r.repo, "add", "f1.txt")
        g(r.repo, "commit", "-q", "-m", "lane work")
        g(r.repo, "switch", "-q", "run-branch")
        return os.path.join(r.repo, ".temper", "lanes", "1")

    def test_an_old_finished_or_blocked_lane_that_never_landed_is_refused(self):
        for status in ("finished", "blocked"):
            with Run([simple(1), simple(2, depends=[1])]) as r:
                lane = self.lane_commit(r)
                self.edit_state(r, 1, status=status, path=lane, branch="lane-1")
                for call in (lambda: tr.next_tasks(r.repo, r.run), lambda: tr.resume(r.repo, r.run),
                             lambda: tr.status(r.repo, r.run)):
                    with self.assertRaises(tr.RunError) as cm:
                        call()
                    self.assertIn("not on the run branch", str(cm.exception), status)
                    self.assertIn("start a new run", str(cm.exception), status)

    def test_an_old_lane_whose_branch_is_gone_is_refused(self):
        with Run([simple(1), simple(2, depends=[1])]) as r:
            self.edit_state(r, 1, status="finished", path=os.path.join(r.repo, ".temper", "lanes", "1"),
                            branch="lane-gone")
            with self.assertRaises(tr.RunError) as cm:
                tr.next_tasks(r.repo, r.run)
            self.assertIn("start a new run", str(cm.exception))

    def test_an_old_finished_lane_whose_commits_are_on_the_run_branch_loads(self):
        with Run([simple(1), simple(2, depends=[1])]) as r:
            lane = self.lane_commit(r)
            g(r.repo, "merge", "-q", "--ff-only", "lane-1")
            self.edit_state(r, 1, status="finished", path=lane, branch="lane-1")
            self.assertEqual(tr.next_tasks(r.repo, r.run)["start"], [2])
            self.assertEqual(tr.status(r.repo, r.run)["tasks"]["1"]["status"], "finished")

    def cli_init(self, r, *extra):
        run = temper_record.new_run("cli", cwd=r.repo)
        proc = subprocess.run([sys.executable, tr.__file__, "--repo", r.repo, "init", run, "--plan", "docs/plan.md",
                               *extra], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return run

    def test_the_cli_turns_the_review_gate_on_unless_told_not_to(self):
        with Run([simple(1)]) as r:
            self.assertFalse(tr.status(r.repo, r.run)["review_gate"])
            on = self.cli_init(r)
            self.assertTrue(tr.status(r.repo, on)["review_gate"])
            tr.start_task(r.repo, on, 1)
            write(os.path.join(r.repo, "f1.txt"), "one\n")
            tr.run_acceptance(r.repo, on, 1)
            tr.commit_task(r.repo, on, 1, "feat", "one", ["f1.txt"])
            with self.assertRaises(tr.RunError) as cm:
                tr.finish_task(r.repo, on, 1)
            self.assertIn("never reviewed", str(cm.exception))
            off = self.cli_init(r, "--no-review-gate")
            self.assertFalse(tr.status(r.repo, off)["review_gate"])



class RunStartPreflightTests(unittest.TestCase):
    """run-start: no `serial` (no worktree probe); the harness reaches preflight; notes come back."""

    def test_run_start_passes_the_harness_and_returns_notes_not_serial(self):
        seen = []

        def fake(repo, reviewer_cmd, reviewer_health, harness=None):
            seen.append(harness)
            notes = ["re-run setup, or add `.claude/worktrees/` to .gitignore"] if harness == "claude-code" else []
            return {"probes": [], "stop": False, "stop_fixes": [], "alerts": [], "notes": notes,
                    "stale_base": False, "reviewer_run": False, "summary": "git:ok"}

        import temper_models
        models = {"standard": {"model": "m", "effort": "medium"}}
        for harness in ("claude-code", "codex"):
            with temp_git_repo() as repo, mock.patch.object(tr, "_default_preflight", fake), \
                    mock.patch.object(temper_models, "resolve", return_value=models):
                write(os.path.join(repo, ".gitignore"), ".temper/\n")
                run = temper_record.new_run("start", cwd=repo)
                res = tr.start_run(repo, run, 2, "feature", harness)
                self.assertNotIn("serial", res)
                self.assertEqual(bool(res["notes"]), harness == "claude-code")
                self.assertIsNone(res["stop"])
                with open(os.path.join(temper_record.run_dir(run, repo), "preflight.json"), encoding="utf-8") as fh:
                    self.assertNotIn("serial", json.load(fh))
        self.assertEqual(seen, ["claude-code", "codex"])


class CleanupEnv:
    """A main checkout with a bare origin and run checkouts under .claude/worktrees/
    (and .temper/worktrees/); gh is a fake answering from `self.prs`. With
    `subdir`, the main checkout is a repo of its own in that folder of the
    throwaway one (a root whose path has a space, say)."""

    def __init__(self, subdir=None):
        self.subdir = subdir

    def __enter__(self):
        self.cm = temp_git_repo()
        self.root = os.path.realpath(self.cm.__enter__())
        if self.subdir:
            self.root = os.path.join(self.root, self.subdir)
            os.makedirs(self.root)
            g(self.root, "init", "-q")
            for k, v in (("user.name", "Temper Test"), ("user.email", "temper-test@example.invalid"),
                         ("commit.gpgsign", "false")):
                g(self.root, "config", "--local", k, v)
            write(os.path.join(self.root, "README.md"), "# throwaway\n")
            g(self.root, "add", "README.md")
            g(self.root, "commit", "-q", "-m", "initial commit")
        self.bare = tempfile.mkdtemp(prefix="temper-bare-")
        subprocess.run(["git", "init", "-q", "--bare", self.bare], check=True)
        write(os.path.join(self.root, ".gitignore"), ".temper/\n.claude/worktrees/\n")
        g(self.root, "add", ".gitignore")
        g(self.root, "commit", "-q", "-m", "ignore")
        g(self.root, "remote", "add", "origin", self.bare)
        g(self.root, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.prs = {}          # branch -> list of PR dicts, as gh would print them
        self.gh_calls = []
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.bare, ignore_errors=True)
        return self.cm.__exit__(*exc)

    def gh(self, argv, cwd, timeout):
        self.gh_calls.append((list(argv), cwd, timeout))
        branch = argv[argv.index("--head") + 1]
        return 0, json.dumps(self.prs.get(branch, [])), ""

    def checkout(self, slug="done", where=(".claude", "worktrees"), branch=None, live=False, push=True):
        run = temper_record.new_run(slug, cwd=self.root)
        path = os.path.join(self.root, *where, run)
        branch = branch or "temper/pr-%s" % run
        g(self.root, "worktree", "add", "-q", "-b", branch, path, "HEAD")
        write(os.path.join(path, "work-%s.txt" % run), "work\n")
        g(path, "add", ".")
        g(path, "commit", "-q", "-m", "work")
        if push:
            g(path, "push", "-q", "origin", "HEAD:refs/heads/%s" % branch)
        if live:
            write(temper_record.live_path(run, self.root), "")
        return run, os.path.realpath(path), branch, g(path, "rev-parse", "HEAD").strip()

    def merged(self, branch, head, number=7):
        self.prs[branch] = [{"number": number, "state": "MERGED", "headRefOid": head, "url": "u",
                             "isCrossRepository": False}]

    def remote_heads(self):
        return g(self.bare, "for-each-ref", "--format=%(refname:short)").split()

    def local_branches(self):
        return g(self.root, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()

    def run(self, apply=True, **kw):
        return tr.cleanup(self.root, apply=apply, gh=self.gh, **kw)


def entry(res, run):
    return next(c for c in res["checkouts"] if c["run"] == run)


class CleanupTests(unittest.TestCase):
    """temper_run.py cleanup (FL1.7)."""

    def test_merged_run_checkout_and_branches_are_removed(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout()
            e.merged(branch, head)
            res = e.run()
            self.assertFalse(res["skipped"])
            self.assertFalse(os.path.exists(path))
            self.assertNotIn(branch, e.local_branches())
            self.assertNotIn(branch, e.remote_heads())
            c = entry(res, run)
            self.assertEqual(c["state"], "merged")
            self.assertEqual(sorted(c["removed"]), sorted([path, branch, "origin/%s" % branch]))
            self.assertEqual(res["failed"], [])
            self.assertTrue(any("worktree remove" in cmd for cmd in res["commands"]))
            self.assertTrue(any("branch -D %s" % branch in cmd for cmd in res["commands"]))
            self.assertTrue(any("--delete %s" % branch in cmd for cmd in res["commands"]))
            self.assertEqual(len(res["summary"]), 1)
            self.assertIn("removed", res["summary"][0])

    def test_dry_run_by_default_changes_nothing_and_lists_the_commands(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout()
            e.merged(branch, head)
            res = tr.cleanup(e.root, gh=e.gh)
            self.assertFalse(res["apply"])
            self.assertTrue(os.path.isdir(path))
            self.assertIn(branch, e.local_branches())
            self.assertIn(branch, e.remote_heads())
            self.assertEqual(len(res["commands"]), 3)
            self.assertIn("would remove", res["summary"][0])
            self.assertTrue(all(not c["ran"] for c in entry(res, run)["commands"]))

    def test_old_temper_worktrees_checkouts_are_cleaned_too(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout(where=(".temper", "worktrees"))
            e.merged(branch, head)
            e.run()
            self.assertFalse(os.path.exists(path))
            self.assertNotIn(branch, e.local_branches())

    def test_only_run_checkouts_with_a_record_are_considered(self):
        with CleanupEnv() as e:
            others = []
            for name in ("my-own-work", "20261210-agent-ab12"):  # no record for the second
                p = os.path.join(e.root, ".claude", "worktrees", name)
                g(e.root, "worktree", "add", "-q", "-b", "user/%s" % name, p, "HEAD")
                e.merged("user/%s" % name, g(p, "rev-parse", "HEAD").strip())
                others.append(p)
            res = e.run()
            self.assertEqual(res["checkouts"], [])
            self.assertEqual(e.gh_calls, [])
            for p in others:
                self.assertTrue(os.path.isdir(p))

    def test_gh_failure_or_timeout_skips_cleanup(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout()
            e.merged(branch, head)
            for rc, err in ((1, "HTTP 401: Bad credentials"), (124, "timed out after 20s")):
                res = tr.cleanup(e.root, apply=True, gh=lambda argv, cwd, t: (rc, "", err))
                self.assertTrue(res["skipped"])
                self.assertIn(err, res["message"])
                self.assertIn("gh api user", res["message"])
                self.assertIn("run continues", res["message"])
                self.assertEqual(res["commands"], [])
            self.assertTrue(os.path.isdir(path))
            self.assertIn(branch, e.local_branches())

    def test_gh_is_asked_with_a_time_limit(self):
        with CleanupEnv() as e:
            _, _, branch, _ = e.checkout()
            e.run(timeout=5)
            argv, cwd, timeout = e.gh_calls[0]
            self.assertEqual(timeout, 5)
            self.assertEqual(argv[:3], ["gh", "pr", "list"])
            self.assertEqual(argv[argv.index("--head") + 1], branch)

    def test_real_gh_timeout_is_a_failure_not_a_hang(self):
        d = tempfile.mkdtemp(prefix="temper-fakebin-")
        self.addCleanup(shutil.rmtree, d, True)
        write(os.path.join(d, "gh"), "#!/bin/sh\nexec /bin/sleep 10\n")
        os.chmod(os.path.join(d, "gh"), 0o755)
        with CleanupEnv() as e:
            e.checkout()
            with mock.patch.dict(os.environ, {"PATH": d + os.pathsep + os.environ["PATH"]}):
                start = time.time()
                res = tr.cleanup(e.root, apply=True, timeout=1)
            self.assertLess(time.time() - start, 8)
            self.assertTrue(res["skipped"])
            self.assertIn("timed out", res["message"])

    def test_a_live_run_on_the_branch_keeps_everything(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout(live=True)
            e.merged(branch, head)
            res = e.run()
            c = entry(res, run)
            self.assertEqual(c["action"], "keep")
            self.assertIn(run, c["reason"])
            self.assertIn("--outcome abandoned", c["fix"])
            self.assertTrue(os.path.isdir(path))
            self.assertIn(branch, e.local_branches())
            self.assertEqual(res["commands"], [])

    def test_a_live_follow_up_run_on_the_branch_keeps_it(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout()
            e.merged(branch, head)
            follow = temper_record.new_run("follow", cwd=e.root)
            write(temper_record.live_path(follow, e.root), "")
            write(os.path.join(temper_record.run_dir(follow, e.root), "state.json"), json.dumps({"branch": branch}))
            res = e.run()
            self.assertEqual(entry(res, run)["action"], "keep")
            self.assertIn(follow, entry(res, run)["reason"])
            self.assertTrue(os.path.isdir(path))

    def test_a_live_run_on_another_branch_does_not_block(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout()
            e.checkout("other", live=True)
            e.merged(branch, head)
            e.run()
            self.assertFalse(os.path.exists(path))

    def test_uncommitted_changes_keep_the_checkout_and_its_branch(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout()
            e.merged(branch, head)
            write(os.path.join(path, "scratch.txt"), "unsaved\n")
            res = e.run()
            c = entry(res, run)
            self.assertTrue(os.path.isdir(path))
            self.assertIn(path, c["kept"])
            self.assertIn("uncommitted changes", c["fix"])
            self.assertIn(branch, e.local_branches())
            self.assertIn(branch, e.remote_heads())  # remote only goes with the local branch

    def test_the_current_folder_is_kept(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout()
            e.merged(branch, head)
            res = e.run(here=[os.path.join(path, "sub")])
            c = entry(res, run)
            self.assertTrue(os.path.isdir(path))
            self.assertIn("current folder", c["fix"])
            self.assertIn(branch, e.local_branches())

    def test_a_branch_with_later_commits_is_kept_and_named(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout()
            e.merged(branch, head)
            write(os.path.join(path, "later.txt"), "later\n")
            g(path, "add", ".")
            g(path, "commit", "-q", "-m", "later")
            res = e.run()
            c = entry(res, run)
            self.assertFalse(os.path.exists(path))  # the clean checkout still goes
            self.assertIn(branch, e.local_branches())
            self.assertIn(branch, e.remote_heads())
            self.assertIn("commits after", c["branch_note"])
            self.assertIn("git -C %s branch -D %s" % (e.root, branch), c["branch_note"])

    def test_a_remote_branch_with_later_commits_is_kept(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout()
            e.merged(branch, head)
            other = tempfile.mkdtemp(prefix="temper-clone-")
            self.addCleanup(shutil.rmtree, other, True)
            g(other, "clone", "-q", "-b", branch, e.bare, "c")
            clone = os.path.join(other, "c")
            g(clone, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-q",
              "--allow-empty", "-m", "remote later")
            g(clone, "push", "-q", "origin", branch)
            res = e.run()
            c = entry(res, run)
            self.assertNotIn(branch, e.local_branches())
            self.assertIn(branch, e.remote_heads())
            self.assertIn("origin/%s" % branch, c["kept"])
            # the tip check alone keeps it: no push is even tried, so nothing failed
            self.assertIn("commits after", c["remote_note"])
            self.assertFalse([cmd for cmd in res["commands"] if " push " in cmd])
            self.assertEqual(res["failed"], [])

    def later_remote_commit(self, e, branch):
        other = tempfile.mkdtemp(prefix="temper-clone-")
        self.addCleanup(shutil.rmtree, other, True)
        g(other, "clone", "-q", "-b", branch, e.bare, "c")
        clone = os.path.join(other, "c")
        g(clone, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-q",
          "--allow-empty", "-m", "remote later")
        g(clone, "push", "-q", "origin", branch)

    def test_the_lease_keeps_a_remote_branch_that_moves_after_the_tip_check(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout()
            e.merged(branch, head)

            def git(argv, cwd, timeout):
                out = tr._run_tool(argv, cwd, timeout)
                if "ls-remote" in argv:  # someone pushes between the check and the delete
                    self.later_remote_commit(e, branch)
                return out

            res = tr.cleanup(e.root, apply=True, gh=e.gh, git=git)
            c = entry(res, run)
            self.assertIn(branch, e.remote_heads())
            self.assertNotEqual(g(e.bare, "rev-parse", "refs/heads/%s" % branch).strip(), head)
            self.assertIn("origin/%s" % branch, c["kept"])
            self.assertEqual(len(res["failed"]), 1)
            self.assertIn("--force-with-lease=refs/heads/%s:%s" % (branch, head), res["failed"][0]["cmd"])

    def test_a_branch_temper_did_not_make_is_never_deleted(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout(branch="someone/feature")
            e.merged(branch, head)
            res = e.run()
            c = entry(res, run)
            self.assertFalse(os.path.exists(path))
            self.assertIn("someone/feature", e.local_branches())
            self.assertIn("someone/feature", e.remote_heads())
            self.assertIn("not made by temper", c["branch_note"])

    def test_closed_unmerged_open_and_no_pr_are_left_alone(self):
        with CleanupEnv() as e:
            r1, p1, b1, h1 = e.checkout("closed")
            r2, p2, b2, h2 = e.checkout("open")
            r3, p3, b3, h3 = e.checkout("nopr")
            e.prs[b1] = [{"number": 1, "state": "CLOSED", "headRefOid": h1}]
            e.prs[b2] = [{"number": 2, "state": "OPEN", "headRefOid": h2},
                         {"number": 3, "state": "MERGED", "headRefOid": h2}]
            res = e.run()
            for run, path, branch in ((r1, p1, b1), (r2, p2, b2), (r3, p3, b3)):
                self.assertEqual(entry(res, run)["action"], "leave")
                self.assertTrue(os.path.isdir(path))
                self.assertIn(branch, e.local_branches())
            self.assertEqual(res["commands"], [])
            self.assertEqual(len(res["summary"]), 3)

    def test_a_failing_git_command_is_reported_and_the_rest_continue(self):
        with CleanupEnv() as e:
            r1, p1, b1, h1 = e.checkout("one")
            r2, p2, b2, h2 = e.checkout("two")
            e.merged(b1, h1)
            e.merged(b2, h2, number=8)

            def git(argv, cwd, timeout):
                if "worktree" in argv and p1 in argv:
                    return 128, "", "fatal: Operation not permitted"
                return tr._run_tool(argv, cwd, timeout)

            res = tr.cleanup(e.root, apply=True, gh=e.gh, git=git)
            failed = res["failed"]
            self.assertIn("worktree remove %s" % p1, failed[0]["cmd"])
            self.assertIn("Operation not permitted", failed[0]["error"])
            self.assertIn("run it yourself", failed[0]["error"])
            # the branch deletes wait on the removal, listed in order, not dropped
            self.assertEqual(len(failed), 3)
            self.assertIn("branch -D %s" % b1, failed[1]["cmd"])
            self.assertIn("--delete %s" % b1, failed[2]["cmd"])
            for f in failed[1:]:
                self.assertIn("not run", f["error"])
                self.assertIn("failed first", f["error"])
            self.assertFalse(any(c["ran"] for c in entry(res, r1)["commands"][1:]))
            self.assertTrue(os.path.isdir(p1))
            self.assertIn(b1, e.local_branches())
            self.assertIn(b1, e.remote_heads())
            self.assertFalse(os.path.exists(p2))
            self.assertNotIn(b2, e.local_branches())
            # the approved retry runs every listed command in order: nothing is left behind
            for f in failed:
                subprocess.run(shlex.split(f["cmd"]), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertFalse(os.path.exists(p1))
            self.assertNotIn(b1, e.local_branches())
            self.assertNotIn(b1, e.remote_heads())

    def test_a_failed_local_branch_delete_holds_back_the_remote_delete(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout()
            e.merged(branch, head)

            def git(argv, cwd, timeout):
                if "branch" in argv and "-D" in argv:
                    return 1, "", "error: injected"
                return tr._run_tool(argv, cwd, timeout)

            res = tr.cleanup(e.root, apply=True, gh=e.gh, git=git)
            self.assertFalse(os.path.exists(path))
            self.assertEqual([("branch -D" in f["cmd"], "--delete" in f["cmd"]) for f in res["failed"]],
                             [(True, False), (False, True)])
            self.assertIn("not run", res["failed"][1]["error"])
            self.assertIn(branch, e.remote_heads())

    def test_a_failed_ls_remote_still_lists_the_remote_delete_after_it(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout()
            e.merged(branch, head)

            def git(argv, cwd, timeout):
                if "ls-remote" in argv:
                    return 128, "", "fatal: proxy refused the connection"
                return tr._run_tool(argv, cwd, timeout)

            res = tr.cleanup(e.root, apply=True, gh=e.gh, git=git)
            self.assertFalse(os.path.exists(path))
            self.assertNotIn(branch, e.local_branches())
            self.assertIn(branch, e.remote_heads())
            failed = res["failed"]
            self.assertEqual(len(failed), 2)
            self.assertIn("ls-remote", failed[0]["cmd"])
            self.assertIn("proxy refused", failed[0]["error"])
            self.assertIn("--force-with-lease=refs/heads/%s:%s" % (branch, head), failed[1]["cmd"])
            self.assertIn("--delete %s" % branch, failed[1]["cmd"])
            self.assertIn("not run", failed[1]["error"])
            self.assertFalse(entry(res, run)["commands"][-1]["ran"])
            self.assertIn("origin/%s" % branch, entry(res, run)["kept"])
            # the approved retry runs every listed command in order: the remote branch goes too
            for f in failed:
                subprocess.run(shlex.split(f["cmd"]), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertNotIn(branch, e.remote_heads())

    def test_fork_prs_with_the_same_branch_name_are_ignored(self):
        with CleanupEnv() as e:
            r1, p1, b1, h1 = e.checkout("blocked")
            r2, p2, b2, h2 = e.checkout("closed")
            fork = {"headRefOid": "f" * 40, "url": "u", "isCrossRepository": True}
            # an outsider's open fork PR must not hold back cleanup of the merged one
            e.prs[b1] = [dict(fork, number=9, state="OPEN"),
                         {"number": 7, "state": "MERGED", "headRefOid": h1, "url": "u", "isCrossRepository": False}]
            # a merged fork PR must not make the user's closed, unmerged one look merged
            e.prs[b2] = [dict(fork, number=10, state="MERGED"),
                         {"number": 8, "state": "CLOSED", "headRefOid": h2, "url": "u", "isCrossRepository": False}]
            res = e.run()
            self.assertEqual((entry(res, r1)["pr"], entry(res, r1)["state"]), (7, "merged"))
            self.assertFalse(os.path.exists(p1))
            self.assertEqual((entry(res, r2)["pr"], entry(res, r2)["action"]), (8, "leave"))
            self.assertTrue(os.path.isdir(p2))
            argv = e.gh_calls[0][0]
            self.assertIn("isCrossRepository", argv[argv.index("--json") + 1].split(","))

    def test_fix_commands_are_quoted_for_a_root_with_spaces(self):
        def named(text):
            return shlex.split(text.rsplit("`", 2)[1])

        with CleanupEnv(subdir="my repo; x") as e:
            r1, p1, b1, h1 = e.checkout("here")
            r2, p2, b2, h2 = e.checkout("dirty")
            r3, p3, b3, h3 = e.checkout("later")
            for b, h in ((b1, h1), (b2, h2), (b3, h3)):
                e.merged(b, h)
            write(os.path.join(p2, "scratch.txt"), "unsaved\n")
            write(os.path.join(p3, "later.txt"), "later\n")
            g(p3, "add", ".")
            g(p3, "commit", "-q", "-m", "later")
            res = e.run(apply=False, here=[p1])
            for run, path in ((r1, p1), (r2, p2)):
                self.assertEqual(named(entry(res, run)["fix"]), ["git", "-C", e.root, "worktree", "remove", path])
            self.assertEqual(named(entry(res, r3)["branch_note"]), ["git", "-C", e.root, "branch", "-D", b3])

    def test_dry_run_never_lists_a_kept_checkouts_branch_for_deletion(self):
        with CleanupEnv() as e:
            r1, p1, b1, h1 = e.checkout("dirty")
            r2, p2, b2, h2 = e.checkout("here")
            e.merged(b1, h1)
            e.merged(b2, h2, number=8)
            write(os.path.join(p1, "scratch.txt"), "unsaved\n")
            res = e.run(apply=False, here=[p2])
            for run, path, branch in ((r1, p1, b1), (r2, p2, b2)):
                c = entry(res, run)
                self.assertNotIn(branch, c["removed"])
                self.assertNotIn("origin/%s" % branch, c["removed"])
                self.assertIn(branch, c["kept"])
                self.assertFalse([cmd for cmd in res["commands"] if branch in cmd])
                self.assertTrue(os.path.isdir(path))

    def test_a_symlink_named_for_a_run_is_never_a_candidate(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout(where=(".temper", "worktrees"))
            e.merged(branch, head)
            link_dir = os.path.join(e.root, ".claude", "worktrees")
            os.makedirs(link_dir, exist_ok=True)
            other = temper_record.new_run("linked", cwd=e.root)
            os.symlink(path, os.path.join(link_dir, other))
            res = e.run(apply=False)
            self.assertEqual([c["run"] for c in res["checkouts"]], [run])
            self.assertEqual(entry(res, run)["path"], os.path.realpath(path))

    def test_cli_prints_json_and_exits_0_when_gh_fails(self):
        d = tempfile.mkdtemp(prefix="temper-fakebin-")
        self.addCleanup(shutil.rmtree, d, True)
        write(os.path.join(d, "gh"), "#!/bin/sh\necho 'not logged in' >&2\nexit 1\n")
        os.chmod(os.path.join(d, "gh"), 0o755)
        script = os.path.join(os.path.dirname(HERE), "scripts", "temper_run.py")
        with CleanupEnv() as e:
            e.checkout()
            proc = subprocess.run([sys.executable, script, "--repo", e.root, "cleanup", "--apply"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                                  env=dict(os.environ, PATH=d + os.pathsep + os.environ["PATH"]))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertTrue(out["skipped"])
            self.assertIn("not logged in", out["message"])



TC_LINES = "- **Tests:** it works\n- **Test changes:**\n  - delete: `tests/a.py::test_x`\n  - rewrite: `tests/a.py::TestK`"


def with_extra(tasks, extra, task_id=1):
    """plan_text (or a plan text) with extra field lines (Test changes, Subset) in one task."""
    text = tasks if isinstance(tasks, str) else plan_text(tasks)
    head, tail = text.split("## Task %d:" % task_id, 1)
    return head + "## Task %d:" % task_id + tail.replace("- **Tests:** it works", extra, 1)


class DeclaredTestsTests(unittest.TestCase):
    def _gear1_repo(self, repo):
        write(os.path.join(repo, ".gitignore"), ".temper/\n")
        g(repo, "add", ".gitignore")
        g(repo, "commit", "-q", "-m", "ignore")
        g(repo, "switch", "-q", "-c", "run-branch")

    def test_init_refuses_test_changes_at_gear_1_and_accepts_them_at_gear_2(self):
        with temp_git_repo() as repo:
            repo = os.path.realpath(repo)
            self._gear1_repo(repo)
            plan = with_extra([simple(1)], TC_LINES)
            run = temper_record.new_run("typo", cwd=repo)
            path = ".temper/plan-%s.md" % run
            write(os.path.join(repo, path), plan)
            with self.assertRaises(tr.RunError) as cm:
                tr.init_run(repo, run, path, gear=1)
            self.assertIn("gear 1 run declares none", str(cm.exception))
            self.assertIn("gear 2 or 3", str(cm.exception))
            self.assertFalse(os.path.exists(os.path.join(temper_record.run_dir(run, repo), "state.json")))
            tr.init_run(repo, run, path, gear=2)

    def test_amend_plan_adding_test_changes_needs_an_escalate_at_gear_1(self):
        with temp_git_repo() as repo:
            repo = os.path.realpath(repo)
            self._gear1_repo(repo)
            run = temper_record.new_run("typo", cwd=repo)
            path = "docs/plan.md"
            gear1 = lambda t: t.replace("- **Spec:** [build#BU5]", "- **Spec:** none (gear 1)")
            write(os.path.join(repo, path), gear1(plan_text([simple(1)])))
            g(repo, "add", path)
            g(repo, "commit", "-q", "-m", "plan")
            tr.init_run(repo, run, path, gear=1)
            write(os.path.join(repo, path), gear1(with_extra([simple(1)], TC_LINES)))
            g(repo, "commit", "-q", "-am", "plan: test changes")
            with self.assertRaises(tr.RunError) as cm:
                tr.amend_plan(repo, run, path, "need a test change")
            self.assertIn("record the escalation to gear 2", str(cm.exception))
            temper_record.append_event(run, {"ev": "escalate", "from": "1", "to": "2", "reason": "spec"}, cwd=repo)
            tr.amend_plan(repo, run, path, "need a test change")
            ev = events(repo, run, "plan.amend")[-1]
            self.assertEqual(ev["tests"], ["task 1 delete: tests/a.py::test_x", "task 1 rewrite: tests/a.py::TestK"])

    def test_first_pin_is_kept_and_plan_amend_lists_what_the_new_pin_adds(self):
        t1, t2 = simple(1), simple(2)
        first = with_extra([t1, t2], TC_LINES)
        with Run([t1, t2]) as r:
            self.assertTrue(os.path.exists(os.path.join(temper_record.run_dir(r.run, r.repo), "plan-first.md")))
        with temp_git_repo() as repo:
            repo = os.path.realpath(repo)
            self._gear1_repo(repo)
            run = temper_record.new_run("feat", cwd=repo)
            write(os.path.join(repo, "docs/plan.md"), first)
            g(repo, "add", "docs/plan.md")
            g(repo, "commit", "-q", "-m", "plan")
            tr.init_run(repo, run, "docs/plan.md", gear=3)
            rd = temper_record.run_dir(run, repo)

            def read(name):
                with open(os.path.join(rd, name), encoding="utf-8") as fh:
                    return fh.read()
            self.assertEqual(read("plan-first.md"), first)
            self.assertEqual(tr.declared_since_first_pin(repo, run), {"tests": [], "subset": []})
            # amendment 1: one more entry in task 1, a Subset on task 2
            second = with_extra([t1, t2], TC_LINES + "\n  - delete: `tests/c.py`")
            second = with_extra(second, "- **Tests:** it works\n- **Subset:** too slow", 2)
            write(os.path.join(repo, "docs/plan.md"), second)
            g(repo, "commit", "-q", "-am", "amend 1")
            tr.amend_plan(repo, run, "docs/plan.md", "one")
            ev = events(repo, run, "plan.amend")[-1]
            self.assertEqual(ev["tests"], ["task 1 delete: tests/c.py"])
            self.assertEqual(ev["subset"], [2])
            self.assertEqual(read("plan-first.md"), first)
            # amendment 2 changes nothing declared: the event lists nothing, the first-pin comparison still does
            write(os.path.join(repo, "docs/plan.md"), second.replace("fixture", "fixture two"))
            g(repo, "commit", "-q", "-am", "amend 2")
            tr.amend_plan(repo, run, "docs/plan.md", "two")
            ev = events(repo, run, "plan.amend")[-1]
            self.assertNotIn("tests", ev)
            self.assertNotIn("subset", ev)
            self.assertEqual(read("plan-first.md"), first)
            self.assertEqual(tr.declared_since_first_pin(repo, run),
                             {"tests": ["task 1 delete: tests/c.py"], "subset": [2]})
            # resume's re-pin of a committed plan edit keeps the first pin
            write(os.path.join(repo, "docs/plan.md"), second.replace("fixture", "fixture three"))
            g(repo, "commit", "-q", "-am", "edit 3")
            tr.resume(repo, run)
            self.assertEqual(read("plan-first.md"), first)
            self.assertEqual(tr.declared_since_first_pin(repo, run)["subset"], [2])

    def test_a_first_pin_or_current_pin_changed_outside_temper_is_an_error(self):
        with Run([simple(1)]) as r:
            rd = temper_record.run_dir(r.run, r.repo)
            with open(os.path.join(rd, "plan-first.md"), "a", encoding="utf-8") as fh:
                fh.write("\n<!-- edited -->\n")
            with self.assertRaises(tr.RunError) as cm:
                tr.declared_since_first_pin(r.repo, r.run)
            self.assertIn("sha256", str(cm.exception))
            self.assertIn("git show %s:docs/plan.md" % r.base, str(cm.exception))
        with Run([simple(1)]) as r:
            rd = temper_record.run_dir(r.run, r.repo)
            with open(os.path.join(rd, "plan.md"), "a", encoding="utf-8") as fh:
                fh.write("\n<!-- edited -->\n")
            with self.assertRaises(tr.RunError) as cm:
                tr.declared_since_first_pin(r.repo, r.run)
            self.assertIn("amend-plan", str(cm.exception))

    def test_declared_since_first_pin_is_empty_without_a_first_pin_copy(self):
        with Run([simple(1)]) as r:  # a run an older temper started: no first pin, none recorded in state
            os.remove(os.path.join(temper_record.run_dir(r.run, r.repo), "plan-first.md"))
            with tr._locked(r.repo, r.run) as st:
                st.pop("plan_first_sha256")
            self.assertEqual(tr.declared_since_first_pin(r.repo, r.run), {"tests": [], "subset": []})

    def test_a_missing_first_pin_the_state_recorded_is_an_error(self):
        with Run([simple(1)]) as r:
            os.remove(os.path.join(temper_record.run_dir(r.run, r.repo), "plan-first.md"))
            with self.assertRaises(tr.RunError) as cm:
                tr.declared_since_first_pin(r.repo, r.run)
            self.assertIn("cannot be read", str(cm.exception))
            self.assertIn("git show %s:docs/plan.md" % r.base, str(cm.exception))


UNIT_TESTS = (
    "import unittest\n\n\n"
    "class T(unittest.TestCase):\n"
    "    def test_a(self):\n"
    "        self.assertEqual(1, 1)\n"
    "        self.assertEqual(2, 2)\n\n"
    "    def test_b(self):\n"
    "        self.assertEqual(3, 3)\n"
)
UNIT_FILE = "tests/test_u.py"


class UnitAckTests(unittest.TestCase):
    """RV8.3 in the run: acknowledgements carry forward by unit, counted; the first scan
    with open flags after a tamper-ack is always recorded."""

    def run_with(self, tasks):
        return Run(tasks, files={UNIT_FILE: UNIT_TESTS})

    def scan(self, r, task):
        return tr.tamper_check(r.repo, r.run, task)

    def test_issue_16_an_ack_holds_until_its_test_changes(self):
        with self.run_with([simple(1, files=[UNIT_FILE])]) as r:
            tr.start_task(r.repo, r.run, 1)
            acked = UNIT_TESTS.replace("(1, 1)", "(1, 10)").replace("(2, 2)", "(2, 20)")
            r.do(1, {UNIT_FILE: acked})
            first = self.scan(r, 1)
            self.assertEqual([f["test"] for f in first["flags"]], ["test_a", "test_a"])
            tr.tamper_ack(r.repo, r.run, 1, "the spec changed both values")
            # a later commit edits a different test in the same file: neither flag comes back
            r.do(1, {UNIT_FILE: acked.replace("(3, 3)", "(3, 30)")})
            res = self.scan(r, 1)
            self.assertEqual([f["test"] for f in res["flags"]], ["test_b"])
            self.assertEqual(res["acknowledged"], 2)
            tr.tamper_ack(r.repo, r.run, 1, "and test_b's")
            # an assertion added inside test_a changes its unit: both flags are raised again
            r.do(1, {UNIT_FILE: acked.replace("(3, 3)", "(3, 30)").replace(
                "(2, 20)\n", "(2, 20)\n        self.assertEqual(5, 5)\n")})
            res = self.scan(r, 1)
            self.assertEqual([f["test"] for f in res["flags"]], ["test_a", "test_a"])
            self.assertEqual(res["acknowledged"], 1)

    def test_the_first_flagged_scan_after_an_ack_is_always_recorded(self):
        with self.run_with([simple(1, files=[UNIT_FILE])]) as r:
            tr.start_task(r.repo, r.run, 1)
            # test_a's two values change; a new test right below repeats `assertEqual(2, 2)`, so
            # git keeps that line as context and shows only one of test_a's lines as changed
            acked = UNIT_TESTS.replace("(1, 1)", "(1, 10)").replace("(2, 2)", "(2, 20)")
            repeat = "    def test_new(self):\n        self.assertEqual(2, 2)\n\n"
            r.do(1, {UNIT_FILE: acked.replace("    def test_b", repeat + "    def test_b")})
            first = self.scan(r, 1)
            self.assertEqual([f["test"] for f in first["flags"]], ["test_a"])
            self.assertEqual(len(events(r.repo, r.run, "tamper")), 1)
            self.scan(r, 1)  # the same open flags and counts: not recorded again
            self.assertEqual(len(events(r.repo, r.run, "tamper")), 1)
            tr.tamper_ack(r.repo, r.run, 1, "the spec changed the first value")
            # the new test goes: test_a is exactly as accepted, but now shows two flags
            r.do(1, {UNIT_FILE: acked})
            res = self.scan(r, 1)
            self.assertEqual([f["id"] for f in res["flags"]], [first["flags"][0]["id"]])
            self.assertEqual((res["acknowledged"], res["counts"]), (1, first["counts"]))
            t = events(r.repo, r.run, "tamper")
            self.assertEqual(len(t), 2)  # the same open set as the last recorded scan, recorded
            self.assertEqual([f["id"] for f in t[-1]["flags"]], [first["flags"][0]["id"]])
            self.scan(r, 1)
            self.assertEqual(len(events(r.repo, r.run, "tamper")), 2)
            tr.tamper_ack(r.repo, r.run, 1, "and the second")
            self.assertFalse(self.scan(r, 1)["open"])
            self.assertFalse(self.scan(r, 1)["open"])
            self.assertEqual([e["kind"] for e in events(r.repo, r.run, "tamper")][2:], ["clean", "clean"])

    def test_the_final_scan_counts_each_tasks_acks_against_the_unit_as_it_now_stands(self):
        with self.run_with([simple(1, files=[UNIT_FILE]), simple(2, files=[UNIT_FILE], depends=[1])]) as r:
            tr.start_task(r.repo, r.run, 1)
            one = UNIT_TESTS.replace("(1, 1)", "(1, 10)")
            r.do(1, {UNIT_FILE: one})
            self.assertEqual(len(self.scan(r, 1)["flags"]), 1)
            tr.tamper_ack(r.repo, r.run, 1, "task 1's value")
            tr.finish_task(r.repo, r.run, 1)
            tr.start_task(r.repo, r.run, 2)
            two = one.replace("(2, 2)", "(2, 20)")
            r.do(2, {UNIT_FILE: two})
            res = self.scan(r, 2)
            self.assertEqual([f["test"] for f in res["flags"]], ["test_a"])
            tr.tamper_ack(r.repo, r.run, 2, "task 2's value")
            tr.finish_task(r.repo, r.run, 2)
            # test_a changed after task 1's ack: of its 2 flags, task 2's ack covers 1
            final = self.scan(r, "final")
            self.assertEqual([f["test"] for f in final["flags"]], ["test_a"])
            self.assertEqual(final["acknowledged"], 1)
            tr.tamper_ack(r.repo, r.run, "final", "both values changed with the spec")
            self.assertFalse(self.scan(r, "final")["open"])
            # a change from a commit outside any task scan is raised
            write(os.path.join(r.repo, UNIT_FILE), two.replace("(3, 3)", "(3, 30)").replace("(2, 20)", "(2, 21)"))
            tr.commit_task(r.repo, r.run, "final", "fix", "final fix", [UNIT_FILE])
            final = self.scan(r, "final")
            self.assertEqual(sorted(f["test"] for f in final["flags"]), ["test_a", "test_a", "test_b"])

    def test_acks_with_line_based_identities_are_raised_again_once(self):
        import hashlib
        with self.run_with([simple(1, files=[UNIT_FILE])]) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {UNIT_FILE: UNIT_TESTS.replace("(1, 1)", "(1, 10)")})
            self.assertTrue(self.scan(r, 1)["open"])
            tr.tamper_ack(r.repo, r.run, 1, "the spec changed it")
            # the state an older temper left: the ack holds the earlier line-by-line identity
            text = "        self.assertEqual(1, 1)\n        self.assertEqual(1, 10)"
            parts = ("edited-assertion", UNIT_FILE, "test_a", " ".join(text.split()), "T")
            line_id = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16]
            path = os.path.join(temper_record.run_dir(r.run, r.repo), "state.json")
            with open(path, encoding="utf-8") as fh:
                st = json.load(fh)
            st["tasks"]["1"]["tamper_acked"] = [line_id]
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(st, fh)
            res = self.scan(r, 1)
            self.assertEqual([f["test"] for f in res["flags"]], ["test_a"])
            tr.tamper_ack(r.repo, r.run, 1, "accepted again")
            self.assertFalse(self.scan(r, 1)["open"])


if __name__ == "__main__":
    unittest.main()
