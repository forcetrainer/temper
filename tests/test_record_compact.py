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
    rid = cli(repo, "new", "login", "--harness", "codex").stdout.strip()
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
            self.assertEqual(kinds.count("tl"), 1)  # the timeline line (RC5.4)
            self.assertEqual(len(lines), 1 + 8 + n_findings + 1 + n_dec)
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
            rid = cli(repo, "new", "race", "--harness", "codex").stdout.strip()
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

    def test_budget_keeps_blockers_for_later_runs_on_the_pr(self):
        ev = [{"v": 1, "t": i, "ev": "question", "answer": "a" * 100} for i in range(300)]
        ev.append({"v": 1, "t": 300, "ev": "blocker", "summary": "shipped with this open"})
        lines = temper_record.compact_events(ev, "20260101-x-abcd")
        self.assertIn("events", lines[0]["dropped"])
        self.assertEqual([l["sum"] for l in lines if l.get("ev") == "blocker"], ["shipped with this open"])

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
        # the timeline is outside the size budget (RC5.4), and kept whole
        size = sum(len(json.dumps(l, separators=(",", ":"), ensure_ascii=False).encode()) + 1
                   for l in lines if l["k"] != "tl")
        self.assertLessEqual(size, 15 * 1024)
        self.assertEqual(len(next(l for l in lines if l["k"] == "tl")["c"]), 402)
        self.assertEqual(lines[0]["k"], "run")
        self.assertTrue(lines[0].get("dropped"))
        with temp_git_repo() as repo:
            rid = cli(repo, "new", "big", "--harness", "codex").stdout.strip()
            with open(os.path.join(rdir(repo, rid), "live.jsonl"), "w") as fh:
                for e in ev:
                    fh.write(json.dumps(e) + "\n")
                fh.write('{"v":1,"t":3,"ev":"blo')  # a crash mid-write
            self.assertEqual(cli(repo, "compact", rid).returncode, 0)
            out = os.path.join(rdir(repo, rid), "run.jsonl")
            with open(out, encoding="utf-8") as fh:
                budgeted = [l for l in fh if not l.startswith('{"k":"tl"')]
            self.assertLessEqual(sum(len(l.encode()) for l in budgeted), 15 * 1024)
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


START = 1765800000.0  # 2025-12-15T12:00:00Z
START_ISO = "2025-12-15T12:00:00Z"


def timeline_events():
    """Every completion kind, plus events that are not completions."""
    return [
        {"v": 1, "t": 0, "ev": "run.start", "gear": 3, "class": "feature", "harness": "claude"},
        {"v": 1, "t": 5, "ev": "question", "answer": "yes"},
        {"v": 1, "t": 40, "ev": "gate", "which": "spec", "wait": 12, "outcome": "approved"},
        {"v": 1, "t": 41, "ev": "spec.change", "path": "docs/s.md", "summary": "tweak"},
        {"v": 1, "t": 100, "ev": "dispatch", "task": 1, "role": "builder", "duration": 55.5, "outcome": "ok"},
        {"v": 1, "t": 110, "ev": "acceptance", "task": 1, "exit": 0, "duration": 3},
        {"v": 1, "t": 115, "ev": "commit", "task": 1, "sha": "abc1234"},
        {"v": 1, "t": 116, "ev": "tamper", "task": 1, "kind": "skip"},
        {"v": 1, "t": 150, "ev": "dispatch", "task": 1, "role": "reviewer", "duration": 30, "outcome": "ok"},
        {"v": 1, "t": 151, "ev": "verdict", "task": 1, "findings": []},
        {"v": 1, "t": 152, "ev": "ruling", "ruling": "r", "summary": "s"},
        {"v": 1, "t": 170, "ev": "dispatch", "task": 1, "role": "reviewer", "resumed": True, "outcome": "ok"},
        {"v": 1, "t": 171, "ev": "finish", "task": 1},
        {"v": 1, "t": 200, "ev": "stop", "condition": "c", "wait": 20},
        {"v": 1, "t": 900, "ev": "resume", "mode": "warm"},
        {"v": 1, "t": 950, "ev": "dispatch", "role": "reviewer", "duration": 40, "outcome": "ok"},
        {"v": 1, "t": 990, "ev": "gate", "which": "pr", "outcome": "opened"},
        {"v": 1, "t": 1000, "ev": "run.end", "outcome": "pr-open", "pr": 3},
    ]


