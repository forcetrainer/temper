import contextlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, ROOT)

import temper_audit as audit  # noqa: E402
import temper_record as rec  # noqa: E402
from tests.helpers import temp_git_repo  # noqa: E402

FIXTURE = os.path.join(HERE, "fixtures", "live-8task.jsonl")


def head(run, **kw):
    h = {"k": "run", "v": 1, "run": run, "out": "pr", "gear": 3, "harness": "claude"}
    h.update(kw)
    return h


def task(n, attempts, **kw):
    t = {"k": "t", "task": n, "a": attempts}
    t.update(kw)
    return t


def finding(n, rnd, out="fix"):
    return {"k": "f", "task": n, "round": rnd, "id": "F%d" % n, "out": out}


# run A: task 1 passes first review, task 2 fails it (round-1 fix) and is retried,
# task 3 has an advisory only (pass). Attempt seconds 310 across A and B; repeated 50.
RUN_A = [
    head("20261201-alpha-aaaa", pr=7, stops=2, tasks=3, machine=600, tin=3000, resumes_cold=1, deferrals=0),
    task(1, [{"r": "builder", "d": 40, "n": 1}, {"r": "reviewer", "d": 20, "n": 1}]),
    task(2, [{"r": "builder", "d": 40, "n": 1}, {"r": "reviewer", "d": 20, "n": 1},
             {"r": "builder", "d": 30, "n": 2, "x": 1}, {"r": "reviewer", "d": 20, "n": 2}], retry=1),
    finding(2, 1),
    task(3, [{"r": "builder", "d": 40, "n": 1}, {"r": "reviewer", "d": 20, "n": 1}]),
    finding(3, 1, out="advisory"),
]
RUN_B = [
    head("20261202-beta-bbbb", harness="codex", stops=0, tasks=1, machine=120, tin=1000),
    task(1, [{"r": "builder", "d": 60, "n": 1}, {"r": "reviewer", "d": 20, "n": 1}]),
]


def write(path, runs):
    with open(path, "w", encoding="utf-8") as fh:
        for run in runs:
            for line in run:
                fh.write(json.dumps(line) + "\n")


def fake_gh(dirpath, body, name="fakegh"):
    path = os.path.join(dirpath, name)
    with open(path, "w") as fh:
        fh.write("#!/bin/sh\n" + body + "\n")
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    return path


def git(repo, *args, env=None):
    e = dict(os.environ, **(env or {}))
    return subprocess.run(["git", *args], cwd=repo, check=True, stdout=subprocess.PIPE, env=e,
                          universal_newlines=True).stdout.strip()


