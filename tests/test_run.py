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

import temper_pr  # noqa: E402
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
    out += ["## Decisions made while planning", "", "- none", ""]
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
        self.run = temper_record.new_run("fixture", cwd=self.repo, harness="codex")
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

    # a scripted reviewer: a verdict with `bugs` defects that matter, disposed and recorded
    def review(self, task, round_, bugs):
        tr.dispose_review(self.repo, self.run, task, {"findings": [_found("bug %d" % n) for n in range(bugs)]})
        return tr.reviewed(self.repo, self.run, task, round_)

    def dispatched(self, task, role, outcome="ok"):
        temper_record.append_event(self.run, {"ev": "dispatch", "task": task, "role": role, "outcome": outcome},
                                   cwd=self.repo)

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
            run = temper_record.new_run("again", cwd=r.repo, harness="codex")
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
            first = r.review(1, 1, 1)
            self.assertTrue(first["fix_round"])
            self.assertIsNone(first["blocker"])
            second = r.review(1, 2, 1)
            self.assertIn("review cap", second["blocker"])
            self.assertEqual(tr.status(r.repo, r.run)["tasks"]["1"]["status"], "blocked")
            self.assertEqual([e["task"] for e in events(r.repo, r.run, "blocker")], [1])

    def test_review_passing_in_round_two_is_not_a_blocker(self):
        with Run([simple(1)]) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            self.assertIsNone(r.review(1, 2, 0)["blocker"])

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
            r.review(1, 1, 2)
            r.review(1, 2, 2)  # open blocker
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

    def test_resume_after_a_failed_dispatch_clears_the_stalled_workers_edits(self):
        # BU5.2, BU8.3: the stopped worker's edits are saved as a patch and cleared,
        # and the task stays running so a fresh worker can continue it
        with Run([simple(1)]) as r:
            tr.start_task(r.repo, r.run, 1)
            write(os.path.join(r.repo, "f1.txt"), "half done\n")
            self.assertEqual(tr.dispatch_failed(r.repo, r.run, 1, "timeout")["action"], "retry")
            res = tr.resume(r.repo, r.run)
            self.assertEqual(len(res["saved"]), 1)
            with open(os.path.join(r.repo, res["saved"][0])) as fh:
                self.assertIn("half done", fh.read())
            self.assertEqual(g(r.repo, "status", "--porcelain"), "")
            self.assertEqual(res["resume"], [1])
            self.assertEqual(tr.next_tasks(r.repo, r.run)["running"], [1])

