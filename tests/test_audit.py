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
    rid = rec.new_run("login", cwd=repo)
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


if __name__ == "__main__":
    unittest.main()
