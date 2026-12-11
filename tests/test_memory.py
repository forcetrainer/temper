"""Tests for scripts/temper_memory.py. Every test works in a temp directory."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "scripts"))

import temper_memory as tm  # noqa: E402

JUDGMENT_ALL = ",".join(tm.JUDGMENT_TESTS)


def read_text(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def make_constraint(i, **over):
    base = dict(
        id="rule-{}".format(i),
        rule="Keep money as integer cents number {}".format(i),
        scope="repo",
        because="Floating point rounding breaks the ledger totals in subtle ways.",
        source="docs/temper/specs/docs-model.md",
    )
    base.update(over)
    return tm.Constraint(**base)


class MemoryTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="temper-memory-test-")
        root = self._tmp.name
        self.path = os.path.join(root, "docs", "temper", "constraints.md")
        self.marker_dir = os.path.join(root, "docs", "temper", "constraints.approved")
        self.specs_dir = os.path.join(root, "docs", "temper", "specs")
        os.makedirs(self.specs_dir)
        with open(os.path.join(self.specs_dir, "a.md"), "w", encoding="utf-8") as fh:
            fh.write("# Spec\n\nSpecs own the behaviour of the ledger.\n")

    def tearDown(self):
        self._tmp.cleanup()

    def add(self, rec, approved=tm.JUDGMENT_TESTS):
        return tm.add_constraint(self.path, rec, frozenset(approved),
                                 self.marker_dir, self.specs_dir)

    def markers(self):
        if not os.path.isdir(self.marker_dir):
            return []
        return sorted(os.listdir(self.marker_dir))


class ThirteenthConstraintTest(MemoryTestCase):
    def test_twelve_constraints_are_accepted(self):
        for i in range(tm.CAP):
            self.add(make_constraint(i))
        self.assertEqual(len(tm.load_constraints(self.path)), tm.CAP)
        self.assertEqual(tm.check_constraints(self.path, self.marker_dir), [])

    def test_thirteenth_is_refused_and_names_the_fix(self):
        for i in range(tm.CAP):
            self.add(make_constraint(i))
        before = read_text(self.path)
        with self.assertRaises(tm.ConstraintError) as ctx:
            self.add(make_constraint(99))
        message = str(ctx.exception)
        self.assertIn("cap", message)
        self.assertIn("temper_memory.py remove <id>", message)
        self.assertEqual(ctx.exception.tests, ("cap",))
        self.assertEqual(read_text(self.path), before)
        self.assertEqual(len(tm.load_constraints(self.path)), tm.CAP)


class AuthoringTestsTest(MemoryTestCase):
    def assertRefusedNaming(self, rec, test, approved=tm.JUDGMENT_TESTS):
        with self.assertRaises(tm.ConstraintError) as ctx:
            self.add(rec, approved=approved)
        self.assertIn(test, ctx.exception.tests)
        self.assertIn("[{}]".format(test), str(ctx.exception))
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.markers(), [])

    def test_missing_reason_fails_has_reason(self):
        self.assertRefusedNaming(make_constraint(1, because="because"), "has-reason")

    def test_rule_already_in_a_spec_fails_not_in_spec(self):
        self.assertRefusedNaming(
            make_constraint(1, rule="Specs own the behaviour of the ledger."),
            "not-in-spec")

    def test_judgment_test_without_approval_is_refused_naming_it(self):
        for test in tm.JUDGMENT_TESTS:
            others = [t for t in tm.JUDGMENT_TESTS if t != test]
            with self.subTest(test=test):
                with self.assertRaises(tm.ConstraintError) as ctx:
                    self.add(make_constraint(1), approved=others)
                self.assertEqual(ctx.exception.tests, (test,))
                self.assertIn("test '{}'".format(test), str(ctx.exception))
                self.assertFalse(os.path.exists(self.path))

    def test_all_judgment_tests_approved_passes(self):
        self.add(make_constraint(1), approved=tm.JUDGMENT_TESTS)
        self.assertEqual(len(tm.load_constraints(self.path)), 1)

    def test_word_budget_refuses_long_rule(self):
        long_rule = " ".join(["word"] * (tm.WORD_BUDGETS["rule"] + 1))
        self.assertRefusedNaming(make_constraint(1, rule=long_rule), "word-budget")

    def test_duplicate_rule_is_refused(self):
        self.add(make_constraint(1))
        with self.assertRaises(tm.ConstraintError) as ctx:
            self.add(make_constraint(2, rule=make_constraint(1).rule))
        self.assertIn("not-duplicate", ctx.exception.tests)
        self.assertIn("rule-1", str(ctx.exception))
        self.assertEqual(len(tm.load_constraints(self.path)), 1)

    def test_parse_approval_rejects_mechanical_and_unknown_names(self):
        with self.assertRaises(tm.ConstraintError):
            tm.parse_approval("has-reason")
        with self.assertRaises(tm.ConstraintError):
            tm.parse_approval("made-up")
        self.assertEqual(tm.parse_approval(JUDGMENT_ALL), frozenset(tm.JUDGMENT_TESTS))


class MarkerTest(MemoryTestCase):
    def test_approved_add_writes_marker_keyed_by_change(self):
        self.add(make_constraint(1))
        names = self.markers()
        self.assertEqual(len(names), 1)
        with open(os.path.join(self.marker_dir, names[0]), encoding="utf-8") as fh:
            body = json.load(fh)
        self.assertEqual(body["action"], "add")
        self.assertEqual(body["id"], "rule-1")
        self.assertEqual(body["key"], names[0][:-len(".json")])
        self.assertEqual(body["after"], tm._sha(read_text(self.path)))
        self.assertEqual(body["before"], tm._sha(""))
        self.assertEqual(sorted(body["approved_tests"]), sorted(tm.JUDGMENT_TESTS))

    def test_edit_and_remove_write_markers(self):
        self.add(make_constraint(1))
        tm.edit_constraint(self.path, "rule-1",
                           {"because": "A different and longer reason for the rule."},
                           frozenset(tm.JUDGMENT_TESTS), self.marker_dir, self.specs_dir)
        self.assertEqual(len(self.markers()), 2)
        tm.remove_constraint(self.path, "rule-1", self.marker_dir)
        self.assertEqual(len(self.markers()), 3)
        self.assertFalse(os.path.exists(self.path))

    def test_refused_change_writes_no_marker(self):
        with self.assertRaises(tm.ConstraintError):
            self.add(make_constraint(1), approved=())
        self.assertEqual(self.markers(), [])


class FreshCloneTest(MemoryTestCase):
    def test_copied_file_and_marker_dir_pass_check_in_fresh_dir(self):
        import shutil
        self.add(make_constraint(1))
        self.add(make_constraint(2, rule="Keep ledger totals reconciled daily."))
        with tempfile.TemporaryDirectory(prefix="temper-fresh-clone-") as fresh:
            new_path = os.path.join(fresh, "docs", "temper", "constraints.md")
            os.makedirs(os.path.dirname(new_path))
            shutil.copy(self.path, new_path)
            shutil.copytree(self.marker_dir, os.path.join(os.path.dirname(new_path), "constraints.approved"))
            self.assertEqual(tm.check_constraints(new_path), [])

    def test_default_marker_dir_is_beside_the_file(self):
        self.assertEqual(tm.marker_dir_for(self.path), self.marker_dir)


class CheckTest(MemoryTestCase):
    def test_missing_or_empty_file_passes(self):
        self.assertEqual(tm.check_constraints(self.path, self.marker_dir), [])

    def test_direct_edit_without_marker_is_caught(self):
        self.add(make_constraint(1))
        self.assertEqual(tm.check_constraints(self.path, self.marker_dir), [])
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write("\n## sneaky\n**Rule:** Do the thing by hand now.\n"
                     "**Scope:** repo\n**Because:** It was edited directly.\n"
                     "**Source:** none here\n")
        problems = tm.check_constraints(self.path, self.marker_dir)
        self.assertTrue(any("[direct-edit]" in p for p in problems), problems)

    def test_format_defect_is_reported(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("## dup\n**Rule:** One rule here.\n**Scope:** repo\n"
                     "**Because:** A reason that is long enough.\n"
                     "**Source:** x\n\n## dup\n**Rule:** Two rule.\n")
        problems = tm.check_constraints(self.path, self.marker_dir)
        self.assertEqual(len(problems), 1)
        self.assertIn("duplicate constraint id 'dup'", problems[0])

    def test_unreadable_line_fails_loud_with_line_number(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("## ok-id\nnot a field line\n")
        problems = tm.check_constraints(self.path, self.marker_dir)
        self.assertEqual(len(problems), 1)
        self.assertIn("line 2", problems[0])

    def test_parse_render_round_trip(self):
        recs = [make_constraint(1), make_constraint(2)]
        text = tm.render_constraints(recs)
        self.assertEqual(tm.parse_constraints(text), recs)
        self.assertEqual(tm.render_constraints(tm.parse_constraints(text)), text)


class FileWritingTestCase(MemoryTestCase):
    """Shared helper. Holds no tests, so subclasses don't run the tests twice."""

    def write(self, text):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(text)


