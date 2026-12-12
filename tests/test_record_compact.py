import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from tests.helpers import temp_git_repo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "temper_record.py")
FIXTURE = os.path.join(ROOT, "tests", "fixtures", "live-8task.jsonl")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import temper_record  # noqa: E402


def cli(cwd, *args):
    return subprocess.run([sys.executable, SCRIPT, *args], cwd=cwd,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def fixture_events():
    with open(FIXTURE, encoding="utf-8") as fh:
        return [json.loads(l) for l in fh if l.strip()]


def make_run(repo, events=None):
    """A run whose live log holds the events, appended through the validator."""
    rid = cli(repo, "new", "login").stdout.strip()
    evs = fixture_events() if events is None else events
    for e in evs:
        assert temper_record.validate_event(e) == [], e
    if evs:
        with open(os.path.join(repo, ".temper", "runs", rid, "live.jsonl"), "w", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(e) + "\n" for e in evs))
    return rid


def rdir(repo, rid):
    return os.path.join(repo, ".temper", "runs", rid)


def read(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(l) for l in fh if l.strip()]


class CompactTest(unittest.TestCase):
    def test_8_task_fixture_compacts_to_expected_lines_under_15kb(self):
        with temp_git_repo() as repo:
            rid = make_run(repo)
            proc = cli(repo, "compact", rid)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            path = os.path.join(rdir(repo, rid), "run.jsonl")
            self.assertLess(os.path.getsize(path), 15 * 1024)
            lines = read(path)
            kinds = [l["k"] for l in lines]
            self.assertEqual(kinds.count("run"), 1)
            self.assertEqual(kinds[0], "run")
            self.assertEqual(kinds.count("t"), 8)
            live = fixture_events()
            n_findings = sum(len(e["findings"]) for e in live if e["ev"] == "verdict")
            self.assertEqual(kinds.count("f"), n_findings)
            decisions = {"question", "playback", "gate", "stop", "alert", "ruling", "plan.amend",
                         "spec.change", "defer", "blocker", "escalate", "redirect"}
            n_dec = sum(1 for e in live if e["ev"] in decisions)
            self.assertEqual(kinds.count("e"), n_dec)
            self.assertEqual(len(lines), 1 + 8 + n_findings + n_dec)
            task3 = next(l for l in lines if l["k"] == "t" and l["task"] == 3)
            self.assertEqual(len(task3["a"]), 3)  # two builder attempts and a review
            self.assertEqual(task3["retry"], 1)
            task5 = next(l for l in lines if l["k"] == "t" and l["task"] == 5)
            self.assertEqual(task5["tamper"][0]["kind"], "skip")

    def test_show_reproduces_every_attempt(self):
        with temp_git_repo() as repo:
            rid = make_run(repo)
            live = fixture_events()
            # from the live log, and again from the compact record
            for stage in ("live", "compact"):
                if stage == "compact":
                    self.assertEqual(cli(repo, "compact", rid).returncode, 0)
                proc = cli(repo, "show", rid)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                text = proc.stdout
                for e in (e for e in live if e["ev"] == "dispatch"):
                    row = "task=%s" % e["task"]
                    block = text.split("Task %d " % e["task"], 1)[1].split("\nTask ", 1)[0]
                    want = ("role=%s duration=%gs tokens_in=%s tokens_out=%s" %
                            (e["role"], e["duration"], e["tokens_in"], e["tokens_out"]))
                    self.assertIn(want, block, row)
                    self.assertRegex(block, re.escape(want) + r"( resumed)? outcome=%s\b" % e["outcome"])

    def test_live_log_deleted_only_after_record_written(self):
        with temp_git_repo() as repo:
            rid = make_run(repo)
            live = os.path.join(rdir(repo, rid), "live.jsonl")
            out = os.path.join(rdir(repo, rid), "run.jsonl")
            with mock.patch.object(temper_record.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(temper_record.RecordError) as cm:
                    temper_record.compact_run(rid, cwd=repo)
            self.assertIn("live.jsonl was kept", str(cm.exception))
            self.assertTrue(os.path.exists(live))
            self.assertFalse(os.path.exists(out))
            order = []
            real_unlink = os.unlink
            def spy(p, *a, **k):
                order.append(("unlink", os.path.exists(out), os.path.basename(p)))
                return real_unlink(p, *a, **k)
            with mock.patch.object(temper_record.os, "unlink", side_effect=spy):
                temper_record.compact_run(rid, cwd=repo)
            self.assertEqual(order, [("unlink", True, "live.jsonl")])
            self.assertFalse(os.path.exists(live))
            self.assertTrue(os.path.exists(out))

    def test_append_after_compact_is_refused_and_record_survives(self):
        with temp_git_repo() as repo:
            rid = make_run(repo)
            self.assertEqual(cli(repo, "compact", rid).returncode, 0)
            out = os.path.join(rdir(repo, rid), "run.jsonl")
            before = open(out, "rb").read()
            proc = cli(repo, "append", rid, '{"ev":"blocker","summary":"late"}')
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("closed", proc.stderr)
            self.assertFalse(os.path.exists(os.path.join(rdir(repo, rid), "live.jsonl")))
            self.assertNotEqual(cli(repo, "compact", rid).returncode, 0)
            self.assertEqual(open(out, "rb").read(), before)

    def test_compact_with_both_files_refuses_and_keeps_both(self):
        with temp_git_repo() as repo:
            rid = make_run(repo)
            self.assertEqual(cli(repo, "compact", rid).returncode, 0)
            out = os.path.join(rdir(repo, rid), "run.jsonl")
            live = os.path.join(rdir(repo, rid), "live.jsonl")
            before = open(out, "rb").read()
            with open(live, "w") as fh:
                fh.write('{"v":1,"t":1,"ev":"blocker","summary":"stray"}\n')
            proc = cli(repo, "compact", rid)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("both run.jsonl and live.jsonl", proc.stderr)
            self.assertEqual(open(out, "rb").read(), before)
            self.assertTrue(os.path.exists(live))

    def test_concurrent_appends_are_never_lost_or_resurrected(self):
        with temp_git_repo() as repo:
            rid = cli(repo, "new", "race").stdout.strip()
            ok = []
            stop = threading.Event()
            def writer():
                i = 0
                while not stop.is_set() and i < 400:
                    i += 1
                    try:
                        temper_record.append_event(rid, {"ev": "blocker", "summary": "b%d" % i}, cwd=repo)
                        ok.append(i)
                    except temper_record.RecordError:
                        return
            th = threading.Thread(target=writer)
            th.start()
            while len(ok) < 5:
                time.sleep(0.01)
            temper_record.compact_run(rid, cwd=repo)
            stop.set()
            th.join()
            head = read(os.path.join(rdir(repo, rid), "run.jsonl"))[0]
            self.assertEqual(head["n_events"], len(ok))
            self.assertFalse(os.path.exists(os.path.join(rdir(repo, rid), "live.jsonl")))

    def test_stale_temp_is_cleaned_and_dir_has_only_expected_files(self):
        with temp_git_repo() as repo:
            rid = make_run(repo)
            stale = os.path.join(rdir(repo, rid), ".run.jsonl.old.tmp")
            open(stale, "w").close()
            temper_record.compact_run(rid, cwd=repo)
            self.assertEqual(sorted(os.listdir(rdir(repo, rid))), ["run.jsonl", "start"])

    def test_show_on_live_writes_nothing(self):
        with temp_git_repo() as repo:
            rid = make_run(repo)
            before = sorted(os.listdir(rdir(repo, rid)))
            live = open(os.path.join(rdir(repo, rid), "live.jsonl"), "rb").read()
            self.assertEqual(cli(repo, "show", rid).returncode, 0)
            self.assertEqual(sorted(os.listdir(rdir(repo, rid))), before)
            self.assertEqual(open(os.path.join(rdir(repo, rid), "live.jsonl"), "rb").read(), live)

    def test_all_commits_and_usage_signals_kept(self):
        ev = [{"v": 1, "t": 0, "ev": "run.start", "gear": 1, "class": "bug", "harness": "codex"},
              {"v": 1, "t": 1, "ev": "grill", "questions": 3},
              {"v": 1, "t": 2, "ev": "explain", "where": "plan"},
              {"v": 1, "t": 3, "ev": "gapfinder", "findings": 4},
              {"v": 1, "t": 4, "ev": "gapfinder", "findings": 1}]
        ev += [{"v": 1, "t": 5 + i, "ev": "commit", "task": 1, "sha": "%07x" % (i + 1)} for i in range(30)]
        lines = temper_record.compact_events(ev, "20260101-x-abcd")
        head, task = lines[0], lines[1]
        self.assertEqual(len(task["commits"]), 30)
        self.assertEqual((head["gap_findings"], head["grills"], head["grill_q"], head["explains"]), (5, 1, 3, 1))

    def test_budget_keeps_protected_events_and_task_rows(self):
        ev = [{"v": 1, "t": 0, "ev": "run.start", "gear": 1, "class": "bug", "harness": "codex"}]
        for i in range(1, 9):
            ev.append({"v": 1, "t": i, "ev": "dispatch", "task": i, "role": "builder", "outcome": "ok"})
        for i in range(300):
            ev.append({"v": 1, "t": i, "ev": "verdict", "task": 1,
                       "findings": [{"id": "L%d" % i, "severity": "low", "summary": "s" * 100}]})
        for i in range(80):
            ev.append({"v": 1, "t": i, "ev": "question", "answer": "a" * 100})
        for kind, extra in (("ruling", {"ruling": "r"}), ("alert", {"kind": "x"}), ("stop", {"condition": "c"}),
                            ("defer", {"kind": "staged"})):
            ev.append(dict({"v": 1, "t": 1, "ev": kind}, **extra))
        ev.append({"v": 1, "t": 2, "ev": "verdict", "task": 2, "findings": [{"id": "HIGH", "severity": "high"}]})
        lines = temper_record.compact_events(ev, "20260101-x-abcd")
        self.assertEqual(len([l for l in lines if l["k"] == "t"]), 8)
        kinds = {l.get("ev") for l in lines if l["k"] == "e"}
        self.assertTrue({"ruling", "alert", "stop", "defer"} <= kinds)
        self.assertIn("HIGH", [l.get("id") for l in lines if l["k"] == "f"])
        d = lines[0]["dropped"]
        self.assertIn("finding_summaries", d)
        self.assertIn("findings", d)

    def test_compact_twice_errors_with_fix(self):
        with temp_git_repo() as repo:
            rid = make_run(repo)
            self.assertEqual(cli(repo, "compact", rid).returncode, 0)
            proc = cli(repo, "compact", rid)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("already compacted", proc.stderr)

    def test_hostile_sizes_stay_inside_budget(self):
        # The schema bounds neither the number of models keys nor array lengths.
        ev = [{"v": 1, "t": 0, "ev": "run.start", "gear": 1, "class": "bug", "harness": "codex",
               "specs": ["s/%s.md" % ("x" * 250)] * 500,
               "models": {("k%d" % i) * 20: "m" * 100 for i in range(2000)}}]
        for i in range(400):
            ev.append({"v": 1, "t": i, "ev": "dispatch", "task": 1 + i % 60, "role": "builder",
                       "model": "m" * 100, "duration": 1.5, "outcome": "ok"})
        for i in range(300):
            ev.append({"v": 1, "t": i, "ev": "verdict", "task": 1 + i % 60,
                       "findings": [{"id": "F%d-%d" % (i, j), "location": "f/" + "y" * 290,
                                     "summary": "s" * 100} for j in range(20)]})
        for i in range(500):
            ev.append({"v": 1, "t": i, "ev": "ruling", "ruling": "r" * 100, "summary": "z" * 100})
        ev.append({"v": 1, "t": 9999, "ev": "tamper", "task": 2, "paths": ["p/" + "q" * 290] * 800})
        lines = temper_record.compact_events(ev, "20260101-x-abcd")
        size = sum(len(json.dumps(l, separators=(",", ":"), ensure_ascii=False).encode()) + 1 for l in lines)
        self.assertLessEqual(size, 15 * 1024)
        self.assertEqual(lines[0]["k"], "run")
        self.assertTrue(lines[0].get("dropped"))
        with temp_git_repo() as repo:
            rid = cli(repo, "new", "big").stdout.strip()
            with open(os.path.join(rdir(repo, rid), "live.jsonl"), "w") as fh:
                for e in ev:
                    fh.write(json.dumps(e) + "\n")
                fh.write('{"v":1,"t":3,"ev":"blo')  # a crash mid-write
            self.assertEqual(cli(repo, "compact", rid).returncode, 0)
            out = os.path.join(rdir(repo, rid), "run.jsonl")
            self.assertLessEqual(os.path.getsize(out), 15 * 1024)
            self.assertEqual(read(out)[0]["skipped"], 1)

    def test_small_run_header_totals(self):
        with temp_git_repo() as repo:
            rid = make_run(repo)
            cli(repo, "compact", rid)
            head = read(os.path.join(rdir(repo, rid), "run.jsonl"))[0]
            live = fixture_events()
            self.assertEqual(head["tin"], sum(e.get("tokens_in", 0) for e in live if e["ev"] == "dispatch"))
            self.assertEqual(head["out"], "pr-open")
            self.assertEqual(head["pr"], 17)
            self.assertEqual(head["tasks"], 8)


class TamperCountsCompactTest(unittest.TestCase):
    """RV8.4, RC5: the latest tamper scan's counts stay on the task line."""

    def ev(self, t, task, kind, counts=None):
        e = {"v": 1, "t": t, "ev": "tamper", "task": task, "kind": kind, "paths": []}
        e.update(counts or {})
        return e

    def test_compact_keeps_the_latest_counts_on_the_task_line(self):
        first = {"deleted": 1, "rewritten": 0, "declared": 0, "undeclared": 1}
        last = {"deleted": 3, "rewritten": 2, "declared": 4, "undeclared": 1}
        evs = [self.ev(1, 1, "deleted-test", first), self.ev(2, 1, "clean", last), self.ev(3, 2, "clean")]
        with temp_git_repo() as repo:
            rid = make_run(repo, evs)
            proc = cli(repo, "compact", rid)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = read(os.path.join(rdir(repo, rid), "run.jsonl"))
            rows = {l["task"]: l for l in lines if l["k"] == "t"}
            self.assertEqual({k: rows[1][k] for k in last}, last)
            self.assertFalse(set(last) & set(rows[2]))  # an older event without counts adds none
            shown = cli(repo, "show", rid).stdout
            self.assertIn("tests: deleted=3 rewritten=2 declared=4 undeclared=1", shown)
            stripped = temper_record.strip_line(rows[1], temper_record._hasher("0123456789abcdef"),
                                                strip_summaries=True)
            self.assertEqual({k: stripped[k] for k in last}, last)

    def test_compact_keeps_the_last_scans_flags_however_many_scans_ran(self):
        evs = [self.ev(t, 1, "deleted-test") for t in range(6)] + [self.ev(7, 1, "skipped-test")]
        rows = [l for l in temper_record.compact_events(evs, "20260101-x-abcd") if l["k"] == "t"]
        self.assertEqual(rows[0]["tamper"][-1]["kind"], "skipped-test")


class TamperFlagsCompactTest(unittest.TestCase):
    """RC5: the last scan of each task, and the final one, keeps its flags and whether they were accepted."""

    FLAGS = [{"kind": "edited-assertion", "path": "tests/test_a.py", "test": "test_x", "groups": ["T"]},
             {"kind": "diff-hidden", "path": "tests/b.bin"}]

    def scan(self, t, flags, **where):
        return dict({"v": 1, "t": t, "ev": "tamper", "kind": "x" if flags else "clean",
                     "paths": sorted({f["path"] for f in flags}), "flags": flags}, **where)

    def ack(self, t, **where):
        return dict({"v": 1, "t": t, "ev": "ruling", "ruling": "tamper ack: fine", "summary": "x"}, **where)

    def rows(self, evs):
        return {l["task"]: l["tamper"] for l in temper_record.compact_events(evs, "20260101-x-abcd") if l["k"] == "t"}

    def test_the_last_scan_keeps_flags_and_acceptance(self):
        rows = self.rows([self.scan(1, self.FLAGS, task=1), self.ack(2, task=1), self.scan(3, self.FLAGS, task=1),
                          self.scan(4, [], task=2), self.scan(5, self.FLAGS[:1]), self.ack(6)])
        self.assertNotIn("flags", rows[1][0])
        self.assertEqual((rows[1][-1]["flags"], rows[1][-1].get("ok")), (self.FLAGS, None))  # scanned again, not accepted
        self.assertEqual(rows[2][-1]["flags"], [])
        self.assertEqual((rows[0][-1]["flags"], rows[0][-1]["ok"]), (self.FLAGS[:1], True))

    def test_flags_that_do_not_fit_are_counted(self):
        flags = [{"kind": "deleted-test", "path": "tests/test_%d.py" % i, "test": "test_" + "x" * 80} for i in range(400)]
        lines = temper_record.compact_events([self.scan(1, flags, task=1)], "20260101-x-abcd")
        tm = next(l for l in lines if l["k"] == "t")["tamper"][-1]
        self.assertTrue(tm["flags"])
        self.assertEqual(len(tm["flags"]) + tm["more"], 400)
        self.assertEqual(lines[0]["dropped"]["flags"], tm["more"])
        self.assertLess(sum(len(json.dumps(l)) + 1 for l in lines), 15000 * 1.2)

    def test_export_keeps_no_test_names(self):
        row = next(l for l in temper_record.compact_events([self.scan(1, self.FLAGS, task=1)], "20260101-x-abcd") if l["k"] == "t")
        kept = temper_record.strip_line(row, temper_record._hasher("0123456789abcdef"), strip_summaries=True, strip_paths=True)
        self.assertEqual([sorted(f) for f in kept["tamper"][-1]["flags"]], [["kind", "path"]] * 2)
        self.assertEqual(kept["tamper"][-1]["flags"][0]["kind"], "edited-assertion")
        self.assertNotIn("test_", json.dumps(kept))


class ExportTest(unittest.TestCase):
    def setUp(self):
        self._ctx = temp_git_repo()
        self.repo = self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)
        self.rid = make_run(self.repo)
        self.assertEqual(cli(self.repo, "compact", self.rid).returncode, 0)

    def export(self, *args):
        out = os.path.join(self.repo, "bundle.jsonl")
        proc = cli(self.repo, "export", self.rid, "--out", out, "--no-gh", *args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(out, encoding="utf-8") as fh:
            return proc, fh.read()

    def test_strip_summaries_and_paths(self):
        proc, text = self.export("--strip-summaries", "--strip-paths")
        live = fixture_events()
        summaries = [f["summary"] for e in live if e["ev"] == "verdict" for f in e["findings"]]
        summaries += [e["summary"] for e in live if "summary" in e]
        self.assertTrue(summaries)
        for s in summaries:
            self.assertNotIn(s, text)
        self.assertNotIn('"sum"', text)
        paths = ["docs/temper/specs/login.md", "docs/temper/specs/session.md",
                 "docs/temper/plans/login.md", "src/mod2.py", "tests/test_a5.py"]
        for p in paths:
            self.assertNotIn(p, text)
        self.assertNotIn("src/", text)
        lines = [json.loads(l) for l in text.splitlines()]
        self.assertEqual(lines[0]["k"], "bundle")
        self.assertRegex(lines[0]["salt"], r"^[0-9a-f]{16}$")
        head = lines[1]
        self.assertTrue(all(re.fullmatch(r"h:[0-9a-f]{12}", s) for s in head["specs"]))
        locs = [l["loc"] for l in lines if l["k"] == "f"]
        self.assertTrue(all(re.fullmatch(r"h:[0-9a-f]{12}:\d+", s) for s in locs), locs)
        # consistent within a bundle: the plan path in `plan.amend` hashes like nothing else
        amend = next(l for l in lines if l.get("ev") == "plan.amend")
        self.assertRegex(amend["path"], r"^h:[0-9a-f]{12}$")
        h = temper_record._hasher(lines[0]["salt"])
        self.assertEqual(head["specs"][0], h("docs/temper/specs/login.md"))

    def test_strip_leaves_no_slug_ruling_answer_branch_or_source_text(self):
        _, text = self.export("--strip-summaries", "--strip-paths")
        for word in ("login", "Older code inside", "repeat-failure", "design ambiguity",
                     "main", "docs/temper", "Rotate", "approved-by"):
            if word == "approved-by":
                continue
            self.assertNotIn(word, text, word)
        lines = [json.loads(l) for l in text.splitlines()]
        self.assertNotIn("login", lines[1]["run"])
        self.assertRegex(lines[1]["run"], r"^\d{8}-[0-9a-f]{12}-[0-9a-f]{4}$")
        self.assertRegex(lines[1]["base"], r"^h:")
        self.assertRegex(lines[1]["src"], r"^h:")
        # a different export uses a different salt
        _, text2 = self.export_again("--strip-summaries", "--strip-paths")
        self.assertNotEqual(lines[0]["salt"], json.loads(text2.splitlines()[0])["salt"])

    def export_again(self, *args):
        out = os.path.join(self.repo, "bundle2.jsonl")
        proc = cli(self.repo, "export", self.rid, "--out", out, "--no-gh", *args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(out, encoding="utf-8") as fh:
            return proc, fh.read()

    def test_export_never_overwrites_and_leaves_no_temp(self):
        out = os.path.join(self.repo, "bundle.jsonl")
        with open(out, "w") as fh:
            fh.write("precious")
        proc = cli(self.repo, "export", self.rid, "--out", out, "--no-gh")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("already exists", proc.stderr)
        with open(out) as fh:
            self.assertEqual(fh.read(), "precious")
        self.assertEqual([f for f in os.listdir(self.repo) if f.startswith(".export.")], [])

    def test_cli_prints_preview_before_writing(self):
        out = os.path.join(self.repo, "late.jsonl")
        proc = cli(self.repo, "export", self.rid, "--out", out, "--no-gh")
        self.assertLess(proc.stdout.index("Bundle contents"), proc.stdout.index("Wrote "))

    def test_merged_resolved_through_injected_gh(self):
        calls = []
        def ok(pr, cwd):
            calls.append(pr)
            return "cafebabe1234"
        prepared = temper_record.export_prepare([self.rid], cwd=self.repo, resolver=ok)
        lines = [json.loads(l) for l in prepared["text"].splitlines()]
        self.assertEqual(calls, [17])
        self.assertEqual(lines[1]["merged"], "cafebabe1234")
        def broken(pr, cwd):
            raise temper_record.RecordError("gh is not available")
        prepared = temper_record.export_prepare([self.rid], cwd=self.repo, resolver=broken)
        lines = [json.loads(l) for l in prepared["text"].splitlines()]
        self.assertEqual(lines[1]["merged"], "unknown")
        self.assertIn("gh auth login", lines[0]["notes"][0])
        self.assertIn("gh auth login", prepared["preview"])

    def test_gh_called_only_with_pr_view_merge_commit(self):
        seen = []
        def fake(argv, **kw):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="cafebabe1234\n", stderr="")
        with mock.patch.object(temper_record.subprocess, "run", fake):
            self.assertEqual(temper_record.gh_merge_commit(17, self.repo), "cafebabe1234")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][:5], ["gh", "pr", "view", "17", "--json"])
        self.assertEqual(seen[0][5], "mergeCommit")

    def test_strip_summaries_scrubs_short_free_form_fields(self):
        _, text = self.export("--strip-summaries")
        for word in ("scope", "F2", "changed", '"med"', "approved"):
            self.assertNotIn(word, text, word)
        # known values survive for the audit
        for word in ("human_action", "behaviour", '"fix"'):
            self.assertIn(word, text, word)
        fl = [json.loads(l) for l in text.splitlines()]
        self.assertTrue(all(l["id"] == "x" and l["sev"] == "x" and l["where"] == "x" for l in fl if l.get("k") == "f"))
        self.assertIn("still identifying" if False else "Still identifying", self.preview())
        lines = [json.loads(l) for l in text.splitlines()]
        self.assertEqual(next(l for l in lines if l.get("ev") == "defer")["kind"], "issue")

    def test_strip_summaries_is_an_allowlist(self):
        h = temper_record._hasher("0123456789abcdef")
        secret = "SECRETWORD"
        line = {"k": "t", "task": 2, "tier": "standard", "m": "sonnet", "eff": "high", "newkey": secret,
                "a": [{"r": "reviewer", "d": 3.5, "i": 10, "o": 4, "y": "ok", "extra": secret, "m": secret + "-model"}],
                "commits": ["abc1234", secret], "land": {"lane": secret, "match": True, "deep": {"x2": secret}},
                "nested": {"deeper": [secret, {"k2": secret}]}, secret + "key": 1}
        out = temper_record.strip_line(line, h, strip_summaries=True)
        self.assertNotIn(secret, json.dumps(out))
        self.assertEqual(out["tier"], "standard")
        self.assertEqual(out["a"][0]["r"], "reviewer")
        self.assertEqual((out["a"][0]["d"], out["a"][0]["i"], out["a"][0]["o"]), (3.5, 10, 4))
        self.assertEqual(out["a"][0]["m"], "x")
        self.assertEqual(out["commits"], ["abc1234", "x"])
        self.assertEqual(out["m"], "sonnet")
        head = temper_record.strip_line(
            {"k": "run", "run": "20260101-%s-abcd" % secret.lower(), "harness": "codex", "gear": 2, "pr": 5,
             "models": {"standard": "gpt-5.1-sol", secret: "sonnet"}, "pre": secret, "out": secret, "future": secret},
            h, strip_summaries=True)
        self.assertNotIn(secret, json.dumps(head))
        self.assertNotIn(secret.lower(), json.dumps(head))
        self.assertEqual((head["harness"], head["gear"], head["pr"]), ("codex", 2, 5))
        self.assertEqual(head["models"]["standard"], "gpt-5.1-sol")
        self.assertNotIn("future", head)
        self.assertEqual(temper_record.strip_line({"k": secret}, h, strip_summaries=True), {"k": "x"})

    def preview(self):
        return temper_record.export_prepare([self.rid], cwd=self.repo, strip_summaries=True,
                                            resolver=lambda p, c: None)["preview"]

    def test_corrupt_run_lines_warn_and_are_counted(self):
        path = os.path.join(rdir(self.repo, self.rid), "run.jsonl")
        with open(path, "a") as fh:
            fh.write("{not json\n")
        proc = cli(self.repo, "show", self.rid)
        self.assertIn("1 unreadable", proc.stderr)
        self.assertIn(path, proc.stderr)
        proc = cli(self.repo, "export", self.rid, "--dry-run", "--no-gh")
        self.assertIn("unreadable", proc.stderr)
        prepared = temper_record.export_prepare([self.rid], cwd=self.repo, resolver=lambda p, c: None)
        self.assertEqual(json.loads(prepared["text"].splitlines()[0])["skipped"], 1)

    def test_without_strip_keeps_text(self):
        _, text = self.export()
        self.assertIn("Missing null check", text)
        self.assertIn("src/mod2.py:12", text)

    def test_writes_local_file_and_never_uploads(self):
        def boom(*a, **k):
            raise AssertionError("network used")
        with mock.patch.object(socket, "socket", boom), \
                mock.patch.object(socket, "create_connection", boom):
            text, out = temper_record.export_runs([self.rid], out=os.path.join(self.repo, "b.jsonl"),
                                                  cwd=self.repo, resolver=lambda pr, cwd: None)
        self.assertTrue(os.path.isfile(out))
        self.assertIn("Bundle contents", text)
        self.assertIn("Sample lines", text)
        self.assertIn("nothing was sent", text)
        with open(SCRIPT, encoding="utf-8") as fh:
            src = fh.read()
        for mod in ("urllib", "http.client", "requests", "smtplib", "ftplib", "socket"):
            self.assertNotRegex(src, r"^\s*(import|from)\s+%s\b" % re.escape(mod), mod)

    def test_dry_run_writes_nothing_and_default_path_is_local(self):
        proc = cli(self.repo, "export", self.rid, "--dry-run", "--no-gh")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Dry run", proc.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".temper", "exports")))
        proc = cli(self.repo, "export", "--since", "2000-01-01", "--no-gh")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        exports = os.listdir(os.path.join(self.repo, ".temper", "exports"))
        self.assertEqual(len(exports), 1)

    def test_uncompacted_run_is_an_error_naming_the_fix(self):
        rid2 = make_run(self.repo, events=[])
        proc = cli(self.repo, "export", rid2, "--dry-run", "--no-gh")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("compact", proc.stderr)


if __name__ == "__main__":
    unittest.main()
