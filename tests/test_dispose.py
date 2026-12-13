"""Tests for scripts/temper_dispose.py (review spec RV3, RV4).

One case per disposition-table row, in the table's first-match order, plus the
identity rules. "Changed on the branch" is computed from real temp git repos.
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import temper_dispose as td  # noqa: E402

from tests.helpers import temp_git_repo  # noqa: E402

SCRIPT = os.path.join(ROOT, "scripts", "temper_dispose.py")

OLD_IN_AREA = "lib/core/engine.py"
OLD_OUTSIDE = "vendor/legacy.py"
BRANCH_FILE = "lib/core/new_feature.py"
AREA = ["lib/core/**"]


def git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ).stdout.decode().strip()


def write(repo, rel, text):
    full = os.path.join(repo, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(text)


OLD_TEXT = "def run(x):\n    total = 0\n    for i in range(x):\n        total += i\n    return total\n"
NEW_TEXT = "def feature(items):\n    # new on the branch\n    return items[0]\n"


def finding(location, quote, effect="behaviour", summary="something is wrong", severity="medium",
            security=False, human_action=False, breaks=False, trigger="when called with 0",
            matters="must-do", reason="the spec promises it"):
    return {
        "location": location,
        "evidence": {"quote": quote, "trigger": trigger},
        "effect": effect,
        "severity": severity,
        "summary": summary,
        "matters": matters,
        "reason": reason,
        "security": security,
        "human_action": human_action,
        "breaks_relied_behaviour": breaks,
    }


class DisposeTestBase(unittest.TestCase):
    """A repo with two older files (base commit) and one file committed on the branch."""

    def setUp(self):
        self._ctx = temp_git_repo()
        self.repo = self._ctx.__enter__()
        self.addCleanup(self._ctx.__exit__, None, None, None)
        write(self.repo, OLD_IN_AREA, OLD_TEXT)
        write(self.repo, OLD_OUTSIDE, OLD_TEXT)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "older code")
        self.base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "-b", "feature")
        write(self.repo, BRANCH_FILE, NEW_TEXT)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "branch work")
        state_dir = tempfile.mkdtemp(prefix="temper-state-")
        self.addCleanup(shutil.rmtree, state_dir, True)
        self.state = os.path.join(state_dir, "state.json")

    def run_dispose(self, *findings, defer=(), area=AREA):
        return td.dispose({"findings": list(findings)}, self.repo, self.base, area, self.state, defer)

    def one(self, f):
        out = self.run_dispose(f)
        self.assertEqual(len(out["dispositions"]), 1)
        return out, out["dispositions"][0]


class EvidenceGateTest(DisposeTestBase):
    """Row 1: fails the evidence gate -> advisory, 'unverified evidence'."""

    def test_quote_not_in_file_is_advisory_unverified(self):
        out, d = self.one(finding(OLD_IN_AREA + ":3", "for j in items:", security=True, human_action=True))
        self.assertEqual(d["disposition"], "advisory")
        self.assertFalse(d["evidence_ok"])
        self.assertTrue(d["unverified"])
        self.assertIn("unverified evidence", d["reasons"][0])
        self.assertEqual(out["alerts"], [])  # first match wins: no alert

    def test_missing_file_is_unverified(self):
        _, d = self.one(finding("lib/core/nope.py:1", "def run(x):"))
        self.assertEqual(d["disposition"], "advisory")
        self.assertTrue(d["unverified"])

    def test_line_out_of_range_is_unverified(self):
        _, d = self.one(finding(OLD_IN_AREA + ":99", "def run(x):"))
        self.assertEqual(d["disposition"], "advisory")
        self.assertTrue(d["unverified"])

    def test_quote_far_from_line_is_unverified(self):
        text = "".join("line_%d = %d\n" % (i, i) for i in range(1, 30))
        write(self.repo, BRANCH_FILE, text)
        _, d = self.one(finding(BRANCH_FILE + ":25", "line_2 = 2"))
        self.assertTrue(d["unverified"])

    def test_quote_matches_with_whitespace_normalised_and_near_line(self):
        _, d = self.one(finding(OLD_IN_AREA + ":2", "for i in   range(x):\n  total  += i"))
        self.assertTrue(d["evidence_ok"])
        self.assertEqual(d["disposition"], "fix-ruling")

    def test_a_quote_of_lines_the_change_removed_is_evidence(self):
        write(self.repo, OLD_IN_AREA, OLD_TEXT.replace("        total += i\n", "        pass\n"))
        _, d = self.one(finding(OLD_IN_AREA + ":1", "total += i"))  # the file is still there
        self.assertEqual((d["evidence_ok"], d["outcome"]), (True, "fix"))
        _, d = self.one(finding(OLD_IN_AREA + ":4", "total += x"))  # never in the file
        self.assertEqual(d["outcome"], "advisory")
        os.remove(os.path.join(self.repo, OLD_OUTSIDE))
        _, d = self.one(finding(OLD_OUTSIDE + ":3", "for i in range(x):\n    total += i"))
        self.assertEqual((d["evidence_ok"], d["outcome"]), (True, "fix"))

    def test_a_removed_line_does_not_vouch_for_an_unchanged_one(self):
        text = "".join("line_%d = %d\n" % (i, i) for i in range(1, 30))
        write(self.repo, OLD_IN_AREA, text)
        git(self.repo, "commit", "-q", "-am", "longer")
        since = git(self.repo, "rev-parse", "HEAD")
        write(self.repo, OLD_IN_AREA, text.replace("line_20 = 20\n", "").replace("line_22 = 22\n", ""))
        for quote, ok in (("line_20 = 20", True), ("line_2 = 2", False), ("line_20 = 20\nline_22 = 22", False),
                          ("for i in range(x):", False)):  # the last was removed before `since`
            with self.subTest(quote=quote):
                out = td.dispose({"findings": [finding(OLD_IN_AREA + ":25", quote)]}, self.repo, self.base, AREA,
                                 since=since)
                self.assertEqual(out["dispositions"][0]["evidence_ok"], ok)

    def test_uses_file_on_disk_not_commit(self):
        write(self.repo, BRANCH_FILE, "def feature(items):\n    return items[-1]\n")
        _, d = self.one(finding(BRANCH_FILE + ":3", "return items[0]"))
        self.assertTrue(d["unverified"])

    def test_path_outside_repo_is_unverified(self):
        _, d = self.one(finding("../outside.py:1", "x"))
        self.assertTrue(d["unverified"])


class HumanActionTest(DisposeTestBase):
    """Row 2: human_action -> alert, then dispositioned by the later rows."""

    def test_alert_then_behaviour_row(self):
        out, d = self.one(finding(BRANCH_FILE + ":3", "return items[0]", human_action=True))
        self.assertEqual(d["disposition"], "alert")
        self.assertEqual(d["follow_on"], "fix")
        self.assertEqual(d["outcome"], "fix")
        self.assertEqual(out["alerts"], [d["id"]])

    def test_alert_then_advisory(self):
        _, d = self.one(finding(OLD_OUTSIDE + ":1", "def run(x):", matters="no", human_action=True))
        self.assertEqual(d["disposition"], "alert")
        self.assertEqual(d["follow_on"], "advisory")

    def test_alert_then_fork(self):
        out, d = self.one(finding(OLD_OUTSIDE + ":1", "def run(x):", human_action=True, security=True, breaks=True))
        self.assertEqual(d["disposition"], "alert")
        self.assertEqual(d["follow_on"], "fork")
        self.assertTrue(out["stop"])


class SecurityForkTest(DisposeTestBase):
    """Row 3: security and breaks_relied_behaviour -> real fork, stop."""

    def test_security_breaking_relied_behaviour_is_fork(self):
        out, d = self.one(finding(BRANCH_FILE + ":3", "return items[0]", security=True, breaks=True))
        self.assertEqual(d["disposition"], "fork")
        self.assertTrue(d["stop"])
        self.assertTrue(out["stop"])
        self.assertEqual(out["security_fixes_outside_plan"], [])


class SecurityFixTest(DisposeTestBase):
    """Row 4: security -> fix; outside the plan -> listed separately."""

    def test_security_style_outside_plan_is_listed_fix(self):
        out, d = self.one(finding(OLD_OUTSIDE + ":4", "total += i", effect="style", security=True))
        self.assertEqual(d["disposition"], "fix")
        self.assertNotIn(d["disposition"], ("advisory", "defer"))
        self.assertEqual(d["where"], "outside")
        self.assertEqual([r["id"] for r in out["security_fixes_outside_plan"]], [d["id"]])
        self.assertEqual(out["deferrals"], [])

    def test_security_behaviour_outside_plan_is_fix_not_defer(self):
        out, d = self.one(finding(OLD_OUTSIDE + ":4", "total += i", security=True))
        self.assertEqual(d["disposition"], "fix")
        self.assertEqual(len(out["security_fixes_outside_plan"]), 1)

    def test_security_inside_plan_is_fix_not_listed(self):
        out, d = self.one(finding(OLD_IN_AREA + ":4", "total += i", effect="rule", security=True))
        self.assertEqual(d["disposition"], "fix")
        self.assertEqual(out["security_fixes_outside_plan"], [])

    def test_security_finding_cannot_be_deferred(self):
        f = finding(OLD_OUTSIDE + ":4", "total += i", effect="style", security=True)
        fid = td.finding_id(f["location"], f["summary"])
        with self.assertRaises(td.DisposeError):
            self.run_dispose(f, defer=[fid])


EFFECTS = ("behaviour", "test-quality", "style", "rule")


class DoesntMatterTest(DisposeTestBase):
    """Row 5: doesn't matter -> advisory, whatever the effect, severity or location."""

    def test_no_is_advisory_everywhere(self):
        for effect in EFFECTS:
            for loc, quote in ((BRANCH_FILE + ":3", "return items[0]"),
                               (OLD_IN_AREA + ":1", "def run(x):"),
                               (OLD_OUTSIDE + ":1", "def run(x):")):
                with self.subTest(effect=effect, loc=loc):
                    _, d = self.one(finding(loc, quote, effect=effect, severity="high", matters="no",
                                            reason="never reached in normal use"))
                    self.assertEqual(d["disposition"], "advisory")
                    self.assertFalse(d["unverified"])
                    self.assertEqual((d["matters"], d["reason"]), ("no", "never reached in normal use"))

    def test_security_is_fixed_even_when_marked_no(self):
        _, d = self.one(finding(BRANCH_FILE + ":3", "return items[0]", matters="no", security=True))
        self.assertEqual(d["disposition"], "fix")
        _, d = self.one(finding(BRANCH_FILE + ":3", "return items[0]", matters="no", security=True, breaks=True))
        self.assertEqual(d["disposition"], "fork")

    def test_the_evidence_gate_comes_before_matters(self):
        _, d = self.one(finding(BRANCH_FILE + ":3", "not in the file at all", matters="must-do"))
        self.assertEqual((d["disposition"], d["unverified"]), ("advisory", True))


