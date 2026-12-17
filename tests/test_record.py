"""Tokens the scripts and prompts record must survive export's allowlist (records RC6).

`temper_record.py export --strip-summaries` keeps only allowlisted values; any
other value becomes "x". These tests read the tokens the scripts emit (from
their source) and the ones the flow skill tells the orchestrator to write, and
check each against the allowlist, so a new token can't silently vanish.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.join(ROOT, "tests"))  # helpers, also when run as `-m unittest tests.test_record`
import temper_record  # noqa: E402
from helpers import temp_git_repo  # noqa: E402


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


SCRIPTS = ("temper_run.py", "temper_dispose.py", "temper_tamper.py", "temper_brief.py", "temper_pr.py")
SKILL = ("src/skills/temper/SKILL.md", "src/skills/temper/build.md")


def script_text():
    return "\n".join(read("scripts", f) for f in SCRIPTS)


def skill_text():
    return "\n".join(read(*p.split("/")) for p in SKILL)


def strip(line):
    return temper_record.strip_line(line, lambda v: "h:" + v, strip_summaries=True)


class ScriptTokenTests(unittest.TestCase):
    def test_alert_kinds_emitted_by_scripts(self):
        kinds = re.findall(r'"ev": "alert", "kind": "([^"]+)"', script_text())
        self.assertTrue(kinds)
        for k in kinds:
            self.assertIn(k, temper_record.ALERT_KINDS)

    def test_dispatch_roles_emitted_by_scripts(self):
        roles = re.findall(r'"ev": "dispatch",(?: "task": \w+,)? "role": "([^"]+)"', script_text())
        self.assertIn("builder", roles)
        self.assertIn("second-family", roles)
        for r in roles:
            self.assertIn(r, temper_record.ROLES)

    def test_dispatch_outcomes_emitted_by_scripts(self):
        # dispatch-failed records the --kind choice; second-family "not run: ..." and "ran: ..."
        m = re.search(r'add_parser\("dispatch-failed"\).*?choices=\(([^)]*)\)', read("scripts", "temper_run.py"),
                      re.S)
        self.assertIsNotNone(m)
        for kind in re.findall(r'"([^"]+)"', m.group(1)):
            self.assertIn(kind, temper_record.OUTCOMES_ATTEMPT)
        for value, kept in (("not run: timed out after 5s", "not run"), ("ran: 2 finding(s)", "ran"),
                            ("stall", "stall"), ("nonsense", "x")):
            line = {"k": "t", "task": 1, "a": [{"r": "second-family", "y": value}]}
            self.assertEqual(strip(line)["a"][0]["y"], kept)
            self.assertEqual(strip(line)["a"][0]["r"], "second-family")


class SkillTokenTests(unittest.TestCase):
    def setUp(self):
        self.text = skill_text()

    def test_gate_which_and_outcomes(self):
        found = re.findall(r'"ev":"gate","which":"([^"]+)"(?:,"wait":<seconds>)?,"outcome":"([^"]+)"', self.text)
        self.assertTrue(found)
        for which, outcome in found:
            self.assertIn(which, temper_record.GATE_WHICH)
            self.assertIn(outcome, temper_record.GATE_OUTCOMES)
            line = {"k": "e", "ev": "gate", "which": which, "out": outcome}
            self.assertEqual(strip(line)["which"], which)

    def test_run_end_outcomes(self):
        found = re.findall(r"--outcome ([a-z-]+)", self.text)
        self.assertTrue(found)
        for o in found:
            self.assertIn(o, temper_record.OUTCOMES_RUN)

    def test_alert_kinds_and_redirect_classes(self):
        for k in re.findall(r'"ev":"alert","kind":"([^"]+)"', self.text):
            self.assertIn(k, temper_record.ALERT_KINDS)
        for c in re.findall(r'"classification":"([^"]+)"', self.text):
            self.assertIn(c, temper_record.REDIRECT_CLASSES)


class DispatchTimingTextTests(unittest.TestCase):
    """The skill records each dispatch lap after it completes, with the harness's duration (RC4.1)."""

    def setUp(self):
        self.build = read("src", "skills", "temper", "build.md")
        self.skill = read("src", "skills", "temper", "SKILL.md")

    def step(self, n):
        m = re.search(r"^%d\. (.*)$" % n, self.build.split("## 4.", 1)[1], re.M)
        self.assertIsNotNone(m, "build.md section 4 has no step %d" % n)
        return m.group(1)

    def test_worker_step_states_the_rule(self):
        text = self.step(4)
        for phrase in ("only once the agent's completion has arrived, never before", "**every lap**",
                       "resumed` true", "`duration_ms`", "divided by 1000", "leave `duration` out",
                       "never 0, never an estimate", "Never pass `t`"):
            self.assertIn(phrase, text)

    def test_reviewer_steps_record_after_completion_with_the_harness_duration(self):
        self.assertIn("once its verdict has arrived, never before, with the harness's own `duration`", self.step(9))
        self.assertIn("left out when there is none", self.step(9))
        self.assertIn("once that lap's completion has arrived record its `dispatch` (`duration` from that lap "
                      "alone, left out when the harness gives none)", self.step(10))
        self.assertIn("recording each resumed lap of the worker and then of the reviewer as its own `dispatch` "
                      "once it completes", self.step(12))
        for n in (5, 6):
            self.assertIn("`dispatch`", self.step(n))

    def test_fixer_in_the_fix_loop(self):
        loop = self.build.split("**The fix loop.**", 1)[1].split("\n", 1)[0]
        self.assertIn("Record its `dispatch` (role `fixer`) once it reports, with the harness's own `duration` "
                      "for the lap (left out when there is none, never 0 or estimated), and another for each lap "
                      "it is resumed", loop)

    SOON = ("as soon as the agent's completion arrives, before `accept`, `dispose` or any other step, "
            "so each completion's time marks that step")

    def test_every_dispatch_step_records_before_the_next_step(self):
        for n in (4, 9, 10, 12):
            self.assertIn(self.SOON, self.step(n), "build.md section 4, step %d" % n)
        loop = self.build.split("**The fix loop.**", 1)[1].split("\n", 1)[0]
        self.assertIn(self.SOON, loop)
        line = next(l for l in self.skill.splitlines() if l.startswith("**Recording.**"))
        self.assertIn(self.SOON, line)

    def test_skill_recording_list_says_it_in_one_line(self):
        line = next(l for l in self.skill.splitlines() if l.startswith("**Recording.**"))
        self.assertIn("recorded only once the agent's completion has arrived, one per lap, resumed laps included, "
                      "with `duration` the harness's own figure for that lap in seconds (Claude Code: `duration_ms` "
                      "from the completion's usage block), left out when the harness gives none, never 0 or "
                      "estimated", line)