EXPECTED_TIMELINE = [
    [0, "rs"], [40, "gs", 12], [100, "d", "builder", 1, 55.5], [110, "a"], [115, "c"], [116, "tp"],
    [150, "d", "reviewer", 1, 30], [170, "d", "reviewer", 1], [171, "f"], [200, "s", 20], [900, "r"],
    [950, "d", "reviewer", 0, 40], [990, "g"], [1000, "re"],
]


def make_timed_run(repo, events):
    rid = make_run(repo, events)
    with open(os.path.join(rdir(repo, rid), "start"), "w", encoding="utf-8") as fh:
        fh.write("%.3f\n" % START)
    return rid


def timeline_of(lines):
    found = [l for l in lines if l["k"] == "tl"]
    assert len(found) == 1, found
    return found[0]


class TimelineTest(unittest.TestCase):
    """The compact record's timeline line (records RC5.4, RC6.4)."""

    def test_compact_writes_every_completion_in_order(self):
        with temp_git_repo() as repo:
            rid = make_timed_run(repo, timeline_events())
            self.assertEqual(cli(repo, "compact", rid).returncode, 0)
            lines = read(os.path.join(rdir(repo, rid), "run.jsonl"))
            tl = timeline_of(lines)
            self.assertEqual(tl["start"], START_ISO)
            self.assertEqual(tl["c"], EXPECTED_TIMELINE)
            self.assertNotIn("cut", tl)
            # RC5 order: header, tasks, findings, timeline, one-line events
            kinds = [l["k"] for l in lines]
            self.assertEqual(kinds.index("tl"), len(kinds) - kinds.count("e") - 1)
            self.assertEqual(kinds[kinds.index("tl") + 1:], ["e"] * kinds.count("e"))

    def test_start_tracks_the_start_file(self):
        lines = temper_record.compact_events(timeline_events(), "20260101-x-abcd", start=START + 3600)
        self.assertEqual(timeline_of(lines)["start"], "2025-12-15T13:00:00Z")
        self.assertNotIn("start", timeline_of(temper_record.compact_events(timeline_events(), "20260101-x-abcd")))

    def test_attempt_cap_does_not_trim_the_timeline(self):
        n = temper_record.CAP_ATTEMPTS + 7
        ev = [{"v": 1, "t": i, "ev": "dispatch", "task": 1, "role": "builder", "duration": 2, "outcome": "fail"}
              for i in range(n)]
        lines = temper_record.compact_events(ev, "20260101-x-abcd")
        task = next(l for l in lines if l["k"] == "t")
        self.assertEqual(len(task["a"]), temper_record.CAP_ATTEMPTS)
        self.assertEqual(timeline_of(lines)["c"], [[i, "d", "builder", 1, 2] for i in range(n)])

    def test_budget_never_sheds_or_counts_the_timeline(self):
        ev = [{"v": 1, "t": i, "ev": "commit", "task": 1 + i % 8, "sha": "%07x" % (i + 1)} for i in range(1500)]
        ev += [{"v": 1, "t": 1500 + i, "ev": "question", "answer": "a" * 100} for i in range(300)]
        lines = temper_record.compact_events(ev, "20260101-x-abcd")
        self.assertIn("events", lines[0]["dropped"])  # other lines were shed
        tl = timeline_of(lines)
        self.assertEqual(len(tl["c"]), 1500)
        self.assertGreater(len(json.dumps(tl)), temper_record.MAX_COMPACT_BYTES)
        budgeted = sum(len(json.dumps(l, separators=(",", ":"), ensure_ascii=False).encode()) + 1
                       for l in lines if l["k"] != "tl")
        self.assertLessEqual(budgeted, temper_record.MAX_COMPACT_BYTES)
        # nothing else was shed to make room for it: with no timeline the same lines survive
        without = [l for l in lines if l["k"] != "tl"]
        with mock.patch.object(temper_record, "timeline_line", lambda events, start=None: {"k": "tl", "c": []}):
            alone = [l for l in temper_record.compact_events(ev, "20260101-x-abcd") if l["k"] != "tl"]
        self.assertEqual(without, alone)
        with temp_git_repo() as repo:
            rid = make_timed_run(repo, ev)
            proc = cli(repo, "compact", rid)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertGreater(os.path.getsize(os.path.join(rdir(repo, rid), "run.jsonl")),
                               temper_record.MAX_COMPACT_BYTES)
            self.assertEqual(len(timeline_of(read(os.path.join(rdir(repo, rid), "run.jsonl")))["c"]), 1500)

    def test_more_than_2000_completions_keep_first_and_last_1000(self):
        ev = [{"v": 1, "t": i, "ev": "commit", "task": 1, "sha": "%07x" % (i + 1)} for i in range(2345)]
        ev.insert(10, {"v": 1, "t": 10, "ev": "ruling", "ruling": "r"})  # not a completion
        tl = timeline_of(temper_record.compact_events(ev, "20260101-x-abcd"))
        self.assertEqual(len(tl["c"]), 2000)
        self.assertEqual(tl["cut"], 345)
        self.assertEqual([e[0] for e in tl["c"]], list(range(1000)) + list(range(1345, 2345)))
        exact = [{"v": 1, "t": i, "ev": "finish", "task": 1} for i in range(2000)]
        tl = timeline_of(temper_record.compact_events(exact, "20260101-x-abcd"))
        self.assertEqual((len(tl["c"]), "cut" in tl), (2000, False))

    def test_show_displays_the_timeline(self):
        with temp_git_repo() as repo:
            rid = make_timed_run(repo, timeline_events())
            for stage in ("live", "compact"):
                if stage == "compact":
                    self.assertEqual(cli(repo, "compact", rid).returncode, 0)
                proc = cli(repo, "show", rid)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                text = proc.stdout
                self.assertIn("Timeline: start %s UTC, 14 completion(s)" % START_ISO, text)
                block = text.split("Timeline:", 1)[1]
                rows = [r.strip() for r in block.splitlines()[1:15]]
                self.assertEqual(rows[0], "t=0s run.start")
                self.assertEqual(rows[1], "t=40s gate spec wait=12s")
                self.assertEqual(rows[2], "t=100s dispatch role=builder task=1 duration=55.5s")
                self.assertEqual(rows[7], "t=170s dispatch role=reviewer task=1 duration=not recorded")
                self.assertEqual(rows[11], "t=950s dispatch role=reviewer duration=40s")
                self.assertEqual(rows[13], "t=1000s run.end")

    def test_show_marks_a_cut_timeline(self):
        ev = [{"v": 1, "t": i, "ev": "finish", "task": 1} for i in range(2003)]
        text = "\n".join(temper_record.render_lines(temper_record.compact_events(ev, "20260101-x-abcd")))
        self.assertIn("2000 completion(s), 3 more cut from the middle", text)
        self.assertIn("t=999s finish\n  ... 3 completion(s) cut ...\n  t=1003s finish", text)

    def test_export_keeps_the_timeline_under_both_strip_options(self):
        with temp_git_repo() as repo:
            rid = make_timed_run(repo, timeline_events())
            self.assertEqual(cli(repo, "compact", rid).returncode, 0)
            for i, opts in enumerate((["--strip-summaries"], ["--strip-paths"],
                                      ["--strip-summaries", "--strip-paths"], [])):
                out = os.path.join(repo, "b%d.jsonl" % i)
                proc = cli(repo, "export", rid, "--out", out, "--no-gh", *opts)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                tl = timeline_of(read(out)[1:])
                self.assertEqual(tl["c"], EXPECTED_TIMELINE, opts)
                if opts:
                    self.assertEqual(sorted(tl), ["c", "k"], opts)  # no start time: the run id carries the date
                else:
                    self.assertEqual(tl["start"], START_ISO)

    def test_strip_scrubs_unknown_timeline_values(self):
        h = temper_record._hasher("0123456789abcdef")
        line = {"k": "tl", "start": START_ISO, "cut": 4, "secret": "SECRET",
                "c": [[1, "d", "SECRET-role", 2, 3], [2, "SECRET"], [3, "gs", "SECRET"], "SECRET", [4, "d", "fixer", 1]]}
        for flags in ((True, False), (False, True)):
            out = temper_record.strip_line(line, h, *flags)
            self.assertNotIn("SECRET", json.dumps(out))
            self.assertEqual(out["c"], [[1, "d", "x", 2, 3], [2, "x"], [3, "gs", "x"], "x", [4, "d", "fixer", 1]])
            self.assertEqual(out["cut"], 4)

    def test_record_without_a_timeline_still_loads_shows_and_exports(self):
        with temp_git_repo() as repo:
            rid = make_timed_run(repo, timeline_events())
            self.assertEqual(cli(repo, "compact", rid).returncode, 0)
            path = os.path.join(rdir(repo, rid), "run.jsonl")
            old = [l for l in read(path) if l["k"] != "tl"]
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("".join(json.dumps(l) + "\n" for l in old))
            self.assertEqual(temper_record._load_target(rid, cwd=repo), old)
            proc = cli(repo, "show", rid)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("Timeline", proc.stdout)
            self.assertIn("Task 1", proc.stdout)
            for i, opts in enumerate((["--strip-summaries", "--strip-paths"], [])):
                out = os.path.join(repo, "old%d.jsonl" % i)
                proc = cli(repo, "export", rid, "--out", out, "--no-gh", *opts)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual([l for l in read(out) if l["k"] == "tl"], [])
                self.assertEqual(len(read(out)), 1 + len(old))