class MattersByLocationTest(DisposeTestBase):
    """Rows 6 to 8: what matters goes by location only, whatever the effect or severity."""

    def test_every_effect_that_matters_goes_by_location(self):
        for effect in EFFECTS:
            for matters in ("must-do", "worse", "harm"):
                for loc, quote, want in ((BRANCH_FILE + ":3", "return items[0]", "fix"),
                                         (OLD_IN_AREA + ":1", "def run(x):", "fix-ruling"),
                                         (OLD_OUTSIDE + ":1", "def run(x):", "defer")):
                    with self.subTest(effect=effect, matters=matters, loc=loc):
                        _, d = self.one(finding(loc, quote, effect=effect, severity="low", matters=matters))
                        self.assertEqual(d["disposition"], want)


class BehaviourOnBranchTest(DisposeTestBase):
    """Row 6: what matters in a file created or changed on the branch -> fix, never deferred."""

    def test_new_file_on_branch_is_fix(self):
        _, d = self.one(finding(BRANCH_FILE + ":3", "return items[0]"))
        self.assertEqual(d["where"], "branch")
        self.assertEqual(d["disposition"], "fix")

    def test_older_file_changed_on_branch_outside_area_is_fix(self):
        write(self.repo, OLD_OUTSIDE, OLD_TEXT + "# touched\n")
        git(self.repo, "commit", "-q", "-am", "touch legacy")
        _, d = self.one(finding(OLD_OUTSIDE + ":4", "total += i"))
        self.assertEqual(d["where"], "branch")
        self.assertEqual(d["disposition"], "fix")

    def test_uncommitted_and_untracked_changes_count_as_branch(self):
        write(self.repo, OLD_OUTSIDE, OLD_TEXT + "# uncommitted\n")
        write(self.repo, "vendor/untracked.py", "x = 1\n")
        out = self.run_dispose(finding(OLD_OUTSIDE + ":4", "total += i"),
                               finding("vendor/untracked.py:1", "x = 1"))
        self.assertEqual([d["disposition"] for d in out["dispositions"]], ["fix", "fix"])

    def test_request_to_defer_is_error(self):
        f = finding(BRANCH_FILE + ":3", "return items[0]")
        fid = td.finding_id(f["location"], f["summary"])
        with self.assertRaises(td.DisposeError) as cm:
            self.run_dispose(f, defer=[fid])
        self.assertIn("remove --defer", str(cm.exception))
        self.assertFalse(os.path.exists(self.state))  # nothing recorded on error

    def test_request_to_defer_is_nonzero_exit_from_cli(self):
        f = finding(BRANCH_FILE + ":3", "return items[0]")
        fid = td.finding_id(f["location"], f["summary"])
        vpath = self.state + ".verdict.json"
        with open(vpath, "w") as fh:
            json.dump({"findings": [f]}, fh)
        proc = subprocess.run(
            [sys.executable, SCRIPT, "dispose", "--verdict", vpath, "--repo", self.repo, "--base", self.base,
             "--state", self.state, "--area", AREA[0], "--defer", fid],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        os.remove(vpath)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("cannot defer", proc.stderr)
        self.assertIn("remove --defer", proc.stderr)


class BehaviourOlderCodeTest(DisposeTestBase):
    """Rows 7 and 8: what matters in older code inside the plan's area -> fix as ruling; outside -> defer."""

    def test_inside_area_is_fix_ruling(self):
        _, d = self.one(finding(OLD_IN_AREA + ":4", "total += i"))
        self.assertEqual(d["where"], "plan-area")
        self.assertEqual(d["disposition"], "fix-ruling")

    def test_outside_area_is_defer_and_recorded(self):
        out, d = self.one(finding(OLD_OUTSIDE + ":4", "total += i"))
        self.assertEqual(d["where"], "outside")
        self.assertEqual(d["disposition"], "defer")
        self.assertEqual(out["deferrals"], [d["id"]])
        with open(self.state) as fh:
            state = json.load(fh)
        self.assertEqual([x["id"] for x in state["deferrals"]], [d["id"]])

    def test_explicit_defer_of_outside_finding_is_allowed(self):
        f = finding(OLD_OUTSIDE + ":4", "total += i")
        out = self.run_dispose(f, defer=[td.finding_id(f["location"], f["summary"])])
        self.assertEqual(out["dispositions"][0]["disposition"], "defer")

    def test_defer_of_inside_area_finding_is_error(self):
        f = finding(OLD_IN_AREA + ":4", "total += i")
        with self.assertRaises(td.DisposeError):
            self.run_dispose(f, defer=[td.finding_id(f["location"], f["summary"])])

    def test_area_exclusion_glob(self):
        _, d = self.one_with_area(finding(OLD_IN_AREA + ":4", "total += i"), ["lib/**", "!lib/core/engine.py"])
        self.assertEqual(d["disposition"], "defer")

    def one_with_area(self, f, area):
        out = self.run_dispose(f, area=area)
        return out, out["dispositions"][0]


class IdentityTest(DisposeTestBase):
    """A finding keeps its id across rounds; resolved only when a later review omits it."""

    def test_id_is_stable_across_rounds_and_reviewer_wording_whitespace(self):
        f1 = finding(OLD_IN_AREA + ":4", "total += i", summary="Off by one in total")
        f2 = finding(OLD_IN_AREA + ":4", "total  +=  i", summary="Off by one  in total", severity="high")
        a = self.run_dispose(f1)["dispositions"][0]
        b = self.run_dispose(f2)["dispositions"][0]
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(b["first_round"], 1)
        with open(self.state) as fh:
            state = json.load(fh)
        self.assertEqual(state["round"], 2)
        self.assertEqual(list(state["findings"]), [a["id"]])

    def test_different_summary_or_file_is_different_id(self):
        base = td.finding_id("a.py:1", "x is wrong")
        self.assertNotEqual(base, td.finding_id("b.py:1", "x is wrong"))
        self.assertNotEqual(base, td.finding_id("a.py:1", "y is wrong"))
        # The line is not part of the identity; ./ is stripped.
        self.assertEqual(base, td.finding_id("./a.py:2", "x is wrong"))
        self.assertTrue(base.startswith("a.py#"))

    def test_cannot_resolve_while_still_reported(self):
        f = finding(OLD_IN_AREA + ":4", "total += i")
        fid = self.run_dispose(f)["dispositions"][0]["id"]
        state = td.load_state(self.state)
        with self.assertRaises(td.DisposeError):
            td.mark_resolved(state, fid)
        # A second review that still reports it: still refused.
        self.run_dispose(f)
        with self.assertRaises(td.DisposeError):
            td.mark_resolved(td.load_state(self.state), fid)

    def test_resolved_after_later_review_omits_it(self):
        f = finding(OLD_IN_AREA + ":4", "total += i")
        other = finding(BRANCH_FILE + ":3", "return items[0]", summary="another problem")
        fid = self.run_dispose(f, other)["dispositions"][0]["id"]
        out = self.run_dispose(other)
        self.assertEqual(out["resolved"], [fid])
        state = td.load_state(self.state)
        self.assertEqual(state["findings"][fid]["status"], "resolved")
        self.assertEqual(td.mark_resolved(state, fid)["status"], "resolved")

    def test_reported_again_reopens_with_same_id(self):
        f = finding(OLD_IN_AREA + ":4", "total += i")
        fid = self.run_dispose(f)["dispositions"][0]["id"]
        self.run_dispose()
        d = self.run_dispose(f)["dispositions"][0]
        self.assertEqual(d["id"], fid)
        self.assertEqual(d["first_round"], 1)
        self.assertEqual(td.load_state(self.state)["findings"][fid]["status"], "open")

    def test_cli_resolve_refused_then_allowed(self):
        f = finding(OLD_IN_AREA + ":4", "total += i")
        fid = self.run_dispose(f)["dispositions"][0]["id"]
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(td.main(["resolve", "--state", self.state, "--id", fid]), 1)
        self.assertIn("run the review again", err.getvalue())
        self.run_dispose()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(td.main(["resolve", "--state", self.state, "--id", fid]), 0)


class VerdictSchemaTest(DisposeTestBase):
    def test_schema_file_is_valid_json_with_enums(self):
        with open(os.path.join(ROOT, "schemas", "verdict.json")) as fh:
            schema = json.load(fh)
        props = schema["properties"]["findings"]["items"]["properties"]
        self.assertEqual(props["effect"]["enum"], ["behaviour", "test-quality", "style", "rule"])
        self.assertEqual(props["severity"]["enum"], ["high", "medium", "low"])
        self.assertEqual(props["summary"]["maxLength"], 100)

    def test_valid_verdict_has_no_errors(self):
        self.assertEqual(td.validate_verdict({"findings": [finding("a.py:1", "x")]}), [])

    def test_invalid_verdicts_are_rejected(self):
        bad = [
            {},
            {"findings": [dict(finding("a.py:1", "x"), summary="s" * 101)]},
            {"findings": [dict(finding("a.py:1", "x"), effect="perf")]},
            {"findings": [dict(finding("a.py:1", "x"), severity="critical")]},
            {"findings": [dict(finding("a.py", "x"))]},
            {"findings": [dict(finding("a.py:0", "x"))]},
            {"findings": [dict(finding("a.py:1", "x"), security="yes")]},
            {"findings": [dict(finding("a.py:1", "x"), evidence={"quote": "x"})]},
            {"findings": [dict(finding("a.py:1", "x"), disposition="defer")]},
            {"findings": [dict(finding("a.py:1", "x"), matters="maybe")]},
            {"findings": [dict(finding("a.py:1", "x"), matters=True)]},
            {"findings": [dict(finding("a.py:1", "x"), reason="")]},
            {"findings": [dict(finding("a.py:1", "x"), reason="r" * 101)]},
        ] + [{"findings": [{k: v for k, v in finding("a.py:1", "x").items() if k != gone}]}
             for gone in ("matters", "reason")]
        for v in bad:
            with self.subTest(v=v):
                self.assertNotEqual(td.validate_verdict(v), [])

    def test_dispose_rejects_invalid_verdict_naming_fix(self):
        with self.assertRaises(td.DisposeError) as cm:
            td.dispose({"findings": [{"location": "a.py:1"}]}, self.repo, self.base, AREA, self.state)
        self.assertIn("resume the reviewer", str(cm.exception))

    def test_bad_base_names_fix(self):
        with self.assertRaises(td.DisposeError) as cm:
            td.dispose({"findings": []}, self.repo, "nosuchcommit", AREA, self.state)
        self.assertIn("--base", str(cm.exception))


class EvidenceStrictnessTest(DisposeTestBase):
    """Fix round 1: short quotes, line-anchored matching, blank lines."""

    def test_short_fragment_quote_is_unverified(self):
        for quote in ("e", "return", "items"):
            with self.subTest(quote=quote):
                _, d = self.one(finding(BRANCH_FILE + ":3", quote))
                self.assertTrue(d["unverified"])
                self.assertIn("too short", d["reasons"][0])

    def test_short_quote_equal_to_whole_line_passes(self):
        _, d = self.one(finding(OLD_IN_AREA + ":5", "return total"))
        self.assertTrue(d["evidence_ok"])

    def test_long_enough_substring_of_line_passes(self):
        _, d = self.one(finding(BRANCH_FILE + ":3", "return items[0]"))
        self.assertTrue(d["evidence_ok"])

    def test_multiline_quote_must_match_consecutive_lines(self):
        # Both lines exist, but not next to each other.
        _, d = self.one(finding(OLD_IN_AREA + ":3", "def run(x):\n    for i in range(x):"))
        self.assertTrue(d["unverified"])

    def test_multiline_quote_cannot_join_mid_line(self):
        # "total = 0 for" is in the joined text, but the quote's first line
        # does not run to the end of a line.
        _, d = self.one(finding(OLD_IN_AREA + ":2", "total =\n0 for i in range"))
        self.assertTrue(d["unverified"])

    def test_blank_lines_dropped_from_file_and_quote(self):
        write(self.repo, BRANCH_FILE, "value_a = compute_a()\n\n\nvalue_b = compute_b()\n")
        for quote in ("value_a = compute_a()\nvalue_b = compute_b()",
                      "value_a = compute_a()\n\n   \nvalue_b = compute_b()"):
            with self.subTest(quote=quote):
                _, d = self.one(finding(BRANCH_FILE + ":1", quote))
                self.assertTrue(d["evidence_ok"], d["reasons"])


class QuoteThresholdTest(DisposeTestBase):
    """Fix round 2: each quote threshold matters on its own."""

    def test_short_multi_token_substring_is_unverified(self):
        # 4 tokens but 8 non-space characters, and not a whole line.
        _, d = self.one(finding(BRANCH_FILE + ":3", "items[0]"))
        self.assertTrue(d["unverified"])

    def test_long_single_token_substring_is_unverified(self):
        write(self.repo, BRANCH_FILE, "result = compute_value_total(items)\n")
        _, d = self.one(finding(BRANCH_FILE + ":1", "compute_value_total"))
        self.assertTrue(d["unverified"])

    def test_whole_line_under_three_chars_is_unverified(self):
        write(self.repo, BRANCH_FILE, "def f():\n    if x:\n        y()\n    }\n")
        _, d = self.one(finding(BRANCH_FILE + ":4", "}"))
        self.assertTrue(d["unverified"])
        _, d = self.one(finding(BRANCH_FILE + ":3", "y()"))
        self.assertTrue(d["evidence_ok"])

    def test_multiline_first_and_last_lines_may_be_inside_their_lines(self):
        write(self.repo, BRANCH_FILE, "x = alpha(one) + 1  # note\nmiddle_call(two)\ny = beta(three) - 2  # tail\n")
        _, d = self.one(finding(BRANCH_FILE + ":1", "alpha(one) + 1\nmiddle_call(two)\nbeta(three)"))
        self.assertTrue(d["evidence_ok"], d["reasons"])
        _, d = self.one(finding(BRANCH_FILE + ":1", "alpha(one) + 1\nmiddle_call\nbeta(three)"))
        self.assertTrue(d["unverified"])  # middle lines must be whole


class LocationCanonicalTest(DisposeTestBase):
    """Fix round 1: locations resolve to the path git knows, from any --repo."""

    def test_dot_slash_location_is_canonical(self):
        _, d = self.one(finding("./" + OLD_OUTSIDE + ":4", "total += i"))
        self.assertEqual(d["location"], OLD_OUTSIDE + ":4")
        self.assertEqual(d["disposition"], "defer")

    def test_repo_below_top_level(self):
        sub = os.path.join(self.repo, "lib")
        for loc in (OLD_IN_AREA + ":4", "core/engine.py:4"):
            with self.subTest(loc=loc):
                out = td.dispose({"findings": [finding(loc, "total += i")]}, sub, self.base, AREA, self.state)
                d = out["dispositions"][0]
                self.assertEqual(d["location"], OLD_IN_AREA + ":4")
                self.assertEqual(d["disposition"], "fix-ruling")
        out = td.dispose({"findings": [finding(BRANCH_FILE + ":3", "return items[0]")]}, sub, self.base,
                         AREA, self.state)
        self.assertEqual(out["dispositions"][0]["where"], "branch")

    def test_case_only_mismatch_uses_tracked_path(self):
        upper = os.path.join(self.repo, OLD_IN_AREA.upper())
        if not os.path.exists(upper):
            self.skipTest("case-sensitive filesystem")
        _, d = self.one(finding(OLD_IN_AREA.upper() + ":4", "total += i"))
        self.assertEqual(d["location"], OLD_IN_AREA + ":4")
        self.assertEqual(d["where"], "plan-area")

    def test_symlink_uses_target_path(self):
        git(self.repo, "checkout", "-q", self.base)
        os.symlink(os.path.join("..", OLD_IN_AREA), os.path.join(self.repo, "vendor", "alias.py"))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "alias")
        self.base = git(self.repo, "rev-parse", "HEAD")
        _, d = self.one(finding("vendor/alias.py:4", "total += i"))
        self.assertEqual(d["location"], OLD_IN_AREA + ":4")
        self.assertEqual(d["where"], "plan-area")

    def test_ignored_new_file_is_on_branch(self):
        write(self.repo, ".gitignore", "gen/\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-q", "-m", "ignore gen")
        write(self.repo, "gen/out.py", "generated_value = build_it()\n")
        _, d = self.one(finding("gen/out.py:1", "generated_value = build_it()"))
        self.assertEqual(d["where"], "branch")
        self.assertEqual(d["disposition"], "fix")