def commit_at(repo, message, when, name="f"):
    """A commit with the given message whose commit and author date is `when` (epoch seconds)."""
    with open(os.path.join(repo, name), "a") as fh:
        fh.write("x\n")
    git(repo, "add", name)
    stamp = "%d +0000" % when
    git(repo, "commit", "-q", "-m", message, env={"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})
    return git(repo, "rev-parse", "HEAD")


def make_real_run(repo, mb, strip=None, gear=3):
    """Create, fill, compact a real run in `repo` through temper_record's functions."""
    rid = rec.new_run("login", cwd=repo, harness="codex")
    with open(FIXTURE, encoding="utf-8") as fh:
        events = [json.loads(l) for l in fh if l.strip()]
    for e in events:
        if e["ev"] == "run.start":
            e["gear"] = gear
        if e["ev"] == "run.end":
            e["merge_base"] = mb
    with open(os.path.join(repo, ".temper", "runs", rid, "live.jsonl"), "w", encoding="utf-8") as fh:
        fh.write("".join(json.dumps(e) + "\n" for e in events))
    rec.compact_run(rid, cwd=repo)
    return rid


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="temper-audit-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def p(self, name):
        return os.path.join(self.tmp, name)

    def test_record_and_bundle_read_identically(self):
        write(self.p("a.jsonl"), [RUN_A])
        write(self.p("b.jsonl"), [RUN_B])
        write(self.p("bundle.jsonl"), [RUN_A, RUN_B])
        ra = audit.audit([self.p("a.jsonl")], use_gh=False)
        rb = audit.audit([self.p("b.jsonl")], use_gh=False)
        bundle = audit.audit([self.p("bundle.jsonl")], use_gh=False)
        self.assertEqual(bundle["runs"], ra["runs"] + rb["runs"])
        self.assertEqual(bundle["summary"], audit.audit([self.p("a.jsonl"), self.p("b.jsonl")], use_gh=False)["summary"])

    def test_measures_from_fixture_gear3_only(self):
        gear2 = [head("20261203-two-dddd", gear=2, stops=9, tasks=1, machine=60),
                 task(1, [{"r": "builder", "d": 60, "n": 1}])]
        write(self.p("bundle.jsonl"), [RUN_A, RUN_B, gear2])
        s = audit.audit([self.p("bundle.jsonl")], use_gh=False)["summary"]
        self.assertEqual(s["runs"], 3)
        self.assertEqual(s["gear3_runs"], 2)
        self.assertEqual(s["stops_per_run"], 1.0)  # (2 + 0) / 2; the gear-2 run's 9 stops are excluded
        self.assertAlmostEqual(s["repeated_work_share"], 50 / 310, places=3)
        self.assertEqual(s["first_review_pass_rate"], 0.75)  # A2 fails; A1, A3, B1 pass
        self.assertNotIn("median_speedup", s)
        self.assertEqual(s["validation_retries"], 1)
        self.assertEqual(s["cold_resumes"], 1)
        self.assertFalse(s["judged"])
        self.assertIn("Reported, not judged", s["caveat"])
        self.assertEqual(s["gear3_harnesses"], ["claude", "codex"])

    def test_unknown_and_scrubbed_outcomes_are_counted_and_excluded(self):
        run = [head("20261204-eps-eeee", tasks=3),
               task(1, [{"r": "reviewer", "d": 5, "n": 1}]), finding(1, 1, out="x"),
               task(2, [{"r": "reviewer", "d": 5, "n": 1}]),
               task(3, [{"r": "reviewer", "d": 5, "n": 1}]), finding(3, 1, out="fix"),
               {"k": "f", "task": 3, "round": 1, "id": "F9"}]  # missing outcome, task already failed
        write(self.p("e.jsonl"), [run])
        s = audit.audit([self.p("e.jsonl")], use_gh=False)["summary"]
        self.assertEqual(s["unknown_outcome_findings"], 2)
        self.assertEqual(s["unknown_outcome_tasks_excluded"], 1)  # task 1 only
        self.assertEqual(s["first_review_tasks_counted"], 2)      # tasks 2 (pass) and 3 (fail)
        self.assertEqual(s["first_review_pass_rate"], 0.5)

    def test_stops_counted_from_events_when_header_lacks_them(self):
        run = [head("20261203-gamma-cccc", tasks=0),
               {"k": "e", "ev": "stop", "t": 5}, {"k": "e", "ev": "gate", "t": 6}]
        write(self.p("g.jsonl"), [run])
        self.assertEqual(audit.audit([self.p("g.jsonl")], use_gh=False)["runs"][0]["stops"], 1)

    def test_gh_stub_called_with_expected_argv_in_confirmed_repo(self):
        with temp_git_repo() as repo:
            mb = git(repo, "rev-parse", "HEAD")
            log = self.p("argv.log")
            gh = fake_gh(self.tmp, 'echo "$@" > %s\necho \'{"mergeCommit":{"oid":"deadbeef1234"},"mergedAt":"2026-12-01T00:00:00Z"}\'' % log)
            run = [dict(RUN_A[0], mb=mb)] + RUN_A[1:]
            write(self.p("a.jsonl"), [run, RUN_B])
            res = audit.audit([self.p("a.jsonl")], gh=gh, repo=[repo])
            self.assertEqual(res["runs"][0]["merged"], "deadbeef1234")
            self.assertEqual(res["summary"]["merged_runs"], 1)
            with open(log) as fh:
                argv = fh.read().split()
            self.assertEqual(argv[:3], ["pr", "view", "7"])
            self.assertEqual(argv[argv.index("--json") + 1], "mergeCommit,mergedAt")

    def test_gh_not_called_for_foreign_run(self):
        with temp_git_repo() as repo:
            marker = self.p("called")
            gh = fake_gh(self.tmp, "touch %s; echo '{}'" % marker)
            write(self.p("a.jsonl"), [RUN_A])  # no merge-base: repo cannot be confirmed
            res = audit.audit([self.p("a.jsonl")], gh=gh, repo=[repo])
            self.assertFalse(os.path.exists(marker))
            self.assertIsNone(res["runs"][0]["merged"])
            self.assertTrue(any("merge unknown for foreign run" in n and "PR #7" in n for n in res["notes"]))

    def test_gh_absent_nonzero_and_unmerged_notes(self):
        with temp_git_repo() as repo:
            mb = git(repo, "rev-parse", "HEAD")
            run = [dict(RUN_A[0], mb=mb)] + RUN_A[1:]
            write(self.p("a.jsonl"), [run, RUN_B])
            res = audit.audit([self.p("a.jsonl")], gh=self.p("no-such-gh"), repo=[repo])
            self.assertEqual(len(res["runs"]), 2)
            self.assertTrue(any("PR #7" in n and "not available" in n for n in res["notes"]))
            bad = fake_gh(self.tmp, "echo boom >&2; exit 1", name="badgh")
            res = audit.audit([self.p("a.jsonl")], gh=bad, repo=[repo])
            self.assertTrue(any("PR #7" in n and "failed" in n and "boom" in n for n in res["notes"]))
            unmerged = fake_gh(self.tmp, "echo '{\"mergeCommit\":null,\"mergedAt\":null}'", name="unmergedgh")
            res = audit.audit([self.p("a.jsonl")], gh=unmerged, repo=[repo])
            self.assertTrue(any("PR #7" in n and "not merged" in n for n in res["notes"]))
            self.assertIsNone(res["runs"][0]["merged"])

    def test_merged_none_skips_gh_and_merged_sha_used(self):
        marker = self.p("called")
        gh = fake_gh(self.tmp, "touch %s; echo '{}'" % marker)
        write(self.p("n.jsonl"), [[dict(RUN_A[0], merged="none")] + RUN_A[1:]])
        res = audit.audit([self.p("n.jsonl")], gh=gh)
        self.assertFalse(os.path.exists(marker))
        self.assertIsNone(res["runs"][0]["merged"])
        write(self.p("s.jsonl"), [[dict(RUN_A[0], merged="abc1234")] + RUN_A[1:]])
        res = audit.audit([self.p("s.jsonl")], gh=gh)
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(res["runs"][0]["merged"], "abc1234")

    def test_q1_trailers_window_foreign_run_and_partial_label(self):
        day = 24 * 3600
        with temp_git_repo() as repo:
            mb = git(repo, "rev-parse", "HEAD")
            merge_at = 1_800_000_000
            merged = commit_at(repo, "merge", merge_at)
            run_a = [dict(RUN_A[0], mb=mb, merged=merged)] + RUN_A[1:]
            foreign = [head("20261205-foreign-ffff", pr=9, mb="1234567", merged="7654321", tasks=1)]
            commit_at(repo, "fix: in window\n\nFixes-Run: 20261201-alpha-aaaa", merge_at + 5 * day)
            commit_at(repo, "fix: also in window\n\nFixes-Run: 20261201-alpha-aaaa", merge_at + 30 * day)
            commit_at(repo, "fix: too late\n\nFixes-Run: 20261201-alpha-aaaa", merge_at + 31 * day)
            commit_at(repo, "fix: before merge\n\nFixes-Run: 20261201-alpha-aaaa", merge_at - day)
            commit_at(repo, "fix: other run\n\nFixes-Run: 20261299-other-0000", merge_at + day)
            write(self.p("q.jsonl"), [run_a, foreign])
            res = audit.audit([self.p("q.jsonl")], use_gh=False, repo=[repo])
            q1 = res["summary"]["q1"]
            self.assertIn("partial", q1["label"])
            self.assertIn("hand check required", q1["label"])
            self.assertEqual(q1["forge_baseline_per_merge"], 0.37)
            self.assertEqual(q1["per_repo"][repo], {"merges": 1, "fixes": 2, "per_merge": 2.0})
            self.assertEqual(q1["pooled_per_merge"], 2.0)
            self.assertEqual(q1["not_checked"], 1)  # the foreign run is not counted as 0
            self.assertTrue(any("20261205-foreign-ffff" in n and "Q1 not checked" in n for n in res["notes"]))
            out = io.StringIO()
            audit.main([self.p("q.jsonl"), "--no-gh", "--repo", repo], stdout=out)
            self.assertIn("partial", out.getvalue())
            self.assertIn("0.37", out.getvalue())

    def test_q1_without_repo_names_the_fix(self):
        run = [dict(RUN_A[0], merged="abc1234")] + RUN_A[1:]
        write(self.p("q.jsonl"), [run])
        res = audit.audit([self.p("q.jsonl")], use_gh=False)
        self.assertIsNone(res["summary"]["q1"]["pooled_per_merge"])
        self.assertTrue(any("Q1 not checked" in n and "--repo" in n for n in res["notes"]))

    def test_q1_git_failure_is_a_note(self):
        with temp_git_repo() as repo:
            mb = git(repo, "rev-parse", "HEAD")
            run = [dict(RUN_A[0], mb=mb, merged=mb)] + RUN_A[1:]
            write(self.p("q.jsonl"), [run])
            res = audit.audit([self.p("q.jsonl")], use_gh=False, repo=[repo])
            self.assertEqual(res["summary"]["q1"]["not_checked"], 0)  # merge time read from git, no failure
            res = audit.audit([self.p("q.jsonl")], use_gh=False, repo=[self.p("not-a-repo")])
            self.assertEqual(res["summary"]["q1"]["not_checked"], 1)
            self.assertTrue(any("Q1 not checked" in n for n in res["notes"]))

    def test_untrusted_merged_and_pr_never_reach_git_or_gh(self):
        with temp_git_repo() as repo:
            mb = git(repo, "rev-parse", "HEAD")
            marker = self.p("called")
            gh = fake_gh(self.tmp, "touch %s; echo '{}'" % marker)
            evil = [dict(RUN_A[0], mb=mb, merged="--output=" + self.p("x"), pr="1 --repo evil/x")] + RUN_A[1:]
            write(self.p("evil.jsonl"), [evil])
            res = audit.audit([self.p("evil.jsonl")], gh=gh, repo=[repo])
            self.assertFalse(os.path.exists(marker))  # gh never ran
            self.assertFalse(os.path.exists(self.p("x")))
            self.assertIsNone(res["runs"][0]["merged"])
            self.assertIsNone(res["runs"][0]["pr"])
            self.assertTrue(any("not a commit sha" in n for n in res["notes"]))
            self.assertTrue(any("not a PR number" in n for n in res["notes"]))
            # a digit-string PR is accepted, and only as an int in argv
            log = self.p("argv.log")
            gh2 = fake_gh(self.tmp, 'echo "$@" > %s; echo \'{"mergeCommit":{"oid":"abc1234"}}\'' % log, name="gh2")
            ok = [dict(RUN_A[0], mb=mb, pr="12")] + RUN_A[1:]
            write(self.p("ok.jsonl"), [ok])
            audit.audit([self.p("ok.jsonl")], gh=gh2, repo=[repo])
            with open(log) as fh:
                self.assertEqual(fh.read().split()[:3], ["pr", "view", "12"])
            # a hostile run id never reaches `git log --grep`
            self.assertIsNone(audit.escaped_fixes("x\n--all", repo, 0))

    def test_git_argv_run_id_check_escape_and_end_of_options(self):
        calls = []
        real = audit._git

        def spy(repo, *args):
            calls.append(args)
            return real(repo, *args)

        with temp_git_repo() as repo:
            mb = git(repo, "rev-parse", "HEAD")
            merged = commit_at(repo, "merge", 1_800_000_000)
            rid = "20261201-alpha-aaaa"
            audit._git = spy
            try:
                self.assertIsNone(audit.escaped_fixes("bad id\n--all", repo, 0))
                self.assertEqual(calls, [])  # a bad run id never reaches git
                run = [dict(RUN_A[0], mb=mb, merged=merged)] + RUN_A[1:]
                write(self.p("a.jsonl"), [run])
                audit.audit([self.p("a.jsonl")], use_gh=False, repo=[repo])
            finally:
                audit._git = real
            greps = [a for a in calls if a[0] == "log"]
            self.assertEqual(len(greps), 1)
            self.assertIn("--grep=^Fixes-Run: " + re.escape(rid) + "$", greps[0])
            self.assertNotIn("--grep=^Fixes-Run: %s$" % rid, greps[0])  # escaped, not raw
            for a in calls:
                if a[0] in ("rev-parse", "show"):
                    i = a.index("--end-of-options")
                    self.assertEqual(len(a) - i, 2)  # exactly one revision follows it

    def test_salted_bundle_run_ids_skip_q1_even_when_repo_confirmed(self):
        with temp_git_repo() as repo:
            mb = git(repo, "rev-parse", "HEAD")
            merged = commit_at(repo, "merge", 1_800_000_000)
            commit_at(repo, "fix\n\nFixes-Run: 20261201-alpha-aaaa", 1_800_000_100)
            with open(self.p("s.jsonl"), "w") as fh:
                fh.write(json.dumps({"k": "bundle", "v": 1, "salt": "abcd"}) + "\n")
                fh.write(json.dumps(dict(RUN_A[0], mb=mb, merged=merged)) + "\n")
            res = audit.audit([self.p("s.jsonl")], use_gh=False, repo=[repo])
            self.assertEqual(res["summary"]["q1"]["not_checked"], 1)
            self.assertIsNone(res["summary"]["q1"]["pooled_per_merge"])

    def test_local_record_without_mb_resolves_through_gh_but_bundle_does_not(self):
        with temp_git_repo() as repo:
            marker = self.p("called")
            gh = fake_gh(self.tmp, "touch %s; echo '{\"mergeCommit\":{\"oid\":\"abc1234\"},\"mergedAt\":null}'" % marker)
            write(self.p("run.jsonl"), [RUN_A])
            res = audit.audit([self.p("run.jsonl")], gh=gh, repo=[repo], local_paths=[self.p("run.jsonl")])
            self.assertEqual(res["runs"][0]["merged"], "abc1234")
            os.remove(marker)
            res = audit.audit([self.p("run.jsonl")], gh=gh, repo=[repo])  # same file as a bundle
            self.assertFalse(os.path.exists(marker))
            self.assertIsNone(res["runs"][0]["merged"])

    def test_odd_gh_payloads_are_notes(self):
        with temp_git_repo() as repo:
            for body in ('{"mergeCommit":{"oid":"abc1234"},"mergedAt":5}', '{"mergeCommit":"x"}',
                         '{"mergeCommit":{"oid":["a"]}}', '[]'):
                gh = fake_gh(self.tmp, "echo '%s'" % body, name="oddgh")
                write(self.p("run.jsonl"), [RUN_A])
                res = audit.audit([self.p("run.jsonl")], gh=gh, repo=[repo], local_paths=[self.p("run.jsonl")])
                self.assertIsNone(res["runs"][0]["merged"], body)
                self.assertTrue(any("PR #7" in n and "unreadable" in n for n in res["notes"]), body)

    def test_untrusted_text_is_sanitised_in_output_and_identity_note_shown(self):
        run = [head("20261201-alpha-aaaa\x1b[31m", pr="1;rm", outcome="pr\x07"), ]
        run[0]["out"] = "pr\x07\x1b[2J" + "z" * 500
        write(self.p("a.jsonl"), [run])
        out = io.StringIO()
        audit.main([self.p("a.jsonl"), "--no-gh"], stdout=out)
        text = out.getvalue()
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\x07", text)
        self.assertNotIn("z" * 200, text)
        self.assertIn("cannot tell a fork", text)

    def test_cli_renders_and_json(self):
        write(self.p("a.jsonl"), [RUN_A])
        out = io.StringIO()
        self.assertEqual(audit.main([self.p("a.jsonl"), "--no-gh"], stdout=out), 0)
        self.assertIn("stops per run", out.getvalue())
        self.assertIn("PR #7", out.getvalue())
        self.assertNotIn("S9", out.getvalue())
        self.assertNotIn("speedup", out.getvalue())
        out = io.StringIO()
        self.assertEqual(audit.main([self.p("a.jsonl"), "--no-gh", "--json"], stdout=out), 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["summary"]["runs"], 1)
        self.assertIn("partial", data["summary"]["q1"]["label"])

    def test_unreadable_file_names_fix(self):
        with self.assertRaises(audit.AuditError):
            audit.audit([self.p("missing.jsonl")], use_gh=False)


class RealBundleTests(unittest.TestCase):
    def test_real_stripped_bundle(self):
        with temp_git_repo() as repo:
            mb = git(repo, "rev-parse", "HEAD")
            rid = make_real_run(repo, mb)
            out = os.path.join(repo, "bundle.jsonl")
            rec.export_runs((rid,), out=out, cwd=repo, resolver=lambda pr, cwd=None: "cafe0001",
                            strip_summaries=True, strip_paths=True)
            with open(out) as fh:
                self.assertEqual(json.loads(fh.readline())["k"], "bundle")
            gh = fake_gh(repo, "echo should-not-run; exit 1")
            res = audit.audit([out], gh=gh, repo=[repo])
            self.assertEqual(len(res["runs"]), 1)
            f = res["runs"][0]
            self.assertEqual(f["merged"], "cafe0001")  # from the bundle; gh not used
            self.assertFalse(any("gh" in n for n in res["notes"]))
            self.assertEqual(f["tasks"], 8)
            self.assertEqual(f["gap_findings"], 2)
            self.assertEqual(f["grills"], 1)
            s = res["summary"]
            self.assertEqual(s["gap_findings_per_run"], 2.0)
            self.assertEqual(s["runs_with_grill"], 1)
            self.assertEqual(s["gear3_runs"], 1)
            # hashed run ids can never match a Fixes-Run trailer: not checked, not 0
            self.assertEqual(s["q1"]["not_checked"], 1)
            self.assertIsNone(s["q1"]["pooled_per_merge"])

    def test_unknown_merged_falls_back_to_gh_in_confirmed_repo(self):
        with temp_git_repo() as repo:
            mb = git(repo, "rev-parse", "HEAD")
            rid = make_real_run(repo, mb)
            out = os.path.join(repo, "bundle.jsonl")
            rec.export_runs((rid,), out=out, cwd=repo, use_gh=False)  # merged: unknown
            gh = fake_gh(repo, 'echo \'{"mergeCommit":{"oid":"beef0002"},"mergedAt":null}\'')
            res = audit.audit([out], gh=gh, repo=[repo])
            self.assertEqual(res["runs"][0]["merged"], "beef0002")



def tl(entries, cut=None):
    line = {"k": "tl", "start": "2026-12-10T09:00:00Z", "c": entries}
    if cut:
        line["cut"] = cut
    return line


def stage_walls(entries):
    return {k: v["wall"] for k, v in audit.stage_times(entries)["stages"].items()}


class StageTimeTests(unittest.TestCase):
    """RC8.2: a run's timeline split into stage segments."""

    # gear 3: spec work, a stop, the spec gate (wait 100), preflight, a build, two
    # reviewers completing close together, checks, a fixer, a paused session, a
    # plan gate, a re-approval of the spec, and the run end.
    GEAR3 = [
        [50, "d", "spec-reviewer", 0, 40],  # design: before approval
        [80, "s", 20],                       # design (20 waiting on you, 10 design)
        [300, "gs", 100],                    # approval: 100 waiting, 120 design
        [360, "rs"],                         # run.start after approval: checks
        [400, "g", 1000],                    # a plan gate: wait capped at the 40 s segment
        [900, "d", "builder", 1, 480],       # build
        [960, "a"],                          # checks
        [1000, "c"],                         # checks
        [1001, "tp"],                        # checks
        [1300, "d", "reviewer", 1, 290],     # review
        [1301, "d", "second-family", 1],     # review, no duration
        [1400, "d", "fixer", 1, 90],         # build
        [1450, "f"],                         # checks
        [5000, "r"],                         # paused
        [5100, "d", "gap-finder", 0, 60],    # review
        [5110, "d", "scout", 0, 5],          # other role: wrap-up and other
        [5200, "s", 30],                     # 30 waiting, 60 wrap-up
        [5300, "gs", 40],                    # re-approval: 40 waiting, 60 design
        [5310, "re"],                        # wrap-up
    ]

    def test_segments_go_to_their_stages(self):
        walls = stage_walls(self.GEAR3)
        self.assertEqual(walls["design"], 50 + 10 + 120 + 60)
        self.assertEqual(walls["waiting"], 20 + 100 + 40 + 30 + 40)
        self.assertEqual(walls["checks"], 60 + 60 + 40 + 1 + 50)
        self.assertEqual(walls["build"], 500 + 99)
        self.assertEqual(walls["review"], 299 + 1 + 100)
        self.assertEqual(walls["paused"], 3550)
        self.assertEqual(walls["other"], 10 + 60 + 10)

    def test_stage_walls_add_up_to_the_run_wall(self):
        st = audit.stage_times(self.GEAR3)
        self.assertEqual(st["wall"], 5310)
        self.assertEqual(sum(v["wall"] for v in st["stages"].values()), st["wall"])
        # fractional stamps, with reviewers finishing a few ms apart, still add up exactly
        frac = [[0.0, "rs"], [12.345, "d", "builder", 1, 10.5], [20.001, "d", "reviewer", 1, 7.25],
                [20.004, "d", "second-family", 1, 7.3], [20.0041, "d", "reviewer", 1], [19.9, "c"],
                [33.333, "re"]]
        st = audit.stage_times(frac)
        self.assertEqual(st["wall"], 33.333)
        self.assertEqual(sum(v["wall"] for v in st["stages"].values()), st["wall"])

    def test_gear1_approval_point_is_run_start(self):
        walls = stage_walls([[10, "d", "builder", 0, 5], [100, "rs"], [400, "d", "builder", 1, 290], [410, "re"]])
        self.assertEqual(walls["design"], 100)  # everything up to the go, the run.start included
        self.assertEqual(walls["build"], 300)
        self.assertEqual(walls["checks"], 0)
        self.assertEqual(walls["other"], 10)

    def test_agent_time_recorded_not_recorded_and_partial(self):
        st = audit.stage_times(self.GEAR3)["stages"]
        self.assertEqual(st["build"]["agent"], 570)
        self.assertEqual((st["build"]["dispatches"], st["build"]["timed"]), (2, 2))
        self.assertEqual(st["review"]["agent"], 350)  # the second-family dispatch has no duration
        self.assertEqual((st["review"]["dispatches"], st["review"]["timed"]), (3, 2))
        self.assertEqual(st["checks"]["agent"], 0)
        self.assertEqual(st["checks"]["dispatches"], 0)
        none = audit.stage_times([[0, "rs"], [10, "d", "builder", 1], [20, "d", "fixer", 1]])["stages"]
        self.assertEqual(none["build"]["agent"], "not recorded")
        self.assertEqual(audit._agent(none["build"]), "not recorded")
        self.assertIn("from 2 of 3 dispatches", audit._agent(st["review"]))

    def test_build_minutes(self):
        st = audit.stage_times(self.GEAR3)
        walls = {k: v["wall"] for k, v in st["stages"].items()}
        expected = (5310 - walls["design"] - walls["paused"] - walls["waiting"]) / 60.0
        self.assertAlmostEqual(st["build_minutes"], expected, places=2)
        self.assertEqual(st["build_minutes"], round((5310 - 240 - 3550 - 230) / 60.0, 2))


class StageSummaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="temper-audit-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_lines(self, rid, gear, out, wall, **kw):
        h = head(rid, gear=gear, out=out, tasks=1)
        h.update(kw)
        return [h, task(1, [{"r": "builder", "d": 30, "n": 1}]),
                tl([[0, "rs"], [wall - 10, "d", "builder", 1, 30], [wall, "re"]])]

    def test_grouped_by_gear_with_totals_and_medians(self):
        path = os.path.join(self.tmp, "b.jsonl")
        write(path, [
            self.run_lines("20261210-a-aaaa", 3, "merged", 100),
            self.run_lines("20261210-b-bbbb", 3, "pr-open", 300),
            self.run_lines("20261210-c-cccc", 3, "abandoned", 1000),
            self.run_lines("20261210-d-dddd", 3, "unfinished", 2000),
            self.run_lines("20261210-e-eeee", 2, "merged", 60),
            self.run_lines("20261210-s-ffff", 3, "merged", 5000, cls="spike"),
            [head("20261201-old-0000", gear=3, tasks=1), task(1, [{"r": "builder", "d": 5}])],
            [head("20261201-cut-0001", gear=3, tasks=1), tl([[0, "rs"]], cut=12)],
        ])
        res = audit.audit([path], use_gh=False)
        sts = res["summary"]["stage_times"]
        g3 = sts["by_gear"]["3"]
        self.assertEqual(g3["runs"], 4)                    # abandoned and unfinished are counted...
        self.assertEqual(g3["median_runs"], 2)             # ...but left out of medians
        self.assertEqual(g3["wall"], 100 + 300 + 1000 + 2000)
        self.assertEqual(g3["median_wall"], 200)
        self.assertEqual(g3["stages"]["build"]["wall"], 90 + 290 + 990 + 1990)
        self.assertEqual(g3["stages"]["build"]["median_wall"], 190)
        self.assertEqual(g3["stages"]["build"]["agent"], 120)
        self.assertAlmostEqual(g3["median_build_minutes"], (100 / 60.0 + 300 / 60.0) / 2, places=2)
        self.assertAlmostEqual(g3["build_minutes"], 3400 / 60.0, places=1)
        self.assertEqual(sts["by_gear"]["2"]["runs"], 1)
        self.assertEqual(sts["spikes_left_out"], 1)
        self.assertNotIn("5000", json.dumps(sts["by_gear"]))  # the spike is left out
        self.assertEqual(sorted(sts["not_recorded_runs"]), ["20261201-cut-0001", "20261201-old-0000"])
        self.assertTrue(any("20261201-old-0000" in n and "no timeline" in n for n in res["notes"]))
        self.assertTrue(any("20261201-cut-0001" in n and "2,000-completion cap" in n for n in res["notes"]))
        runs = {f["run"]: f for f in res["runs"]}
        self.assertIsNone(runs["20261201-old-0000"]["stage_times"])
        self.assertIsNone(runs["20261201-cut-0001"]["stage_times"])
        out = io.StringIO()
        audit.main([path, "--no-gh"], stdout=out)
        text = out.getvalue()
        self.assertIn("Stage times, gear 3: 4 run(s)", text)
        self.assertIn("waiting on you", text)
        self.assertIn("wrap-up and other", text)
        self.assertIn("20261201-old-0000: pr, no PR, stops=0, tasks=1, stage times not recorded", text)

    def test_real_compacted_timeline_is_read(self):
        with open(FIXTURE, encoding="utf-8") as fh:
            events = [json.loads(l) for l in fh if l.strip()]
        lines = rec.compact_events(events, "20261205-real-abcd", start=1_800_000_000)
        facts = audit.run_facts(lines)
        self.assertEqual(facts["timeline"], "ok")
        st = facts["stage_times"]
        self.assertEqual(sum(v["wall"] for v in st["stages"].values()), st["wall"])
        self.assertGreater(st["stages"]["build"]["wall"], 0)


class MeasuresFromRecordedFiguresTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="temper-audit-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_s7_s3_count_only_timed_dispatches(self):
        run = [head("20261210-t-aaaa", tasks=2, machine=99999),
               task(1, [{"r": "builder", "d": 60, "n": 1}, {"r": "builder", "n": 2}, {"r": "reviewer", "d": 60, "n": 1}]),
               task(2, [{"r": "builder", "d": 120, "n": 1}, {"r": "builder", "d": 60, "n": 2}])]
        path = os.path.join(self.tmp, "t.jsonl")
        write(path, [run])
        s = audit.audit([path], use_gh=False)["summary"]
        self.assertEqual((s["timed_dispatches"], s["dispatches"]), (4, 5))
        self.assertEqual(s["machine_minutes_per_task"], 2.5)  # 300 s / 2 tasks; the untimed lap isn't 0, and machine isn't used
        self.assertEqual(s["repeated_work_share"], 0.2)       # 60 / 300
        out = io.StringIO()
        audit.main([path, "--no-gh"], stdout=out)
        self.assertIn("machine minutes per task (S7): 2.5 (from 4 of 5 dispatches)", out.getvalue())
        self.assertIn("repeated-work share (S3): 0.2 (from 4 of 5 dispatches)", out.getvalue())

    def test_s7_s3_not_recorded_when_no_dispatch_has_a_duration(self):
        run = [head("20261210-t-aaaa", tasks=1, machine=600), task(1, [{"r": "builder", "n": 1}])]
        path = os.path.join(self.tmp, "t.jsonl")
        write(path, [run])
        s = audit.audit([path], use_gh=False)["summary"]
        self.assertEqual(s["machine_minutes_per_task"], "not recorded")
        self.assertEqual(s["repeated_work_share"], "not recorded")

    def test_tokens_not_recorded_in_text_and_json(self):
        run = [head("20261210-t-aaaa", tasks=1), task(1, [{"r": "builder", "d": 5, "n": 1}])]
        path = os.path.join(self.tmp, "t.jsonl")
        write(path, [run])
        out = io.StringIO()
        audit.main([path, "--no-gh"], stdout=out)
        self.assertIn("input tokens per task (S8): not recorded", out.getvalue())
        out = io.StringIO()
        audit.main([path, "--no-gh", "--json"], stdout=out)
        self.assertEqual(json.loads(out.getvalue())["summary"]["input_tokens_per_task"], "not recorded")
        # only runs that recorded tokens count
        with_tokens = [head("20261210-u-bbbb", tasks=2), task(1, [{"r": "builder", "d": 5, "n": 1, "i": 800}])]
        with_tokens[0]["tin"] = 800
        write(path, [run, with_tokens])
        self.assertEqual(audit.audit([path], use_gh=False)["summary"]["input_tokens_per_task"], 400)


class NotRunDispatchTests(unittest.TestCase):
    """RC8.2, RV10: a second-family reviewer recorded "not run" is never an agent lap."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="temper-audit-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    TIMELINE = [
        [0, "rs"],
        [100, "d", "builder", 1, 50],
        [160, "d", "second-family", 1, 42.5, "nr"],  # started, then timed out
        [200, "d", "reviewer", 1, 30],
        [205, "d", "reviewer", 1],                   # resumed, no duration
        [210, "re"],
    ]

    def test_stage_times_leave_it_out_of_laps_but_it_ends_a_review_segment(self):
        st = audit.stage_times(self.TIMELINE)
        review = st["stages"]["review"]
        self.assertEqual(review["wall"], 60 + 40 + 5)  # the wait on the not-run reviewer is review time
        self.assertEqual((review["dispatches"], review["timed"]), (2, 1))
        self.assertEqual(review["agent"], 30)
        self.assertIn("from 1 of 2 dispatches", audit._agent(review))
        self.assertEqual(sum(v["wall"] for v in st["stages"].values()), st["wall"])

    def run_lines(self, outcome):
        return [head("20261210-nr-aaaa", tasks=1),
                task(1, [{"r": "builder", "d": 60, "n": 1},
                         {"r": "second-family", "d": 20, "y": "ran: 0 finding(s)"},
                         {"r": "second-family", "d": 42.5, "y": outcome},
                         {"r": "reviewer", "d": 60, "n": 1},
                         {"r": "builder", "n": 2}]),
                tl(self.TIMELINE)]

    def test_s3_s7_and_dispatch_counts_leave_it_out(self):
        # the full outcome, and the prefix --strip-summaries keeps
        for outcome in ("not run: timed out after 40s", "not run"):
            with self.subTest(outcome=outcome):
                path = os.path.join(self.tmp, "nr.jsonl")
                write(path, [self.run_lines(outcome)])
                s = audit.audit([path], use_gh=False)["summary"]
                self.assertEqual((s["timed_dispatches"], s["dispatches"]), (3, 4))
                self.assertEqual(s["machine_minutes_per_task"], round(140 / 60.0, 4))
                self.assertEqual(s["repeated_work_share"], 0)  # a second second-family lap would be repeated work
                out = io.StringIO()
                audit.main([path, "--no-gh"], stdout=out)
                self.assertIn("(from 3 of 4 dispatches)", out.getvalue())

    def test_record_from_before_the_mark_does_not_count_a_zero_duration_not_run(self):
        events = [
            {"v": 1, "t": 0, "ev": "run.start", "gear": 3, "class": "feature", "harness": "claude"},
            {"v": 1, "t": 100, "ev": "dispatch", "task": 1, "role": "builder", "duration": 50, "outcome": "ok"},
            {"v": 1, "t": 150, "ev": "dispatch", "task": 1, "role": "second-family", "duration": 0.0,
             "outcome": "not run: not configured ([reviewer] command in temper.toml)"},
            {"v": 1, "t": 200, "ev": "dispatch", "task": 1, "role": "reviewer", "duration": 30, "outcome": "ok"},
            {"v": 1, "t": 210, "ev": "run.end", "outcome": "pr-open", "pr": 3},
        ]
        lines = rec.compact_events(events, "20261201-old-abcd")
        # as an older compact wrote it: the zero-duration dispatch in the timeline, unmarked
        for l in lines:
            if l["k"] == "tl":
                l["c"] = [[0, "rs"], [100, "d", "builder", 1, 50], [150, "d", "second-family", 1, 0.0],
                          [200, "d", "reviewer", 1, 30], [210, "re"]]
        facts = audit.run_facts(lines)
        self.assertEqual((facts["dispatches"], facts["timed_dispatches"]), (2, 2))
        self.assertEqual(facts["attempt_seconds"], 80)
        review = facts["stage_times"]["stages"]["review"]
        self.assertEqual((review["dispatches"], review["timed"], review["agent"]), (1, 1, 30))
        self.assertEqual(facts["stage_times"]["wall"], 210)

    def test_not_run_laps_past_the_attempt_cap_are_left_out_of_the_count(self):
        # the final review (task 0) with more attempts than the record keeps: not-run
        # second-family laps both among the kept attempts and past the cap
        total = rec.CAP_ATTEMPTS + 6
        not_run_at = {2, 6, rec.CAP_ATTEMPTS + 1, rec.CAP_ATTEMPTS + 4}
        events = [{"v": 1, "t": 0, "ev": "run.start", "gear": 3, "class": "feature", "harness": "claude"},
                  {"v": 1, "t": 10, "ev": "dispatch", "task": 1, "role": "builder", "duration": 8, "outcome": "ok"}]
        for i in range(total):
            ev = {"v": 1, "t": 20 + 10 * i, "ev": "dispatch", "task": "final", "duration": 5}
            if i in not_run_at:
                ev.update(role="second-family", outcome="not run: timed out after 5s")
            else:
                ev.update(role="reviewer", outcome="ok")
            events.append(ev)
        events.append({"v": 1, "t": 20 + 10 * total, "ev": "run.end", "outcome": "pr-open", "pr": 3})
        lines = rec.compact_events(events, "20261210-cap-abcd")
        final = next(l for l in lines if l.get("k") == "t" and l.get("task") == 0)
        self.assertEqual((len(final["a"]), final["a_n"], final["nr_n"]), (rec.CAP_ATTEMPTS, total, 4))
        laps = 1 + total - len(not_run_at)
        h = lambda v: "h:" + v  # noqa: E731
        for label, strip in (("as compacted", None), ("strip summaries", dict(strip_summaries=True)),
                             ("strip paths", dict(strip_paths=True))):
            with self.subTest(label):
                got = [rec.strip_line(l, h, **strip) for l in lines] if strip else lines
                self.assertEqual(next(l for l in got if l.get("k") == "t" and l.get("task") == 0)["nr_n"], 4)
                facts = audit.run_facts(got)
                self.assertEqual(facts["dispatches"], laps)
                stages = facts["stage_times"]["stages"]
                self.assertEqual(sum(v.get("dispatches", 0) for v in stages.values()), laps)


class GuideNotRecordedTests(unittest.TestCase):
    def test_guide_says_tokens_read_not_recorded_only_when_no_run_recorded_them(self):
        with open(os.path.join(ROOT, "docs", "guide", "flow.md"), encoding="utf-8") as fh:
            para = next(p for p in fh.read().split("\n\n") if p.startswith('**"Not recorded"**'))
        self.assertNotIn("always", para)
        self.assertIn('Tokens read "not recorded" when none of the runs you picked recorded them', para)


class LocalSelectionTests(unittest.TestCase):
    RUNS = ("20261209-early-aaaa", "20261210-mid-bbbb", "20261211-late-cccc")

    def setUp(self):
        ctx = temp_git_repo()
        self.repo = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        base = os.path.join(self.repo, ".temper", "runs")
        for rid in self.RUNS:
            os.makedirs(os.path.join(base, rid))
            write(os.path.join(base, rid, "run.jsonl"), [[head(rid, tasks=0)]])
        self.live = "20261212-live-dddd"
        os.makedirs(os.path.join(base, self.live))
        with open(os.path.join(base, self.live, "live.jsonl"), "w") as fh:
            fh.write(json.dumps({"ev": "run.start", "t": 0}) + "\n")

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            code = audit.main(list(argv) + ["--no-gh", "--json"], stdout=out, cwd=self.repo)
        return code, (json.loads(out.getvalue()) if code == 0 else None), err.getvalue()

    def test_no_arguments_reads_every_record_and_names_uncompacted(self):
        code, data, _ = self.main()
        self.assertEqual(code, 0)
        self.assertEqual([r["run"] for r in data["runs"]], list(self.RUNS))
        self.assertTrue(any(self.live in n and "no compact record" in n for n in data["notes"]))

    def test_run_picks_records(self):
        code, data, _ = self.main("--run", self.RUNS[2], "--run", self.RUNS[0])
        self.assertEqual(code, 0)
        self.assertEqual([r["run"] for r in data["runs"]], [self.RUNS[2], self.RUNS[0]])
        self.assertFalse(any(self.live in n for n in data["notes"]))

    def test_run_refuses_unknown_and_uncompacted(self):
        code, _, err = self.main("--run", "20261201-nope-0000")
        self.assertEqual(code, 1)
        self.assertIn("no run 20261201-nope-0000", err)
        code, _, err = self.main("--run", self.live)
        self.assertEqual(code, 1)
        self.assertIn("temper_record.py compact %s" % self.live, err)
        self.assertIn("finish or abandon the run first", err)
        code, _, err = self.main("--run", "not-an-id")
        self.assertEqual(code, 1)
        self.assertIn("temper_record.py list", err)  # lists both record folders (RC2.1)

    def test_since_both_forms_bad_dates_and_empty(self):
        for form in ("2026-12-10", "20261210"):
            code, data, _ = self.main("--since", form)
            self.assertEqual(code, 0, form)
            self.assertEqual([r["run"] for r in data["runs"]], list(self.RUNS[1:]), form)
            self.assertTrue(any(self.live in n for n in data["notes"]), form)
        for bad in ("2026/12/10", "10-12-2026", "2026-13-01", "202612", "2026-1210", "yesterday"):
            code, _, err = self.main("--since", bad)
            self.assertEqual(code, 1, bad)
            self.assertIn("YYYY-MM-DD or YYYYMMDD", err, bad)
        code, _, err = self.main("--since", "2026-12-12")  # only the uncompacted run
        self.assertEqual(code, 1)
        self.assertIn("no compacted runs since 20261212", err)
        self.assertIn("temper_record.py compact", err)

    def test_empty_folder_is_refused(self):
        shutil.rmtree(os.path.join(self.repo, ".temper"))
        code, _, err = self.main()
        self.assertEqual(code, 1)
        self.assertIn("no compacted runs", err)

    def test_conflicting_selections_are_refused(self):
        rec_path = os.path.join(self.repo, ".temper", "runs", self.RUNS[0], "run.jsonl")
        for argv, words in ((("--run", self.RUNS[0], "--since", "20261201"), "--run and --since"),
                            ((rec_path, "--run", self.RUNS[0]), "--run can't be combined with record or bundle files"),
                            ((rec_path, "--since", "20261201"), "--since can't be combined with record or bundle files")):
            code, _, err = self.main(*argv)
            self.assertEqual(code, 2, argv)
            self.assertIn(words, err, argv)


class RetryMeasuresTest(unittest.TestCase):
    """Final review round 1: acceptance_retries (renamed) and verdict_retries."""

    def test_acceptance_and_verdict_retries(self):
        events = [{"ev": "run.start", "t": 0, "gear": 3, "harness": "claude"},
                  {"ev": "acceptance", "t": 1, "task": 1, "exit": 1},
                  {"ev": "dispatch", "t": 2, "task": 1, "role": "reviewer", "resumed": True,
                   "outcome": "invalid-verdict"},
                  {"ev": "dispatch", "t": 3, "task": 2, "role": "reviewer", "resumed": True,
                   "outcome": "invalid-verdict"},
                  {"ev": "dispatch", "t": 4, "task": 2, "role": "reviewer", "outcome": "ok"},
                  {"ev": "dispatch", "t": 4, "task": 2, "role": "builder", "outcome": "invalid-verdict"},
                  {"ev": "run.end", "t": 5, "outcome": "pr-open"}]
        lines = rec.compact_events(events, "20261205-retry-cccc")
        facts = audit.run_facts(lines)
        self.assertEqual(facts["verdict_retries"], 2)
        self.assertIn("acceptance_retries", facts)
        self.assertNotIn("validation_retries", facts)
        s = audit.summarize([facts])
        self.assertEqual(s["verdict_retries"], 2)
        self.assertEqual(s["acceptance_retries"], facts["acceptance_retries"])
        self.assertIn("verdict_retries=1", rec.render_lines(lines)[0] + "\n".join(rec.render_lines(lines)))


class OversizedNumbersTest(unittest.TestCase):
    """Final review round 1: a bundle number too large for a float (1e400 parses as
    inf), or an int too large to convert, reads as not recorded, never a traceback."""

    def test_1e400_in_a_bundle_reads_as_not_recorded(self):
        tmp = tempfile.mkdtemp(prefix="temper-audit-")
        self.addCleanup(shutil.rmtree, tmp, True)
        huge = "1" + "0" * 400  # a valid JSON int that no float can hold
        lines = [
            '{"k":"run","v":1,"run":"20261210-big-aaaa","out":"pr","gear":3,"tasks":1,"machine":1e400,"tin":1e400}',
            '{"k":"t","task":1,"a":[{"r":"builder","d":1e400,"n":1e400},{"r":"reviewer","d":%s,"n":1}],'
            '"a_n":1e400,"retry":1e400,"vretry":%s}' % (huge, huge),
            '{"k":"tl","start":"2026-12-10T09:00:00Z","c":[[0,"rs"],[1e400,"d","builder",1,1e400],'
            '[10,"d","builder",1,1e400],[20,"g",1e400],[%s,"d","reviewer",1,%s],[30,"s",%s],[40,"re"]]}' % (huge, huge, huge),
        ]
        path = os.path.join(tmp, "big.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        res = audit.audit([path], use_gh=False)
        facts = res["runs"][0]
        st = facts["stage_times"]
        self.assertEqual(st["wall"], 40)  # the entries with oversized times are skipped
        self.assertEqual(sum(v["wall"] for v in st["stages"].values()), st["wall"])
        self.assertEqual(st["stages"]["build"]["agent"], "not recorded")
        self.assertEqual(st["stages"]["waiting"]["wall"], 0)  # oversized waits are not recorded
        self.assertEqual((facts["timed_dispatches"], facts["dispatches"]), (0, 2))
        self.assertEqual((facts["acceptance_retries"], facts["verdict_retries"]), (0, 0))
        self.assertFalse(facts["tokens_recorded"])
        self.assertEqual(res["summary"]["machine_minutes_per_task"], "not recorded")
        out = io.StringIO()
        self.assertEqual(audit.main([path, "--no-gh"], stdout=out), 0)
        self.assertIn("(from 0 of 2 dispatches)", out.getvalue())
        out = io.StringIO()
        self.assertEqual(audit.main([path, "--no-gh", "--json"], stdout=out), 0)
        self.assertNotIn("Infinity", out.getvalue())


if __name__ == "__main__":
    unittest.main()