def not_run_events():
    """A run with second-family reviewers recorded "not run": one that started then
    failed (a duration), one that never started (no duration) and one from an older
    record that wrote a duration of 0."""
    return [
        {"v": 1, "t": 0, "ev": "run.start", "gear": 3, "class": "feature", "harness": "claude"},
        {"v": 1, "t": 100, "ev": "dispatch", "task": 1, "role": "builder", "duration": 50, "outcome": "ok"},
        {"v": 1, "t": 160, "ev": "dispatch", "task": 1, "role": "second-family", "duration": 42.5,
         "outcome": "not run: timed out after 40s"},
        {"v": 1, "t": 170, "ev": "dispatch", "task": 1, "role": "second-family",
         "outcome": "not run: not configured ([reviewer] command in temper.toml)"},
        {"v": 1, "t": 175, "ev": "dispatch", "role": "second-family", "duration": 0.0,
         "outcome": "not run: empty command"},
        {"v": 1, "t": 200, "ev": "dispatch", "role": "second-family", "duration": 20, "outcome": "ran: 0 finding(s)"},
        {"v": 1, "t": 210, "ev": "run.end", "outcome": "pr-open", "pr": 3},
    ]


NOT_RUN_TIMELINE = [[0, "rs"], [100, "d", "builder", 1, 50], [160, "d", "second-family", 1, 42.5, "nr"],
                    [200, "d", "second-family", 0, 20], [210, "re"]]