class InitTests(unittest.TestCase):
    def test_init_refuses_a_dirty_tree_and_a_missing_ignore_rule(self):
        with temp_git_repo() as repo:
            write(os.path.join(repo, "docs/plan.md"), plan_text([simple(1)]))
            g(repo, "add", "docs/plan.md")
            g(repo, "commit", "-q", "-m", "plan")
            g(repo, "switch", "-q", "-c", "run-branch")
            run = temper_record.new_run("x", cwd=repo, harness="codex")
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
            run = temper_record.new_run("typo", cwd=repo, harness="codex")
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
                run = temper_record.new_run("x", cwd=wt, harness="codex")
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
            run = temper_record.new_run("x", cwd=repo, harness="codex")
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
            res = r.review(1, 2, 1)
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
                         lambda: tr.reviewed(r.repo, r.run, 1, 1)):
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
            r.review(1, 1, 1)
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
            run = temper_record.new_run("x", cwd=repo, harness="codex")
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
                          "severity": "low", "summary": summary, "matters": "no", "reason": "cosmetic",
                          "security": False, "human_action": False,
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
        v["findings"][0].update(effect="behaviour", matters="must-do", reason="the spec requires it")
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
            run = temper_record.new_run("follow", cwd=repo, harness="codex")
            temper_record.append_event(run, {"ev": "run.start", "gear": 2, "class": "follow-up",
                                             "harness": "claude"}, cwd=repo)
            tr.init_run(repo, run, "docs/plan.md", gear=2)
            self.assertEqual(tr.status(repo, run)["merge_base"], mb)
            self.assertNotEqual(tr.status(repo, run)["base"], mb)
            verdict = {"findings": [{"location": "earlier.py:2", "evidence": {"quote": "return None  # bug",
                                                                              "trigger": "always"},
                                     "effect": "behaviour", "severity": "medium", "summary": "f returns None",
                                     "matters": "must-do", "reason": "the spec requires a value",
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
            run = temper_record.new_run("adopt", cwd=repo, harness="codex")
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


def _found(summary, loc="f1.txt:1", quote="one", **fields):
    v = _style(loc, quote, summary)["findings"][0]
    v.update(matters="must-do", reason="the spec requires it")
    v.update(fields)
    return v


class FinalRoundTests(unittest.TestCase):
    """RV7: final review rounds are counted per PR; after round 2 the user decides."""

    def commit(self, r, text):
        write(os.path.join(r.repo, "f1.txt"), text)
        return tr.commit_task(r.repo, r.run, "final", "fix", "fix", ["f1.txt"])["sha"]

    def review(self, r, *findings, reviewer="main", run=None):
        return tr.dispose_review(r.repo, run or r.run, "final", {"findings": list(findings)}, reviewer=reviewer)

    def show(self, r, **kw):
        return tr.final_round(r.repo, r.run, **kw)

    def two_rounds(self, r, *findings):
        self.commit(r, "one\n")
        self.review(r, _found("bug one"))
        self.commit(r, "one\ntwo\n")
        self.review(r, *findings)

    def test_a_round_is_one_commit_however_many_reviewers_ran(self):
        with Run([simple(1)]) as r:
            self.assertEqual(self.show(r)["rounds"], 0)
            self.commit(r, "one\n")
            for reviewer in tr.FINAL_REVIEWERS:
                self.review(r, _found("bug one"), reviewer=reviewer)
            out = self.show(r)
            self.assertEqual((out["rounds"], out["open"], out["stop"]), (1, ["bug one (f1.txt:1)"], None))
            self.review(r, _found("bug one"))  # the same commit again is no new round
            self.assertEqual(self.show(r)["rounds"], 1)
            self.commit(r, "one\ntwo\n")  # after round 1 a fix needs nobody's yes
            self.review(r)
            self.assertEqual(self.show(r)["rounds"], 2)

    def test_the_stop_waits_for_every_reviewer_and_asks_again_for_a_new_finding(self):
        with Run([simple(1)]) as r:
            self.commit(r, "one\n")
            self.review(r, _found("bug one"))
            self.review(r, reviewer="security")
            self.commit(r, "one\ntwo\n")
            self.review(r, _found("bug one"))
            out = self.show(r)
            self.assertEqual((out["rounds"], out["waiting"], out["stop"]), (2, ["security"], None))
            with self.assertRaises(tr.RunError) as cm:
                self.show(r, answer="ship", recommended="ship")
            self.assertIn("security", str(cm.exception))
            self.review(r, reviewer="security")
            stop = self.show(r)["stop"]
            self.assertEqual(stop["options"], ["ship", "cut", "rethink"])
            self.assertIsNone(self.show(r, answer="ship", recommended="cut", wait=5)["stop"])
            ev = events(r.repo, r.run, "stop")[-1]
            self.assertEqual((ev["recommended"], ev["answer"], ev["matched"], ev["wait"]), ("cut", "ship", False, 5))
            self.assertIn("2 round(s), 1 to fix", ev["condition"])
            self.assertEqual([e["summary"] for e in events(r.repo, r.run, "blocker")], ["bug one (f1.txt:1)"])
            self.review(r, reviewer="second-family")  # nothing new: the answer still holds
            self.assertEqual(self.show(r)["answer"], "ship")
            self.review(r, _found("bug two"), reviewer="second-family")
            self.assertTrue(self.show(r)["stop"])

    def test_a_reviewer_that_cannot_run_is_named_and_does_not_hold_the_stop(self):
        for name in ("security", "second-family"):
            with self.subTest(absent=name), Run([simple(1)]) as r:
                self.commit(r, "one\n")
                self.review(r, _found("bug one"))
                self.review(r, _found("bug two"), reviewer=name)
                self.commit(r, "one\ntwo\n")
                self.review(r, _found("bug one"))
                self.assertEqual(self.show(r)["waiting"], [name])  # not said to be absent: still waited for
                out = self.show(r, absent=[name])
                self.assertEqual((out["waiting"], out["absent"]), ([], [name]))
                self.assertEqual(sorted(out["open"]), ["bug one (f1.txt:1)", "bug two (f1.txt:1)"])
                self.assertTrue(out["stop"])
                self.show(r, answer="round", recommended="cut")
                self.commit(r, "one\nthree\n")
                self.review(r)
                out = self.show(r)  # absent on one commit only: waited for again on the next
                self.assertEqual((out["waiting"], out["absent"], out["stop"]), ([name], [], None))
                self.review(r, reviewer=name)
                self.assertEqual(self.show(r, absent=[name])["absent"], [])  # it did report

    def test_a_real_fork_is_open_until_it_is_resolved_or_shipped(self):
        with Run([simple(1)]) as r:
            self.two_rounds(r, _found("anyone can read it", security=True, breaks_relied_behaviour=True))
            self.assertEqual(self.show(r)["open"], ["anyone can read it (f1.txt:1)"])
            self.assertTrue(self.show(r)["stop"])
            self.show(r, answer="ship", recommended="ship")
            self.assertEqual([e["summary"] for e in events(r.repo, r.run, "blocker")],
                             ["anyone can read it (f1.txt:1)"])

    def test_a_ship_covers_one_commit_and_the_reviewers_absent_then(self):
        with Run([simple(1)], gear=1) as r:
            self.commit(r, "one\n")
            self.review(r, _found("bug one", security=True), reviewer="security")
            self.assertEqual(self.show(r, answer="ship", recommended="ship")["answer"], "ship")
            write(os.path.join(r.repo, "docs/temper/x.md"), "x\n")
            tr.commit_task(r.repo, r.run, "docs", "docs", "doc-sync", ["docs/temper/x.md"])
            self.assertEqual(self.show(r)["answer"], "ship")  # doc-sync needs no final review
            self.commit(r, "one\ntwo\n")
            self.assertIsNone(self.show(r)["answer"])
            self.assertIsNone(self.show(r, absent=["security"])["answer"])
            self.show(r, answer="ship", recommended="ship")
            self.assertIn("the security final reviewer could not run on the latest commit",
                          [e["summary"] for e in events(r.repo, r.run, "blocker")])

    def test_a_reviewer_absent_after_a_yes_asks_again(self):
        with Run([simple(1)], gear=1) as r:
            self.commit(r, "one\n")
            self.review(r, _found("bug one"), reviewer="security")
            self.commit(r, "one\ntwo\n")
            self.review(r, _found("bug one"), reviewer="security")
            self.show(r, answer="round", recommended="cut")
            self.commit(r, "one\nthree\n")
            self.assertEqual(self.show(r)["answer"], "round")  # the yes allows the fix commits of its round
            self.assertTrue(self.show(r, absent=["security"])["stop"])
            self.show(r, answer="round", recommended="cut")
            self.commit(r, "one\nfour\n")
            self.assertTrue(self.show(r, absent=["security"])["stop"])

    def test_a_run_with_no_final_reviewer_can_record_an_answer_at_round_0(self):
        with Run([simple(1)], gear=1) as r:
            self.commit(r, "one\n")
            out = self.show(r, failed=["ci"])
            self.assertEqual((out["rounds"], out["waiting"], out["open"]), (0, [], ["a CI command fails"]))
            self.assertEqual(out["growth"], {"now": {"added": 1, "removed": 0}, "first_review": None})
            self.assertEqual(self.show(r, answer="round", recommended="cut")["answer"], "round")
            self.commit(r, "one\ntwo\n")
            self.show(r, failed=["ci"])
            self.assertEqual(self.show(r, answer="ship", recommended="ship")["answer"], "ship")
            self.assertEqual([e["summary"] for e in events(r.repo, r.run, "blocker")], ["a CI command fails"])

    def test_the_main_reviewer_cannot_be_absent(self):
        with Run([simple(1)]) as r:
            proc = subprocess.run([sys.executable, tr.__file__, "--repo", r.repo, "final-round", r.run, "--absent",
                                   "main"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("invalid choice: 'main'", proc.stderr)

    def test_what_is_deferred_or_advisory_never_stops(self):
        with Run([simple(1)]) as r:
            self.two_rounds(r, _found("old problem", "README.md:1", "# throwaway"), _found("nit", matters="no"),
                            _found("made up", quote="nowhere in this file"))
            out = self.show(r)
            self.assertEqual((out["rounds"], out["open"], out["stop"]), (2, [], None))

    def test_a_yes_covers_one_round(self):
        for answer in ("round", "cut", "rethink"):
            with self.subTest(answer=answer), Run([simple(1)]) as r:
                self.two_rounds(r, _found("bug one"))
                with self.assertRaises(tr.RunError) as cm:
                    self.commit(r, "one\nthree\n")
                self.assertIn("final-round %s" % r.run, str(cm.exception))
                with self.assertRaises(tr.RunError):  # every answer names what was recommended
                    self.show(r, answer=answer)
                self.show(r, answer=answer, recommended="cut")
                self.commit(r, "one\nthree\n")
                self.review(r, _found("bug one"))
                self.assertTrue(self.show(r)["stop"])
                with self.assertRaises(tr.RunError):
                    self.commit(r, "one\nfour\n")
                self.show(r, answer="ship", recommended="ship")  # ship is not a yes to another fix
                with self.assertRaises(tr.RunError):
                    self.commit(r, "one\nfour\n")

    def test_failed_checks_and_tamper_flags_go_through_the_same_stop(self):
        with Run([simple(1)], files={"tests/test_a.py": "def test_a():\n    assert 1 == 1\n"}) as r:
            self.two_rounds(r)
            self.assertIsNone(self.show(r)["stop"])
            self.assertEqual(self.show(r, failed=["suite", "audit"])["open"],
                             ["the full test suite fails", "the dependency audit fails"])
            self.assertTrue(self.show(r)["stop"])  # remembered until the checks pass or the code changes
            self.assertIsNone(self.show(r, failed=["none"])["stop"])
            self.show(r, failed=["ci"])
            self.show(r, answer="round", recommended="cut")
            write(os.path.join(r.repo, "tests/test_a.py"), "def test_a():\n    assert 1\n")
            tr.commit_task(r.repo, r.run, "final", "fix", "weaken", ["tests/test_a.py"])
            self.assertTrue(tr.tamper_check(r.repo, r.run, "final")["open"])
            self.assertIsNone(self.show(r)["stop"])  # its review has not run yet
            self.review(r)
            out = self.show(r)
            self.assertEqual((out["rounds"], out["open"]), (3, ["the final tamper scan has open flags"]))
            self.assertTrue(out["stop"])
            tr.tamper_ack(r.repo, r.run, "final", "the spec changed it")
            self.assertIsNone(self.show(r)["stop"])

    def test_the_count_covers_the_prs_other_runs(self):
        with Run([simple(1)]) as r:
            gone = "20200101-gone-abcd"
            old = temper_record.new_run("old", cwd=r.repo, harness="codex")
            for n, rid in enumerate((gone, old)):
                write(os.path.join(r.repo, "e%d.txt" % n), "x\n")
                g(r.repo, "add", "e%d.txt" % n)
                g(r.repo, "commit", "-q", "-m", "earlier", "--trailer", "Temper-Run: %s" % rid)
            head = g(r.repo, "rev-parse", "HEAD").strip()
            # state as the previous temper wrote it: each reviewer's last commit and round, no list of commits
            write(os.path.join(temper_record.run_dir(old, r.repo), "state.json"), json.dumps(
                {"run": old, "final_reviews": {"main": {"head": head, "round": 3},
                                               "security": {"head": head, "round": 1}}}))
            out = self.show(r)
            self.assertEqual((out["rounds"], out["uncounted"], out["stop"]), (3, [gone], None))
            self.assertIsNone(out["growth"]["first_review"])  # its first commit was never recorded
            write(os.path.join(r.repo, "f1.txt"), "one\n")
            g(r.repo, "add", "f1.txt")
            g(r.repo, "commit", "-q", "-m", "follow-up work")
            self.review(r, _found("bug one"))  # this run's first review: no question asked
            out = self.show(r)
            self.assertEqual(out["rounds"], 4)
            self.assertTrue(out["stop"])

    def test_growth_is_measured_from_the_first_final_review_without_what_the_default_branch_brought(self):
        with Run([simple(1)]) as r:
            self.commit(r, "one\ntwo\n")
            self.review(r, _found("bug one"))
            g(r.repo, "switch", "-q", "-")
            write(os.path.join(r.repo, "main.txt"), "from main\n" * 50)
            g(r.repo, "add", "main.txt")
            g(r.repo, "commit", "-q", "-m", "main moves on")
            g(r.repo, "switch", "-q", "run-branch")
            g(r.repo, "merge", "-q", "--no-edit", "-")
            write(os.path.join(r.repo, "README.md"), "a\nb\nc\n")
            tr.commit_task(r.repo, r.run, "final", "fix", "fix", ["README.md"])
            self.assertEqual(self.show(r)["growth"], {"first_review": {"added": 2, "removed": 0},
                                                      "now": {"added": 5, "removed": 1}})


class FinalSuiteTests(unittest.TestCase):
    """BU7.6: a final-review fix is committed only after the full suite passes on exactly its tree."""

    CHECK = "import sys\ntext = open('f1.txt').read()\nprint(text)\nsys.exit('bad' in text)\n"
    CONFIG = 'test_command = "python3 check.py"\nci = [".github/workflows/ci.yml"]\n'

    def env(self, config=CONFIG, tasks=None, **files):
        return Run(tasks or [simple(1)], accept_gate=True,
                   files=dict({"temper.toml": config, "check.py": self.CHECK, "f1.txt": "good\n"}, **files))

    def edit(self, r, text):
        write(os.path.join(r.repo, "f1.txt"), text)

    def commit(self, r, **kw):
        return tr.commit_task(r.repo, r.run, "final", "fix", "fix", ["f1.txt"], **kw)

    def accept(self, r):
        return tr.run_acceptance(r.repo, r.run, "final")

    def refused(self, r, why, **kw):
        with self.assertRaises(tr.RunError) as cm:
            self.commit(r, **kw)
        self.assertIn(why, str(cm.exception))
        self.assertIn("temper_run.py accept %s final" % r.run, str(cm.exception))

    def blocked(self, r):
        return [line for line in temper_pr.render(r.run, {}, r.repo).splitlines() if "**Blocker" in line]

    def test_a_fix_needs_the_suite_to_pass_on_exactly_its_tree(self):
        with self.env() as r:
            self.edit(r, "better\n")
            self.refused(r, "no passing acceptance run")
            # the approved base's command, whatever the branch's temper.toml says now; never the ci entries
            write(os.path.join(r.repo, "temper.toml"), 'test_command = "false"\n')
            res = self.accept(r)
            self.assertEqual((res["task"], res["ok"], res["stop"]), ("final", True, None))
            g(r.repo, "checkout", "--", "temper.toml")
            self.refused(r, "changed since its last passing acceptance run")
            self.assertTrue(self.accept(r)["ok"])
            self.commit(r)
            self.edit(r, "best\n")
            self.refused(r, "changed since its last passing acceptance run")
            acc = events(r.repo, r.run, "acceptance")
            self.assertEqual([(e["exit"], "task" in e) for e in acc], [(0, False), (0, False)])

    def test_without_a_test_command_every_tasks_acceptance_runs(self):
        tasks = [simple(1, acceptance=["python3 check.py"]), simple(2, acceptance=["python3 check.py", "test -f two"])]
        with self.env(config="", tasks=tasks) as r:
            self.edit(r, "better\n")
            self.assertEqual(self.accept(r)["command"], "test -f two")
            write(os.path.join(r.repo, "two"), "")
            self.assertTrue(self.accept(r)["ok"])

    def test_spikes_and_docs_commits_need_no_suite(self):
        with self.env() as r:
            write(os.path.join(r.repo, "docs/x.md"), "x\n")
            tr.commit_task(r.repo, r.run, "docs", "docs", "doc-sync", ["docs/x.md"])
            run = temper_record.new_run("spike", cwd=r.repo, harness="codex")
            temper_record.append_event(run, {"ev": "run.start", "gear": 1, "class": "spike", "harness": "claude"},
                                       cwd=r.repo)
            tr.init_run(r.repo, run, "docs/plan.md", accept_gate=True, review_gate=True)
            self.edit(r, "bad\n")
            tr.commit_task(r.repo, run, "final", "chore", "try it", ["f1.txt"])

    def test_the_same_failure_twice_stops_and_the_user_may_commit_anyway(self):
        with self.env() as r:
            self.edit(r, "bad\n")
            self.refused(r, "--anyway needs", anyway="ship it")  # it has not failed on this tree
            self.assertIsNone(self.accept(r)["stop"])
            stop = self.accept(r)["stop"]
            self.assertEqual((stop["options"], stop["recommended"]), (["commit", "drop"], "drop"))
            self.assertIn("python3 check.py", stop["condition"])
            with self.assertRaises(tr.RunError):
                self.commit(r, anyway=" ")
            self.edit(r, "bad, and changed\n")
            self.refused(r, "--anyway needs", anyway="the demo is today")
            self.edit(r, "bad\n")
            self.commit(r, anyway="the demo is today")
            self.assertEqual(self.blocked(r), ["- **Blocker:** the full test suite fails: python3 check.py"])
            self.assertEqual(events(r.repo, r.run, "ruling")[-1]["summary"], "the demo is today")
            # the next fix has its own two tries; the suite already failed without it
            self.edit(r, "bad again\n")
            self.assertIsNone(self.accept(r)["stop"])
            self.assertEqual(self.accept(r)["stop"]["recommended"], "commit")
            self.edit(r, "good again\n")
            self.assertTrue(self.accept(r)["ok"])
            self.assertEqual(len(self.blocked(r)), 1)  # what is committed still fails
            self.commit(r)
            self.assertEqual(self.blocked(r), [])

    def test_anyway_is_only_for_a_final_fix(self):
        with self.env() as r:
            tr.start_task(r.repo, r.run, 1)
            self.edit(r, "bad\n")
            with self.assertRaises(tr.RunError) as cm:
                tr.commit_task(r.repo, r.run, 1, "fix", "fix", ["f1.txt"], anyway="why not")
            self.assertIn("final --anyway", str(cm.exception))

    def test_a_dropped_fix_is_saved_and_cleared(self):
        with self.env() as r:
            self.edit(r, "bad\n")
            self.accept(r)
            self.assertTrue(self.accept(r)["stop"])
            res = tr.restart_task(r.repo, r.run, "final", ruling="not worth it")
            with open(os.path.join(r.repo, res["saved"]), encoding="utf-8") as fh:
                self.assertIn("+bad", fh.read())
            self.assertEqual(g(r.repo, "status", "--porcelain"), "")
            self.assertEqual(events(r.repo, r.run, "ruling")[-1]["summary"], "not worth it")
            self.edit(r, "bad\n")
            self.assertIsNone(self.accept(r)["stop"])

    def test_the_cli_takes_final(self):
        with self.env() as r:
            self.edit(r, "bad\n")

            def cli(*args):
                return subprocess.run([sys.executable, tr.__file__, "--repo", r.repo, args[0], r.run, "final", *args[1:]],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(cli("accept").returncode, 1)
            commit = ("commit", "--type", "fix", "--subject", "x", "--path", "f1.txt")
            self.assertEqual(cli(*commit).returncode, 2)
            proc = cli(*commit, "--anyway", "the demo is today")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(cli("restart").returncode, 0)


class FinalReviewRound2Tests(unittest.TestCase):
    """Final-review fixes: the review gate on finish, older run state, no lane fields."""

    def test_finish_needs_a_review_with_nothing_open_that_covers_head(self):
        with Run([simple(1)], review_gate=True) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            with self.assertRaises(tr.RunError) as cm:
                tr.finish_task(r.repo, r.run, 1)
            self.assertIn("never reviewed", str(cm.exception))
            self.assertTrue(r.review(1, 1, 1)["fix_round"])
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
            r.review(1, 2, 0)
            r.dispatched(1, "builder")
            r.dispatched(1, "reviewer")
            self.assertEqual(tr.finish_task(r.repo, r.run, 1)["status"], "finished")

    def test_a_trivial_task_skips_review_and_finishes_without_one(self):
        with Run([simple(1, tier="trivial"), simple(2)], review_gate=True) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            r.dispatched(1, "builder")
            self.assertEqual(tr.finish_task(r.repo, r.run, 1)["status"], "finished")
            tr.start_task(r.repo, r.run, 2)
            r.do(2, {"f2.txt": "two\n"})
            with self.assertRaises(tr.RunError):
                tr.finish_task(r.repo, r.run, 2)

    def test_the_review_gate_is_on_for_runs_started_with_run_start(self):
        with Run([simple(1)]) as r:
            self.assertFalse(tr._load(r.repo, r.run)["review_gate"])
            run = temper_record.new_run("started", cwd=r.repo, harness="codex")
            write(os.path.join(temper_record.run_dir(run, r.repo), "models.json"), "{}\n")
            tr.init_run(r.repo, run, "docs/plan.md")
            self.assertTrue(tr._load(r.repo, run)["review_gate"])

    def test_reviewed_takes_the_open_count_from_the_verdict_disposed_for_head(self):
        with Run([simple(1)], review_gate=True) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})

            def refused(round_, why):
                with self.assertRaises(tr.RunError) as cm:
                    tr.reviewed(r.repo, r.run, 1, round_)
                self.assertIn(why, str(cm.exception))
                self.assertIn("temper_run.py dispose %s 1 --verdict" % r.run, str(cm.exception))

            refused(1, "no valid verdict")
            first = r.review(1, 1, 2)
            self.assertEqual((first["open"], first["fix_round"]), (2, True))
            self.assertEqual(tr.reviewed(r.repo, r.run, 1, 1), first)  # the same call again
            refused(2, "already backs round 1")
            with self.assertRaises(tr.RunError):
                tr.dispose_review(r.repo, r.run, 1, {"findings": "none"})
            refused(2, "no valid verdict")
            tr.dispose_review(r.repo, r.run, 1, {"findings": []})
            write(os.path.join(r.repo, "f1.txt"), "one\ntwo\n")
            tr.commit_task(r.repo, r.run, 1, "fix", "fix round", ["f1.txt"])
            refused(2, "not the current HEAD")
            second = r.review(1, 2, 1)
            self.assertIn("review cap", second["blocker"])
            self.assertEqual(tr.reviewed(r.repo, r.run, 1, 2), second)
            self.assertEqual(len(events(r.repo, r.run, "blocker")), 1)  # not blocked twice

    def test_block_takes_its_summary_from_a_file(self):
        text = "kept by the user: `id` and $(id) run"
        with Run([simple(1)]) as r:
            tr.start_task(r.repo, r.run, 1)
            path = os.path.join(r.repo, ".temper", "input", "blocker.txt")
            write(path, text + "\n")
            proc = subprocess.run([sys.executable, tr.__file__, "--repo", r.repo, "block", r.run, "1",
                                   "--summary-file", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  universal_newlines=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(text, json.loads(proc.stdout)["blocker"])

    def test_an_open_real_fork_holds_the_task_until_it_is_fixed_or_blocked(self):
        fork = _found("anyone can read it", security=True, breaks_relied_behaviour=True)
        for way_out in ("fix", "keep"):
            with self.subTest(way_out=way_out), Run([simple(1)], review_gate=True) as r:
                tr.start_task(r.repo, r.run, 1)
                r.do(1, {"f1.txt": "one\n"})
                r.dispatched(1, "builder")
                r.dispatched(1, "reviewer")
                for _ in range(2):  # a later verdict that repeats it counts it again
                    out = tr.dispose_review(r.repo, r.run, 1, {"findings": [fork]})
                    self.assertEqual((out["open"], out["fix_list"]), (1, []))  # no fix without the user's word
                    self.assertIn("real fork", out["stop"]["condition"])
                if way_out == "keep":
                    tr.block_task(r.repo, r.run, 1, "kept by the user: anyone can read it")
                    # The PR body clips a long blocker line, so match its start.
                    self.assertRegex(temper_pr.render(r.run, {}, r.repo),
                                     r"\*\*Blocker \(task 1\):\*\* .*kept by the user: anyone can")
                    continue
                res = tr.reviewed(r.repo, r.run, 1, 1)
                self.assertEqual((res["open"], res["fix_round"]), (1, True))
                with self.assertRaises(tr.RunError) as cm:
                    tr.finish_task(r.repo, r.run, 1)
                self.assertIn("1 real defect(s) open", str(cm.exception))
                write(os.path.join(r.repo, "f1.txt"), "two\n")
                tr.commit_task(r.repo, r.run, 1, "fix", "fix round", ["f1.txt"], round_=2)
                self.assertEqual(r.review(1, 2, 0)["open"], 0)
                self.assertEqual(tr.finish_task(r.repo, r.run, 1)["status"], "finished")

    def test_a_verdict_file_that_is_not_json_leaves_no_disposition(self):
        with Run([simple(1)]) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            tr.dispose_review(r.repo, r.run, 1, {"findings": []})
            bad = os.path.join(r.repo, ".temper", "verdict.json")
            write(bad, "looks good to me")
            proc = subprocess.run([sys.executable, tr.__file__, "--repo", r.repo, "dispose", r.run, "1", "--verdict",
                                   bad], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("is not JSON", proc.stderr)
            with self.assertRaises(tr.RunError):
                tr.reviewed(r.repo, r.run, 1, 1)

    def test_finish_refuses_while_a_later_verdict_is_not_recorded(self):
        with Run([simple(1)], review_gate=True) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            r.dispatched(1, "builder")
            r.dispatched(1, "reviewer")
            r.review(1, 1, 0)
            tr.dispose_review(r.repo, r.run, 1, {"findings": [_found("late bug")]})
            with self.assertRaises(tr.RunError) as cm:
                tr.finish_task(r.repo, r.run, 1)
            self.assertIn("later verdict", str(cm.exception))

    def test_finish_needs_the_builder_and_the_reviewer_in_the_record(self):
        with Run([simple(1)], review_gate=True) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            r.review(1, 1, 0)

            def refused(role):
                with self.assertRaises(tr.RunError) as cm:
                    tr.finish_task(r.repo, r.run, 1)
                self.assertIn('"ev":"dispatch","task":1,"role":"%s"' % role, str(cm.exception))
                self.assertIn("temper_record.py append %s" % r.run, str(cm.exception))

            refused("builder")
            tr.dispatch_failed(r.repo, r.run, 1, "timeout")  # it never reported
            r.dispatched(2, "builder")                       # another task's
            refused("builder")
            r.dispatched(1, "builder")
            refused("reviewer")
            r.dispatched(1, "reviewer")
            self.assertEqual(tr.finish_task(r.repo, r.run, 1)["status"], "finished")

    def test_a_restarted_task_needs_its_own_builder_in_the_record(self):
        with Run([simple(1, tier="trivial")], review_gate=True) as r:
            tr.start_task(r.repo, r.run, 1)
            r.dispatched(1, "builder")
            tr.restart_task(r.repo, r.run, 1)
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            with self.assertRaises(tr.RunError):
                tr.finish_task(r.repo, r.run, 1)
            r.dispatched(1, "builder")
            tr.finish_task(r.repo, r.run, 1)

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


class TamperAcceptanceTests(unittest.TestCase):
    """RV8.4, RV8.5: who accepts a tamper flag, and how long that lasts."""
    T = "tests/test_a.py"
    OLD = "def test_a():\n    assert f(1) == 1\n\n\ndef test_b():\n    assert f(2) == 2\n"
    NEW = OLD.replace("== 1", "== 5")

    def repo(self, *tiers, **kw):
        kw = dict({"tamper_gate": True, "review_gate": True}, **kw)
        return Run([simple(n, tier=t) for n, t in enumerate(tiers, 1)], files={self.T: self.OLD}, **kw)

    def build(self, r, n, files):
        """Task n's builder and reviewer are recorded, its files committed and scanned; the scan's result."""
        if tr.status(r.repo, r.run)["tasks"][str(n)]["status"] == "pending":
            tr.start_task(r.repo, r.run, n)
            r.dispatched(n, "builder")
            r.dispatched(n, "reviewer")
        r.do(n, files)
        return self.scan(r, n)

    def scan(self, r, task):
        """(open, accepted) as [(kind, changed line)]."""
        res = tr.tamper_check(r.repo, r.run, task)
        self.assertEqual(res["open"], bool(res["flags"]))
        return tuple([(f["kind"], f["detail"].split(": ", 1)[-1]) for f in res[k]] for k in ("flags", "accepted"))

    A, B = ("edited-assertion", "assert f(1) == 1"), ("edited-assertion", "assert f(2) == 2")

    def refused(self, why, call, *args, **kw):
        with self.assertRaises(tr.RunError) as cm:
            call(*args, **kw)
        for text in why if isinstance(why, tuple) else (why,):
            self.assertIn(text, str(cm.exception))

    def test_a_review_with_nothing_open_accepts_the_flags_of_its_commit(self):
        with self.repo("standard") as r:
            self.assertEqual(self.build(r, 1, {self.T: self.NEW}), ([self.A], []))
            fix = ("revert the edit", "temper_run.py dispose %s 1" % r.run, "temper_run.py reviewed %s 1" % r.run)
            self.refused(fix, tr.tamper_ack, r.repo, r.run, 1, "it is fine")
            self.refused(fix, tr.finish_task, r.repo, r.run, 1)
            self.assertEqual(events(r.repo, r.run, "ruling"), [])
            r.review(1, 1, 0)
            ruling = events(r.repo, r.run, "ruling")
            self.assertEqual([(e["task"], e["ruling"]) for e in ruling], [(1, "tamper review: accepted by the task review")])
            self.assertEqual(self.scan(r, 1), ([], [self.A]))
            tr.finish_task(r.repo, r.run, 1)
            self.assertEqual(self.scan(r, "final"), ([], [self.A]))
            self.assertIn("(task 1, accepted by the task review)", "\n".join(
                temper_pr._attention(temper_pr.load_run(r.run, r.repo), {})))

    def test_a_verdict_on_an_unscanned_commit_is_refused(self):
        with self.repo("standard") as r:
            tr.start_task(r.repo, r.run, 1)
            for text in ("one\n", "two\n"):  # never scanned, then scanned before the last commit
                r.do(1, {"f1.txt": text})
                self.refused(("temper_run.py tamper %s 1" % r.run, "resume the reviewer with the open flags"),
                             r.review, 1, 1, 0)
                self.scan(r, 1)
            self.assertEqual(r.review(1, 1, 0)["open"], 0)
        with self.repo("standard", tamper_gate=False) as r:
            tr.start_task(r.repo, r.run, 1)
            r.do(1, {"f1.txt": "one\n"})
            self.assertEqual(r.review(1, 1, 0)["open"], 0)

    def test_a_reported_edit_holds_the_task_until_it_is_reverted(self):
        with self.repo("standard") as r:
            tr.start_task(r.repo, r.run, 1)
            r.dispatched(1, "builder")
            r.dispatched(1, "reviewer")
            os.remove(os.path.join(r.repo, self.T))
            tr.commit_task(r.repo, r.run, 1, "feat", "drop the tests", [self.T])
            self.assertEqual(self.scan(r, 1)[0], [("deleted-test", "test file deleted")])
            gone = _found("deletes a test nobody asked to delete", self.T + ":2", "assert f(1) == 1", matters="worse")
            out = tr.dispose_review(r.repo, r.run, 1, {"findings": [gone]})
            self.assertEqual((out["dispositions"][0]["outcome"], out["open"]), ("fix", 1))
            self.assertTrue(tr.reviewed(r.repo, r.run, 1, 1)["fix_round"])
            self.assertEqual(events(r.repo, r.run, "ruling"), [])  # a review with something open accepts nothing
            self.refused("open tamper flags", tr.finish_task, r.repo, r.run, 1)
            self.assertEqual(self.build(r, 1, {self.T: self.OLD, "f1.txt": "one\n"}), ([], []))
            r.review(1, 2, 0)
            self.assertEqual(tr.finish_task(r.repo, r.run, 1)["status"], "finished")

    def test_a_removed_line_counts_from_the_tasks_start_and_at_final_from_the_runs_base(self):
        with self.repo("standard", "standard") as r:
            self.build(r, 1, {self.T: self.NEW})
            r.review(1, 1, 0)
            tr.finish_task(r.repo, r.run, 1)
            self.build(r, 2, {"f2.txt": "two\n"})
            old = {"findings": [_found("wrong value", self.T + ":2", "assert f(1) == 1")]}
            for task, ok in ((2, False), ("final", True)):
                out = tr.dispose_review(r.repo, r.run, task, old)
                self.assertEqual(out["dispositions"][0]["evidence_ok"], ok)

    def test_an_objection_with_an_unverified_quote_accepts_no_flag(self):
        with self.repo("standard") as r:
            self.build(r, 1, {self.T: self.NEW})

            def review(quote, loc=self.T + ":2", **fields):
                out = tr.dispose_review(r.repo, r.run, 1, {"findings": [_found("a wrong value", loc, quote, **fields)]})
                self.assertEqual(out["open"], 0)
                tr.reviewed(r.repo, r.run, 1, 1)

            review("assert f(1) is one, not five", matters="worse")
            self.assertEqual(events(r.repo, r.run, "ruling"), [])
            self.refused("corrected quote", tr.finish_task, r.repo, r.run, 1)
            review("assert f(1) is one, not five", matters="no", security=True)
            self.assertEqual(events(r.repo, r.run, "ruling"), [])
            review("# Plan: fixture", loc="docs/plan.md:1", matters="worse")  # older code: a deferral, not an objection
            self.assertEqual(tr.finish_task(r.repo, r.run, 1)["status"], "finished")

    def test_an_edit_back_to_the_runs_base_is_still_this_tasks_change(self):
        with self.repo("standard", "standard") as r:
            self.build(r, 1, {self.T: self.NEW})
            r.review(1, 1, 0)
            tr.finish_task(r.repo, r.run, 1)
            self.build(r, 2, {self.T: self.OLD})
            out = tr.dispose_review(r.repo, r.run, 2, {"findings": [
                _found("undoes task 1's value", self.T + ":2", "assert f(1) == 1", matters="worse")]})
            self.assertEqual((out["dispositions"][0]["outcome"], out["open"]), ("fix", 1))

    def test_final_flags_are_not_accepted_while_a_task_is_running(self):
        with Run([simple(1), simple(2, depends=[1])], files={self.T: self.OLD}, tamper_gate=True,
                 review_gate=True) as r:
            self.build(r, 1, {self.T: self.NEW})
            self.assertEqual(self.scan(r, "final"), ([self.A], []))
            self.refused(("finish %s 1" % r.run, "block %s 1" % r.run), tr.tamper_ack, r.repo, r.run, "final", "fine")
            self.assertEqual(self.scan(r, 1), ([self.A], []))
            tr.block_task(r.repo, r.run, 1, "review cap")  # task 2 stays pending behind it
            self.scan(r, "final")
            tr.tamper_ack(r.repo, r.run, "final", "the spec changed it")

    def test_an_acceptance_lasts_until_the_file_changes(self):
        with self.repo("trivial", "trivial") as r:
            self.build(r, 1, {self.T: self.NEW})
            tr.tamper_ack(r.repo, r.run, 1, "the spec changed it")
            self.assertEqual(self.build(r, 1, {"f1.txt": "one\n"}), ([], [self.A]))  # another file changed
            self.assertEqual(self.build(r, 1, {self.T: self.NEW + "\n# more\n"}), ([self.A], []))
            tr.tamper_ack(r.repo, r.run, 1, "the spec changed it")
            tr.finish_task(r.repo, r.run, 1)
            self.build(r, 2, {self.T: self.NEW.replace("== 2", "== 6")})
            tr.tamper_ack(r.repo, r.run, 2, "the spec changed it")
            tr.finish_task(r.repo, r.run, 2)
            self.assertEqual(self.scan(r, "final"), ([self.A], [self.B]))  # task 2 edited task 1's file
            tr.tamper_ack(r.repo, r.run, "final", "it is still in the spec")
            self.assertEqual(self.scan(r, "final"), ([], [self.A, self.B]))

    def test_a_flag_never_accepted_is_open_beside_accepted_ones_in_the_same_file(self):
        same = self.OLD.replace("== 2", "== 1").replace("f(2)", "f(1)")  # two equal assertions
        with Run([simple(1), simple(2, tier="trivial")], files={self.T: same}) as r:
            self.build(r, 1, {self.T: same.replace("== 1", "== 5", 1)})
            tr.block_task(r.repo, r.run, 1, "review cap")
            self.assertEqual(self.build(r, 2, {self.T: same.replace("== 1", "== 5")}), ([self.A], []))
            tr.tamper_ack(r.repo, r.run, 2, "the spec changed it")
            self.assertEqual(self.scan(r, "final"), ([self.A], [self.A]))

    def test_an_accepted_deleted_file_stays_accepted_until_it_exists_again(self):
        with self.repo("trivial") as r:
            tr.start_task(r.repo, r.run, 1)
            os.remove(os.path.join(r.repo, self.T))
            tr.commit_task(r.repo, r.run, 1, "feat", "drop", [self.T])
            self.scan(r, 1)
            tr.tamper_ack(r.repo, r.run, 1, "the spec removed it")
            self.assertEqual(self.build(r, 1, {"f1.txt": "one\n"}), ([], [("deleted-test", "test file deleted")]))
            self.assertEqual(self.build(r, 1, {self.T: self.NEW}), ([self.A], []))
            os.remove(os.path.join(r.repo, self.T))
            tr.commit_task(r.repo, r.run, 1, "feat", "drop it again", [self.T])
            self.assertEqual(self.scan(r, 1), ([("deleted-test", "test file deleted")], []))

    def test_a_restarted_task_starts_with_nothing_accepted(self):
        with self.repo("standard") as r:
            self.build(r, 1, {self.T: self.NEW})
            tr.block_task(r.repo, r.run, 1, "review cap")
            tr.restart_task(r.repo, r.run, 1)
            self.scan(r, "final")
            tr.tamper_ack(r.repo, r.run, "final", "the spec changed it")
            tr.start_task(r.repo, r.run, 1)
            self.assertEqual(self.scan(r, "final"), ([self.A], []))

    def test_an_acceptance_ends_when_a_task_starts_on_another_version(self):
        with self.repo("trivial", "trivial", "trivial") as r:
            def drop(n):
                tr.start_task(r.repo, r.run, n)
                os.remove(os.path.join(r.repo, self.T))
                tr.commit_task(r.repo, r.run, n, "feat", "drop", [self.T])
                return self.scan(r, n)

            gone = ("deleted-test", "test file deleted")
            drop(1)
            tr.tamper_ack(r.repo, r.run, 1, "the spec removed it")
            tr.block_task(r.repo, r.run, 1, "stuck")
            tr.start_task(r.repo, r.run, 2)
            r.do(2, {self.T: self.OLD})  # puts it back, and is blocked before its scan
            tr.block_task(r.repo, r.run, 2, "stuck")
            self.assertEqual(drop(3), ([gone], []))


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
        run = temper_record.new_run("cli", cwd=r.repo, harness="codex")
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
                run = temper_record.new_run("start", cwd=repo, harness="codex")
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
        run = temper_record.new_run(slug, cwd=self.root, harness="codex")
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
            follow = temper_record.new_run("follow", cwd=e.root, harness="codex")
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

    def test_a_removal_git_could_not_finish_touches_nothing_and_lists_the_commands(self):
        for where in ("entry", "worktrees", "config"):
            with self.subTest(unwritable=where), CleanupEnv() as e:
                run, path, branch, head = e.checkout()
                e.merged(branch, head)
                entries = os.path.join(e.root, ".git", "worktrees")
                target = {"entry": os.path.join(entries, run), "worktrees": entries,
                          "config": os.path.join(e.root, ".git", "config")}[where]
                mode = stat.S_IMODE(os.stat(target).st_mode)
                os.chmod(target, mode & ~0o222)
                try:
                    res = e.run()
                finally:
                    os.chmod(target, mode)
                self.assertTrue(os.path.isfile(os.path.join(path, "work-%s.txt" % run)))
                self.assertEqual(g(path, "status", "--porcelain"), "")
                self.assertIn(branch, e.local_branches())
                self.assertIn(branch, e.remote_heads())
                self.assertEqual(entry(res, run)["removed"], [])
                self.assertEqual([c["ran"] for c in entry(res, run)["commands"]], [False] * 3)
                self.assertIn(target, res["failed"][0]["error"])
                self.assertIn("harness's own approval", res["failed"][0]["error"])
                for f in res["failed"]:
                    subprocess.run(shlex.split(f["cmd"]), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.assertFalse(os.path.exists(path))
                self.assertNotIn(branch, e.local_branches())
                self.assertNotIn(branch, e.remote_heads())

    def test_config_is_checked_only_when_a_branch_goes_too(self):
        with CleanupEnv() as e:
            run, path, branch, head = e.checkout(branch="someone/feature")
            e.merged(branch, head)
            config = os.path.join(e.root, ".git", "config")
            os.chmod(config, 0o444)
            try:
                e.run()
            finally:
                os.chmod(config, 0o644)
            self.assertFalse(os.path.exists(path))

    def test_a_dry_run_writes_nothing(self):
        with CleanupEnv() as e:
            _, _, branch, head = e.checkout()
            e.merged(branch, head)
            with mock.patch.object(tr, "_write_refused", side_effect=AssertionError("a dry run wrote")):
                self.assertEqual(len(e.run(apply=False)["commands"]), 3)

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
            other = temper_record.new_run("linked", cwd=e.root, harness="codex")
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


if __name__ == "__main__":
    unittest.main()