class TitledFileTest(FileWritingTestCase):
    """Setup scaffolds a file holding only a title: it is empty, not an error."""

    def test_title_and_no_entries_is_empty_and_checks_clean(self):
        self.write("# Constraints\n")
        self.assertEqual(tm.load_constraints(self.path), [])
        self.assertEqual(tm.check_constraints(self.path, self.marker_dir), [])

    def test_add_to_a_titled_file_then_check_passes(self):
        self.write("# Constraints\n")
        self.add(make_constraint(1))
        self.assertEqual([r.id for r in tm.load_constraints(self.path)], [make_constraint(1).id])
        self.assertEqual(tm.check_constraints(self.path, self.marker_dir), [])

    def test_title_only_file_with_marked_entries_is_a_direct_edit(self):
        self.add(make_constraint(1))
        self.add(make_constraint(2, rule="Keep ledger totals reconciled daily."))
        self.write("# Constraints\n")  # emptied by hand
        problems = tm.check_constraints(self.path, self.marker_dir)
        self.assertEqual(len(problems), 1)
        self.assertIn("[direct-edit]", problems[0])
        self.assertIn(make_constraint(1).id, problems[0])

    def test_title_only_file_after_every_entry_was_removed_is_clean(self):
        self.add(make_constraint(1))
        tm.remove_constraint(self.path, make_constraint(1).id, self.marker_dir)
        self.write("# Constraints\n")
        self.assertEqual(tm.check_constraints(self.path, self.marker_dir), [])

    def test_prose_after_the_title_is_still_unreadable(self):
        self.write("# Constraints\n\nNone recorded yet.\n")
        problems = tm.check_constraints(self.path, self.marker_dir)
        self.assertEqual(len(problems), 1)
        self.assertIn("line 3", problems[0])