class AmendedBlobLookupTests(unittest.TestCase):
    """amended_blob finds the run checkout where each harness makes it (RC2.1)."""

    RUN = "20261210-blob-ab12"

    def _git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True).stdout.strip()

    def _checkout(self, repo, *parts, text):
        path = os.path.join(repo, *parts, self.RUN)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._git(repo, "worktree", "add", "-q", "--detach", path, "HEAD")
        with open(os.path.join(path, "spec.md"), "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def _hash(self, cwd):
        return self._git(cwd, "hash-object", "--", "spec.md")

    def test_finds_the_claude_code_checkout(self):
        with temp_git_repo() as repo:
            path = self._checkout(repo, ".claude", "worktrees", text="claude\n")
            self.assertEqual(temper_record.amended_blob(self.RUN, "spec.md", cwd=repo), self._hash(path))

    def test_still_finds_a_temper_worktrees_checkout(self):
        with temp_git_repo() as repo:
            path = self._checkout(repo, ".temper", "worktrees", text="temper\n")
            self.assertEqual(temper_record.amended_blob(self.RUN, "spec.md", cwd=repo), self._hash(path))

    def test_prefers_the_claude_code_checkout_when_both_exist(self):
        with temp_git_repo() as repo:
            claude = self._checkout(repo, ".claude", "worktrees", text="claude\n")
            self._checkout(repo, ".temper", "worktrees", text="temper\n")
            self.assertEqual(temper_record.amended_blob(self.RUN, "spec.md", cwd=repo), self._hash(claude))

    def test_falls_back_to_cwd_checkout_when_neither_exists(self):
        with temp_git_repo() as repo:
            with open(os.path.join(repo, "spec.md"), "w", encoding="utf-8") as fh:
                fh.write("here\n")
            self.assertEqual(temper_record.amended_blob(self.RUN, "spec.md", cwd=repo), self._hash(repo))
            self.assertEqual(temper_record.amended_blob(self.RUN, "missing.md", cwd=repo), temper_record.NULL_BLOB)


class StartFileTests(unittest.TestCase):
    """read_start and _elapsed read a run folder's `start` file through one parser."""

    def folder(self, text=None):
        d = tempfile.mkdtemp(prefix="temper-start-")
        self.addCleanup(shutil.rmtree, d, True)
        if text is not None:
            with open(os.path.join(d, "start"), "w", encoding="utf-8") as fh:
                fh.write(text)
        return d

    def test_a_readable_start_gives_seconds_since_it(self):
        d = self.folder("1700000000.250\n")
        self.assertEqual(temper_record.read_start(d), 1700000000.25)
        self.assertEqual(temper_record._elapsed(d, now=1700000005.5), 5.25)
        self.assertEqual(temper_record._elapsed(d, now=1600000000), 0.0)  # never negative

    def test_a_missing_corrupt_or_non_finite_start_is_refused_by_both(self):
        for text in (None, "", "yesterday", "nan", "inf"):
            with self.subTest(text=text):
                d = self.folder(text)
                self.assertIsNone(temper_record.read_start(d))
                with self.assertRaises(temper_record.RecordError) as cm:
                    temper_record._elapsed(d, now=1700000000)
                self.assertIn("temper_record.py new", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