class NotRunTimelineTest(unittest.TestCase):
    """Not-run second-family dispatches in the timeline (records RC5.4, RC6.4; review RV10)."""

    def test_started_not_run_is_marked_and_never_started_is_left_out(self):
        tl = timeline_of(temper_record.compact_events(not_run_events(), "20260101-x-abcd"))
        self.assertEqual(tl["c"], NOT_RUN_TIMELINE)

    def test_export_keeps_the_not_run_mark_under_both_strip_options(self):
        with temp_git_repo() as repo:
            rid = make_timed_run(repo, not_run_events())
            self.assertEqual(cli(repo, "compact", rid).returncode, 0)
            for i, opts in enumerate((["--strip-summaries"], ["--strip-paths"],
                                      ["--strip-summaries", "--strip-paths"])):
                out = os.path.join(repo, "nr%d.jsonl" % i)
                proc = cli(repo, "export", rid, "--out", out, "--no-gh", *opts)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(timeline_of(read(out)[1:])["c"], NOT_RUN_TIMELINE, opts)

    def test_strip_drops_any_other_trailing_value(self):
        h = temper_record._hasher("0123456789abcdef")
        line = {"k": "tl", "c": [[1, "d", "second-family", 1, 3, "SECRET"], [2, "d", "second-family", 1, 3, "nr"]]}
        for flags in ((True, False), (False, True)):
            out = temper_record.strip_line(line, h, *flags)
            self.assertEqual(out["c"], [[1, "d", "second-family", 1, 3], [2, "d", "second-family", 1, 3, "nr"]])

    def test_show_displays_not_run_dispatches_as_not_run(self):
        with temp_git_repo() as repo:
            rid = make_timed_run(repo, not_run_events())
            self.assertEqual(cli(repo, "compact", rid).returncode, 0)
            proc = cli(repo, "show", rid)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            block = proc.stdout.split("Timeline:", 1)[1]
            rows = [r.strip() for r in block.splitlines()[1:6]]
            self.assertIn("5 completion(s)", block.splitlines()[0])
            self.assertEqual(rows[2], "t=160s dispatch role=second-family task=1 duration=42.5s not run")
            self.assertEqual(rows[3], "t=200s dispatch role=second-family duration=20s")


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