class CliTest(MemoryTestCase):
    def run_cli(self, *args):
        cmd = [sys.executable, os.path.join(REPO, "scripts", "temper_memory.py"),
               "--file", self.path, "--marker-dir", self.marker_dir,
               "--specs-dir", self.specs_dir, *args]
        return subprocess.run(cmd, capture_output=True, text=True)

    def test_cli_add_check_and_refusal(self):
        ok = self.run_cli("add", "--id", "money-cents",
                          "--rule", "Keep money as integer cents everywhere.",
                          "--because", "Floating point rounding breaks ledger totals.",
                          "--source", "docs/temper/specs/docs-model.md",
                          "--user-approved", JUDGMENT_ALL)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(self.run_cli("check").returncode, 0)

        refused = self.run_cli("add", "--id", "no-reason",
                               "--rule", "Keep the output stable across runs.",
                               "--because", "no",
                               "--source", "docs/temper/specs/docs-model.md",
                               "--user-approved", JUDGMENT_ALL)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("has-reason", refused.stderr)

    def test_cli_check_fails_on_direct_edit(self):
        self.run_cli("add", "--id", "money-cents",
                     "--rule", "Keep money as integer cents everywhere.",
                     "--because", "Floating point rounding breaks ledger totals.",
                     "--source", "docs/temper/specs/docs-model.md",
                     "--user-approved", JUDGMENT_ALL)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write("\n## extra\n**Rule:** Hand edited rule text.\n"
                     "**Scope:** repo\n**Because:** Edited by hand, no marker.\n"
                     "**Source:** nowhere\n")
        result = self.run_cli("check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("[direct-edit]", result.stderr)



class MissingOrEmptiedFileTest(FileWritingTestCase):
    """Final review round 1: a missing or emptied file is checked against the markers too."""

    def test_deleted_file_with_marked_entries_is_a_direct_edit(self):
        self.add(make_constraint(1))
        os.remove(self.path)
        problems = tm.check_constraints(self.path, self.marker_dir)
        self.assertEqual(len(problems), 1)
        self.assertIn("[direct-edit]", problems[0])
        self.assertIn("is missing", problems[0])
        self.assertIn(make_constraint(1).id, problems[0])

    def test_zero_byte_file_with_marked_entries_is_a_direct_edit(self):
        self.add(make_constraint(1))
        self.write("")
        problems = tm.check_constraints(self.path, self.marker_dir)
        self.assertEqual(len(problems), 1)
        self.assertIn("has no constraints", problems[0])

    def test_missing_file_with_no_live_markers_is_clean(self):
        self.add(make_constraint(1))
        tm.remove_constraint(self.path, make_constraint(1).id, self.marker_dir)
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(tm.check_constraints(self.path, self.marker_dir), [])


if __name__ == "__main__":
    unittest.main()