class InputsTest(DisposeTestBase):
    """Fix round 1: --base must be an ancestor; --area is required."""

    def test_base_not_ancestor_is_error(self):
        git(self.repo, "checkout", "-q", "-b", "other", self.base)
        write(self.repo, "other.txt", "x\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "other")
        other = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "feature")
        with self.assertRaises(td.DisposeError) as cm:
            td.dispose({"findings": []}, self.repo, other, AREA, self.state)
        self.assertIn("merge-base", str(cm.exception))

    def test_missing_or_empty_area_is_error(self):
        for area in ([], [""], ["!lib/**"]):
            with self.subTest(area=area):
                with self.assertRaises(td.DisposeError) as cm:
                    td.dispose({"findings": []}, self.repo, self.base, area, self.state)
                self.assertIn("--area", str(cm.exception))

    def test_cli_without_area_exits_nonzero(self):
        vpath = os.path.join(os.path.dirname(self.state), "verdict.json")
        with open(vpath, "w") as fh:
            json.dump({"findings": []}, fh)
        proc = subprocess.run(
            [sys.executable, SCRIPT, "dispose", "--verdict", vpath, "--repo", self.repo, "--base", self.base,
             "--state", self.state],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--area", proc.stderr)


class IdentityShiftTest(DisposeTestBase):
    """Fix round 1: identity survives line shifts; line only disambiguates."""

    def test_line_shift_keeps_id_and_does_not_resolve(self):
        f1 = finding(OLD_IN_AREA + ":4", "total += i", summary="sum is off by one")
        fid = self.run_dispose(f1)["dispositions"][0]["id"]
        write(self.repo, OLD_IN_AREA, "import os\n\n\n\n\n\n\n\n" + OLD_TEXT)
        f2 = finding("./" + OLD_IN_AREA + ":12", "total += i", summary="sum is off by one")
        out = self.run_dispose(f2)
        self.assertEqual(out["dispositions"][0]["id"], fid)
        self.assertEqual(out["dispositions"][0]["first_round"], 1)
        self.assertEqual(out["resolved"], [])

    S = "compute result unchecked"
    LINES = ["alpha_value = compute_alpha()", "beta_value = compute_beta()", "gamma_value = compute_gamma()"]

    def _file(self, pad, lines):
        """Write BRANCH_FILE with `pad` filler lines, then each of `lines` 10 lines apart.

        Returns {text: line number}.
        """
        out, where = [], {}
        out += ["filler_%03d = None" % i for i in range(pad)]
        for text in lines:
            out += ["spacer_%03d = None" % (len(out) + i) for i in range(9)]
            out.append(text)
            where[text] = len(out)
        write(self.repo, BRANCH_FILE, "\n".join(out) + "\n")
        return where

    def _f(self, where, text):
        return finding("%s:%d" % (BRANCH_FILE, where[text]), text, summary=self.S)

    def test_single_finding_shift_over_20_lines_keeps_id(self):
        w = self._file(0, self.LINES[:1])
        fid = self.run_dispose(self._f(w, self.LINES[0]))["dispositions"][0]["id"]
        w = self._file(40, self.LINES[:1])
        out = self.run_dispose(self._f(w, self.LINES[0]))
        self.assertEqual(out["dispositions"][0]["id"], fid)
        self.assertEqual(out["resolved"], [])

    def test_two_same_summary_findings_shift_over_20_lines_keep_ids(self):
        w = self._file(0, self.LINES[:2])
        ids = [d["id"] for d in self.run_dispose(*(self._f(w, t) for t in self.LINES[:2]))["dispositions"]]
        self.assertEqual(len(set(ids)), 2)
        w = self._file(45, self.LINES[:2])
        out = self.run_dispose(self._f(w, self.LINES[1]), self._f(w, self.LINES[0]))
        self.assertEqual([d["id"] for d in out["dispositions"]], [ids[1], ids[0]])
        self.assertEqual(out["resolved"], [])
        self.assertEqual([d["first_round"] for d in out["dispositions"]], [1, 1])

    def test_fewer_members_resolves_only_the_unmatched_one(self):
        w = self._file(0, self.LINES)
        ids = [d["id"] for d in self.run_dispose(*(self._f(w, t) for t in self.LINES))["dispositions"]]
        # The middle one is fixed and lines shift by more than 20.
        w = self._file(35, [self.LINES[0], self.LINES[2]])
        out = self.run_dispose(self._f(w, self.LINES[2]), self._f(w, self.LINES[0]))
        self.assertEqual([d["id"] for d in out["dispositions"]], [ids[2], ids[0]])
        self.assertEqual(out["resolved"], [ids[1]])

    def test_more_members_adds_a_new_one(self):
        w = self._file(0, [self.LINES[0], self.LINES[2]])
        ids = [d["id"] for d in self.run_dispose(*(self._f(w, t) for t in (self.LINES[0], self.LINES[2])))["dispositions"]]
        w = self._file(30, self.LINES)
        out = self.run_dispose(*(self._f(w, t) for t in self.LINES))
        got = [d["id"] for d in out["dispositions"]]
        self.assertEqual(got[0], ids[0])
        self.assertEqual(got[2], ids[1])
        self.assertNotIn(got[1], ids)
        self.assertEqual(out["resolved"], [])

    def test_equal_counts_with_unrelated_quotes_are_new_and_resolved(self):
        w = self._file(0, self.LINES)
        old = self.run_dispose(self._f(w, self.LINES[0]))["dispositions"][0]["id"]
        out = self.run_dispose(self._f(w, self.LINES[1]))
        new = out["dispositions"][0]["id"]
        self.assertNotEqual(new, old)
        self.assertEqual(out["resolved"], [old])
        self.assertEqual(out["dispositions"][0]["first_round"], 2)

    def test_resolved_finding_reopens_with_same_id(self):
        w = self._file(0, self.LINES[:2])
        ids = [d["id"] for d in self.run_dispose(*(self._f(w, t) for t in self.LINES[:2]))["dispositions"]]
        self.run_dispose(self._f(w, self.LINES[0]))
        out = self.run_dispose(*(self._f(w, t) for t in self.LINES[:2]))
        self.assertEqual([d["id"] for d in out["dispositions"]], ids)


class MalformedStateTest(DisposeTestBase):
    """Fix round 1: a malformed state file is an error naming the fix, not a traceback."""

    BAD = [
        [],
        {"round": "1", "findings": {}},
        {"round": 1, "findings": []},
        {"round": 1, "findings": {"x": {"status": "open"}}},
        {"round": 1, "findings": {"x": "open"}},
        {"round": 1, "findings": {}, "deferrals": [1]},
    ]

    def test_dispose_rejects_malformed_state(self):
        for bad in self.BAD:
            with self.subTest(bad=bad):
                with open(self.state, "w") as fh:
                    json.dump(bad, fh)
                with self.assertRaises(td.DisposeError) as cm:
                    self.run_dispose(finding(OLD_IN_AREA + ":4", "total += i"))
                self.assertIn("delete it", str(cm.exception))

    def test_cli_resolve_on_malformed_state_exits_1(self):
        with open(self.state, "w") as fh:
            json.dump({"round": 2, "findings": {"x": {"last_reported_round": 1}}}, fh)
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(td.main(["resolve", "--state", self.state, "--id", "x"]), 1)
        self.assertIn("malformed", err.getvalue())



class UserGitConfigTest(DisposeTestBase):
    """Final review round 1: user diff config does not change which files are the branch's."""

    def test_branch_files_survive_diff_config(self):
        for key, value in (("diff.noprefix", "true"), ("color.ui", "always"), ("diff.relative", "true"),
                           ("core.quotepath", "true")):
            git(self.repo, "config", "--local", key, value)
        write(self.repo, OLD_OUTSIDE, OLD_TEXT + "# uncommitted\n")
        self.assertEqual(td.branch_changed_files(self.repo, self.base), {BRANCH_FILE, OLD_OUTSIDE})


if __name__ == "__main__":
    unittest.main()
