"""Tokens the scripts and prompts record must survive export's allowlist (records RC6).

`temper_record.py export --strip-summaries` keeps only allowlisted values; any
other value becomes "x". These tests read the tokens the scripts emit (from
their source) and the ones the flow skill tells the orchestrator to write, and
check each against the allowlist, so a new token can't silently vanish.
"""

import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import temper_record  # noqa: E402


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

    def test_redirect_class_emitted_by_hold(self):
        found = re.findall(r'"ev": "redirect", "classification": "([^"]+)"', script_text())
        self.assertTrue(found)
        for c in found:
            self.assertIn(c, temper_record.REDIRECT_CLASSES)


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


if __name__ == "__main__":
    unittest.main()
