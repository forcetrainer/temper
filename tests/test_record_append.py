import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

from tests.helpers import temp_git_repo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "temper_record.py")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import temper_record  # noqa: E402


def cli(cwd, *args):
    return subprocess.run(
        [sys.executable, SCRIPT, *args], cwd=cwd,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def new_run(repo, slug="add-login"):
    proc = cli(repo, "new", slug)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def live_lines(repo, run_id):
    path = os.path.join(repo, ".temper", "runs", run_id, "live.jsonl")
    with open(path, encoding="utf-8") as fh:
        return [json.loads(l) for l in fh if l.strip()]


DISPATCH = {"ev": "dispatch", "t": 12.5, "task": 3, "role": "builder", "tier": "standard",
            "attempt": 1, "duration": 30.2, "tokens_in": 1000, "tokens_out": 200, "outcome": "ok"}


class AppendTest(unittest.TestCase):
    def test_valid_dispatch_appends_one_line_with_v_and_t(self):
        with temp_git_repo() as repo:
            rid = new_run(repo)
            proc = cli(repo, "append", rid, json.dumps(DISPATCH))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = live_lines(repo, rid)
            self.assertEqual(len(lines), 1)
            self.assertEqual(lines[0]["v"], 1)
            self.assertEqual(lines[0]["t"], 12.5)
            self.assertEqual(lines[0]["ev"], "dispatch")

    def test_v_and_t_default_when_omitted(self):
        with temp_git_repo() as repo:
            rid = new_run(repo)
            proc = cli(repo, "append", rid, '{"ev":"blocker","summary":"waiting on API key"}')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            line = live_lines(repo, rid)[0]
            self.assertEqual(line["v"], 1)
            self.assertGreaterEqual(line["t"], 0)

    def test_stdin_input(self):
        with temp_git_repo() as repo:
            rid = new_run(repo)
            proc = subprocess.run([sys.executable, SCRIPT, "append", rid, "-"], cwd=repo,
                                  input=json.dumps(DISPATCH), stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(len(live_lines(repo, rid)), 1)

    def assert_rejected(self, event, *needles):
        with temp_git_repo() as repo:
            rid = new_run(repo)
            proc = cli(repo, "append", rid, json.dumps(event))
            self.assertNotEqual(proc.returncode, 0)
            for n in needles:
                self.assertIn(n, proc.stderr)
            path = os.path.join(repo, ".temper", "runs", rid, "live.jsonl")
            self.assertFalse(os.path.exists(path), "nothing may be written for an invalid event")

    def test_unknown_ev_rejected(self):
        self.assert_rejected({"ev": "nope", "t": 1}, "ev", "nope")

    def test_missing_ev_rejected(self):
        self.assert_rejected({"t": 1}, "ev")

    def test_missing_required_field_rejected(self):
        event = {k: v for k, v in DISPATCH.items() if k != "role"}
        self.assert_rejected(event, "role", "missing")

    def test_summary_over_100_chars_rejected(self):
        self.assert_rejected({"ev": "blocker", "t": 1, "summary": "x" * 101}, "summary", "101", "100")

    def test_summary_of_exactly_100_chars_accepted(self):
        with temp_git_repo() as repo:
            rid = new_run(repo)
            proc = cli(repo, "append", rid, json.dumps({"ev": "blocker", "t": 1, "summary": "x" * 100}))
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_nested_finding_summary_limit(self):
        event = {"ev": "verdict", "t": 1, "task": 2,
                 "findings": [{"id": "F1", "summary": "y" * 150}]}
        self.assert_rejected(event, "findings.0.summary")

    def test_forbidden_fields_rejected(self):
        for field in ("output", "env", "content", "brief", "prompt", "transcript", "stdout"):
            with self.subTest(field=field):
                event = dict(DISPATCH)
                event[field] = "anything"
                self.assert_rejected(event, field, "remove")

    def test_multiline_value_rejected(self):
        self.assert_rejected({"ev": "blocker", "t": 1, "summary": "line one\nline two"}, "summary", "single line")

    def test_wrong_type_and_bad_enum(self):
        self.assert_rejected(dict(DISPATCH, attempt="one"), "attempt", "integer")
        self.assert_rejected({"ev": "resume", "t": 1, "mode": "tepid"}, "mode", "warm")

    def test_invalid_json_and_unknown_run(self):
        with temp_git_repo() as repo:
            rid = new_run(repo)
            proc = cli(repo, "append", rid, "{not json")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("JSON", proc.stderr)
            proc = cli(repo, "append", "20260101-ghost-abcd", json.dumps(DISPATCH))
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("temper_record.py new", proc.stderr)
            proc = cli(repo, "append", "../../etc", json.dumps(DISPATCH))
            self.assertNotEqual(proc.returncode, 0)

    def test_removed_lanes_and_speedup_fields_are_rejected(self):
        for ex in ({"ev": "plan", "path": "docs/temper/plans/x.md", "tasks": 8, "lanes": 2},
                   {"ev": "run.end", "outcome": "pr", "wall": 900, "speedup": 1.3}):
            with self.subTest(ev=ex["ev"]):
                self.assertNotEqual(temper_record.validate_event(dict(ex, v=1, t=1.0)), [])

    def test_every_rc4_event_type_has_a_valid_example(self):
        examples = [
            {"ev": "explain", "where": "gate 1"}, {"ev": "grill", "questions": 4},
            {"ev": "run.start", "gear": 3, "class": "feature", "harness": "claude",
             "models": {"builder": "sonnet"}, "specs": ["docs/temper/specs/flow.md"]},
            {"ev": "plan", "path": "docs/temper/plans/x.md", "tasks": 8},
            {"ev": "gapfinder", "findings": 2},
            {"ev": "question", "phase": "design", "recommended": "a", "answer": "a", "matched": True, "wait": 3.2},
            {"ev": "playback", "assumptions": 3, "corrected": 1},
            {"ev": "gate", "which": "1", "wait": 40, "outcome": "approved"},
            {"ev": "acceptance", "task": 1, "exit": 0, "duration": 2.5, "env_failure": False},
            {"ev": "tamper", "task": 1, "paths": ["tests/a.py"]},
            {"ev": "ruling", "summary": "kept"}, {"ev": "stop", "condition": "spec-gap", "matched": False},
            {"ev": "alert", "summary": "dependency flagged"}, {"ev": "plan.amend", "summary": "split task"},
            {"ev": "spec.change", "path": "docs/temper/specs/flow.md", "summary": "clarify"},
            {"ev": "commit", "task": 2, "sha": "abc1234"},
            {"ev": "finish", "task": 2},
            {"ev": "defer", "kind": "issue", "issue": 12}, {"ev": "blocker", "summary": "x"},
            {"ev": "escalate", "from": "2", "to": "3", "reason": "design"},
            {"ev": "redirect", "classification": "bug"}, {"ev": "resume", "mode": "warm", "from": "task 4"},
            {"ev": "run.end", "outcome": "pr", "pr": 7, "merge_base": "abc1234", "wall": 900},
        ]
        for ex in examples:
            with self.subTest(ev=ex["ev"]):
                self.assertEqual(temper_record.validate_event(dict(ex, v=1, t=1.0)), [])
        schema_evs = {b["properties"]["ev"]["const"] for b in temper_record.load_schema()["oneOf"]}
        self.assertEqual(schema_evs, {e["ev"] for e in examples} | {"verdict", "dispatch"})


    def test_plan_amend_takes_tests_and_subset_lists(self):
        ev = {"ev": "plan.amend", "v": 1, "t": 1.0, "path": "docs/p.md", "summary": "s",
              "tests": ["task 1 delete: tests/a.py::test_x"], "subset": [2, 3]}
        self.assertEqual(temper_record.validate_event(ev), [])
        self.assertTrue(temper_record.validate_event(dict(ev, subset=["2"])))
        self.assertTrue(temper_record.validate_event(dict(ev, tests="tests/a.py")))

    def test_finish_needs_its_task_and_land_is_rejected(self):
        self.assertEqual(temper_record.validate_event({"ev": "finish", "task": 3, "v": 1, "t": 1.0}), [])
        self.assertTrue(temper_record.validate_event({"ev": "finish", "v": 1, "t": 1.0}))
        land = {"ev": "land", "task": 1, "lane": "a", "patch_id_match": True, "re_review": False}
        self.assertTrue(temper_record.validate_event(dict(land, v=1, t=1.0)))
        with temp_git_repo() as repo:
            rid = new_run(repo)
            proc = cli(repo, "append", rid, json.dumps(land))
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(os.path.exists(os.path.join(repo, ".temper", "runs", rid, "live.jsonl")))


class RunIdTest(unittest.TestCase):
    def test_run_id_format(self):
        with temp_git_repo() as repo:
            for slug in ("add-login", "Fix The Bug!!", "x"):
                rid = new_run(repo, slug)
                self.assertRegex(rid, r"^\d{8}-[a-z0-9]+(-[a-z0-9]+)*-[0-9a-f]{4}$")
                self.assertTrue(os.path.isdir(os.path.join(repo, ".temper", "runs", rid)))

    def test_run_ids_are_unique(self):
        with temp_git_repo() as repo:
            self.assertEqual(len({new_run(repo) for _ in range(10)}), 10)

    def test_empty_slug_rejected(self):
        with temp_git_repo() as repo:
            proc = cli(repo, "new", "!!!")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("slug", proc.stderr)


class WorktreeTest(unittest.TestCase):
    def test_event_from_linked_worktree_lands_in_main_checkout(self):
        with temp_git_repo() as repo:
            rid = new_run(repo)
            wt = tempfile.mkdtemp(prefix="temper-wt-")
            wt_path = os.path.join(wt, "lane")
            subprocess.run(["git", "worktree", "add", "-q", "-b", "lane", wt_path],
                           cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                proc = cli(wt_path, "append", rid, json.dumps(DISPATCH))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(len(live_lines(repo, rid)), 1)
                self.assertFalse(os.path.exists(os.path.join(wt_path, ".temper")))
                self.assertEqual(os.path.realpath(temper_record.runs_dir(wt_path)),
                                 os.path.realpath(os.path.join(repo, ".temper", "runs")))
                # a run created from the worktree also lives in the main checkout
                rid2 = new_run(wt_path, "from-lane")
                self.assertTrue(os.path.isdir(os.path.join(repo, ".temper", "runs", rid2)))
                self.assertFalse(os.path.exists(os.path.join(wt_path, ".temper")))
            finally:
                subprocess.run(["git", "worktree", "remove", "--force", wt_path], cwd=repo,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                subprocess.run(["rm", "-rf", wt])

    def test_outside_git_repo_names_the_fix(self):
        d = tempfile.mkdtemp(prefix="temper-nogit-")
        try:
            proc = cli(d, "new", "x")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("git", proc.stderr)
        finally:
            subprocess.run(["rm", "-rf", d])


class FixRoundTest(unittest.TestCase):
    def test_trailing_newline_rejected(self):
        ev = {"ev": "blocker", "v": 1, "t": 1, "summary": "a\n"}
        self.assertTrue(temper_record.validate_event(ev))

    def test_run_id_strict(self):
        for bad in ("20260101-x-abcd\n", "\u0662\u0660260101-x-abcd"):
            with self.assertRaises(temper_record.RecordError):
                temper_record.run_dir(bad)

    def test_non_finite_numbers_rejected(self):
        with temp_git_repo() as repo:
            rid = new_run(repo)
            for bad in ("NaN", "Infinity", "-Infinity"):
                proc = cli(repo, "append", rid, '{"ev":"gate","which":"1","wait":%s}' % bad)
                self.assertNotEqual(proc.returncode, 0, bad)
            self.assertFalse(os.path.exists(os.path.join(repo, ".temper", "runs", rid, "live.jsonl")))

    def test_bool_is_not_int(self):
        self.assertTrue(temper_record.validate_event({"ev": "blocker", "v": True, "t": 1, "summary": "x"}))
        self.assertTrue(temper_record.validate_event(
            {"ev": "run.start", "v": 1, "t": 1, "gear": True, "class": "bug", "harness": "claude"}))

    def test_concurrent_appends_stay_whole_lines(self):
        with temp_git_repo() as repo:
            rid = new_run(repo)
            big = {"ev": "verdict", "task": 1, "findings": [
                {"id": "F%d" % i, "summary": "z" * 100, "location": "p" * 300} for i in range(400)]}
            procs = [subprocess.Popen([sys.executable, SCRIPT, "append", rid, json.dumps(big)],
                                      cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                     for _ in range(8)]
            for p in procs:
                p.communicate()
                self.assertEqual(p.returncode, 0)
            self.assertEqual(len(live_lines(repo, rid)), 8)

    def test_imports_and_appends_without_fcntl(self):
        import importlib
        import unittest.mock as mock
        with mock.patch.dict(sys.modules, {"fcntl": None, "msvcrt": None}):
            spec = importlib.util.spec_from_file_location("temper_record_nofcntl", SCRIPT)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self.assertIsNone(mod.fcntl)
            with temp_git_repo() as repo:
                rid = mod.new_run("x", cwd=repo)
                mod.append_event(rid, {"ev": "blocker", "summary": "ok"}, cwd=repo)
                self.assertEqual(len(live_lines(repo, rid)), 1)

    def test_separate_git_dir_resolves_to_checkout(self):
        d = tempfile.mkdtemp(prefix="temper-sep-")
        try:
            work, gd = os.path.join(d, "work"), os.path.join(d, "elsewhere.git")
            os.makedirs(work)
            subprocess.run(["git", "init", "-q", "--separate-git-dir", gd, work], check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(os.path.realpath(temper_record.main_root(work)), os.path.realpath(work))
        finally:
            subprocess.run(["rm", "-rf", d])



class AmendmentBlobTest(unittest.TestCase):
    """Final review round 1: plan.amend / spec.change record the amended file's blob."""

    def test_blob_added_for_existing_and_missing_files(self):
        import temper_record
        from tests.helpers import temp_git_repo
        with temp_git_repo() as repo:
            os.makedirs(os.path.join(repo, "docs", "temper", "specs"))
            with open(os.path.join(repo, "docs", "temper", "specs", "s.md"), "w", encoding="utf-8") as fh:
                fh.write("# S\n")
            want = subprocess.run(["git", "hash-object", "docs/temper/specs/s.md"], cwd=repo,
                                  stdout=subprocess.PIPE, text=True, check=True).stdout.strip()
            run = temper_record.new_run("t", cwd=repo)
            ev = temper_record.append_event(run, {"ev": "spec.change", "path": "docs/temper/specs/s.md"}, cwd=repo)
            self.assertEqual(ev["blob"], want)
            ev = temper_record.append_event(run, {"ev": "plan.amend", "path": "docs/temper/plans/gone.md"}, cwd=repo)
            self.assertEqual(ev["blob"], "0" * 40)
            ev = temper_record.append_event(run, {"ev": "ruling", "ruling": "x", "summary": "y"}, cwd=repo)
            self.assertNotIn("blob", ev)



class AmendmentBlobComputedTest(unittest.TestCase):
    """Security review: the amendment blob is always computed by append_event, never taken from the caller."""

    def test_caller_supplied_blob_is_overwritten(self):
        import temper_record
        from tests.helpers import temp_git_repo
        with temp_git_repo() as repo:
            os.makedirs(os.path.join(repo, "docs", "temper", "specs"))
            with open(os.path.join(repo, "docs", "temper", "specs", "s.md"), "w", encoding="utf-8") as fh:
                fh.write("# S\n")
            want = subprocess.run(["git", "hash-object", "docs/temper/specs/s.md"], cwd=repo,
                                  stdout=subprocess.PIPE, text=True, check=True).stdout.strip()
            run = temper_record.new_run("t", cwd=repo)
            forged = "f" * 40
            ev = temper_record.append_event(
                run, {"ev": "spec.change", "path": "docs/temper/specs/s.md", "blob": forged}, cwd=repo)
            self.assertEqual(ev["blob"], want)
            ev = temper_record.append_event(
                run, {"ev": "plan.amend", "path": "docs/temper/plans/gone.md", "blob": forged}, cwd=repo)
            self.assertEqual(ev["blob"], "0" * 40)

    def test_appended_amendment_always_carries_a_blob(self):
        import temper_record
        from tests.helpers import temp_git_repo
        with temp_git_repo() as repo:
            run = temper_record.new_run("t", cwd=repo)
            for ev_name in ("plan.amend", "spec.change"):
                for path in ("docs/temper/plans/p.md", "docs/temper/specs/missing.md"):
                    for extra in ({}, {"blob": ""}, {"blob": None}):
                        event = dict({"ev": ev_name, "path": path}, **extra)
                        ev = temper_record.append_event(run, event, cwd=repo)
                        self.assertRegex(ev.get("blob") or "", r"^[0-9a-f]{40}$")


class TamperEventTests(unittest.TestCase):
    """RC4: a tamper event's flags (kind, path, test, groups) and its four counts."""

    EV = {"ev": "tamper", "v": 1, "t": 1.0, "task": 1, "kind": "deleted-test", "paths": ["tests/a.py"],
          "flags": [{"kind": "deleted-test", "path": "tests/a.py", "test": "test_x", "groups": ["T", "inner"]},
                    {"kind": "diff-hidden", "path": ".gitattributes"}],
          "deleted": 2, "rewritten": 1, "declared": 2, "undeclared": 1}

    def test_flags_and_counts_are_accepted(self):
        self.assertEqual(temper_record.validate_event(self.EV), [])
        self.assertEqual(temper_record.validate_event(dict(self.EV, flags=[])), [])

    def test_a_test_name_over_100_characters_is_rejected(self):
        ev = json.loads(json.dumps(self.EV))
        ev["flags"][0]["test"] = "t" * 101
        errors = temper_record.validate_event(ev)
        self.assertTrue(any("flags.0.test" in e and "limit is 100" in e for e in errors), errors)
        ev["flags"][0]["test"] = "t" * 100
        self.assertEqual(temper_record.validate_event(ev), [])

    def test_flag_text_bad_ids_and_counts_are_rejected(self):
        for change in ({"text": "assert x == 1"}, {"id": "0123456789abcdef"}, {"groups": "T"},
                       {"groups": ["g" * 101]}, {"kind": None}):
            with self.subTest(change=change):
                ev = json.loads(json.dumps(self.EV))
                ev["flags"][0].update(change)
                self.assertNotEqual(temper_record.validate_event(ev), [])
        for key in ("deleted", "rewritten", "declared", "undeclared"):
            with self.subTest(key=key):
                self.assertNotEqual(temper_record.validate_event(dict(self.EV, **{key: -1})), [])
                self.assertNotEqual(temper_record.validate_event(dict(self.EV, **{key: "3"})), [])



if __name__ == "__main__":
    unittest.main()
