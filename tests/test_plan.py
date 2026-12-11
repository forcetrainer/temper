import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import temper_plan as tp  # noqa: E402

REAL_PLAN = os.path.join(ROOT, "docs", "temper", "plans", "2026-12-10-temper-v1.md")


def task(n, depends="none", files="`a%d.py`", tier="standard (ok)", acceptance="```\ntrue\n```",
         spec="[build#BU1]", drop=None, tests="- t"):
    fields = [
        ("Goal", "do it"), ("Spec", spec), ("Files", files % n if "%d" in files else files),
        ("Tests", tests), ("Acceptance", "\n  " + acceptance.replace("\n", "\n  ")),
        ("Tier", tier), ("Depends", depends),
    ]
    out = ["## Task %d: t%d" % (n, n), ""]
    for k, v in fields:
        if k == drop:
            continue
        out.append("- **%s:** %s" % (k, v))
    return "\n".join(out) + "\n"


def parse_text(text):
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
        f.write(text)
    try:
        return tp.parse(f.name)
    finally:
        os.unlink(f.name)


def lint_text(text, changed=None):
    return tp.lint(parse_text(text), text, changed)


class ParseTests(unittest.TestCase):
    def test_fields(self):
        t = parse_text(task(4, depends="1, 2", files="`x/y.py`, `z.md`",
                            acceptance="```\ncmd one\ncmd two\n```", spec="[a#B1], [c#D2]",
                            tier="complex (why)"))[0]
        self.assertEqual(t["id"], 4)
        self.assertEqual(t["depends"], [1, 2])
        self.assertEqual(t["files"], ["x/y.py", "z.md"])
        self.assertEqual(t["acceptance"], ["cmd one", "cmd two"])
        self.assertEqual(t["spec_refs"], ["a#B1", "c#D2"])
        self.assertEqual((t["tier"], t["tier_reason"]), ("complex", "why"))

    def test_none_depends_and_order(self):
        ts = parse_text(task(5) + task(2))
        self.assertEqual([t["id"] for t in ts], [5, 2])
        self.assertEqual(ts[0]["depends"], [])


class LintTests(unittest.TestCase):
    def test_clean(self):
        e, w = lint_text(task(1) + task(2, depends="1") + task(3))
        self.assertEqual((e, w), ([], []))

    def test_missing_field(self):
        e, _ = lint_text(task(1, drop="Tests"))
        self.assertTrue(any("Tests" in x for x in e))

    def test_unfenced_acceptance(self):
        e, _ = lint_text(task(1, acceptance="run python3 -m unittest"))
        self.assertTrue(any("fenced" in x for x in e))

    def test_cycle_and_unknown(self):
        e, _ = lint_text(task(1, depends="2") + task(2, depends="1"))
        self.assertTrue(any("cycle" in x for x in e))
        e, _ = lint_text(task(1, depends="9"))  # unknown
        self.assertTrue(any("unknown task 9" in x for x in e))

    def test_changed_sections(self):
        text = task(1, spec="[build#BU1]")
        self.assertEqual(lint_text(text)[0], [])  # no list: skipped
        self.assertEqual(lint_text(text, ["build#BU1", "build#BU1.4"])[0], [])
        e, _ = lint_text(text, ["build#BU9"])
        self.assertTrue(any("build#BU9" in x for x in e))

    def test_complex_needs_reason(self):
        e, _ = lint_text(task(1, tier="complex"))
        self.assertTrue(any("complex" in x for x in e))
        self.assertEqual(lint_text(task(1, tier="complex (risky)"))[0], [])

    def test_pure_chain_warning(self):
        chain = task(1) + task(2, depends="1") + task(3, depends="2")
        e, w = lint_text(chain)
        self.assertEqual(e, [])
        self.assertEqual(len(w), 1)
        reason = "## Decisions made while planning\n\n- **Chain:** each builds on the last.\n"
        _, w = lint_text(chain + "\n" + reason)
        self.assertEqual(w, [])
        # a Chain line outside the Decisions section does not count
        _, w = lint_text("- **Chain:** nope\n\n" + chain)
        self.assertEqual(len(w), 1)
        _, w = lint_text(chain + "\n## Decisions made while planning\n\n- **Chain:**\n")
        self.assertEqual(len(w), 1)

    def test_empty_acceptance_and_unclosed_fence(self):
        e, _ = lint_text(task(1, acceptance="```\n```"))
        self.assertTrue(any("no commands" in x for x in e))
        text = task(1, acceptance="```\ntrue") + task(2, drop="Tests")
        ts = parse_text(text)
        self.assertEqual([t["id"] for t in ts], [1, 2])  # later task not swallowed
        e, _ = tp.lint(ts, text)
        self.assertTrue(any("Task 1" in x and "never closed" in x for x in e))
        self.assertTrue(any("Task 2" in x and "Tests" in x for x in e))

    def test_spec_without_refs(self):
        e, _ = lint_text(task(1, spec="the whole thing"))
        self.assertTrue(any("[spec#section]" in x for x in e))

    def test_depends_parsing(self):
        t = parse_text(task(3, depends="1, 2 (after task 7 lands)"))[0]
        self.assertEqual(t["depends"], [1, 2])
        t = parse_text(task(3, depends="1 2"))[0]
        self.assertEqual(t["depends"], [1, 2])
        e, _ = lint_text(task(3, depends="needs 7 first"))
        self.assertTrue(any("Depends must be task numbers" in x for x in e))
        self.assertEqual(parse_text(task(3, depends="none"))[0]["depends"], [])

    def test_self_dependency(self):
        e, _ = lint_text(task(1, depends="1"))
        self.assertTrue(any("itself" in x for x in e))

    def test_real_plan_lints_clean(self):
        tasks = tp.parse(REAL_PLAN)
        with open(REAL_PLAN, encoding="utf-8") as f:
            e, _ = tp.lint(tasks, f.read())
        self.assertEqual(e, [])
        self.assertTrue(tasks)


FIXTURE = (task(1, files="`a.py`") + task(2, depends="1", files="`b.py`")
           + task(3, files="`c.py`") + task(4, files="`c.py`"))


class CliTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "temper_plan.py"), *args],
                              capture_output=True, text=True)

    def fixture(self, text=FIXTURE):
        f = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False)
        f.write(text)
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_lint_real_plan(self):
        r = self.run_cli("lint", REAL_PLAN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_the_scheduler_and_next_command_are_gone(self):
        for name in ("schedule", "touches_hotspot", "DEFAULT_HOTSPOTS"):
            self.assertFalse(hasattr(tp, name), name)
        r = self.run_cli("next", self.fixture())
        self.assertEqual(r.returncode, 2)

    def test_lint_failure_exit(self):
        r = self.run_cli("lint", self.fixture(task(1, depends="7")))
        self.assertEqual(r.returncode, 1)
        self.assertIn("unknown task 7", r.stdout)

    def test_changed_sections_flag(self):
        path = self.fixture(task(1))
        self.assertEqual(self.run_cli("lint", path, "--changed-sections", "build#BU1").returncode, 0)
        self.assertEqual(self.run_cli("lint", path, "--changed-sections", "build#BU9").returncode, 1)



def task_with(n, extra, **kw):
    """A task whose field block gets extra lines (Test changes, Subset) after Tests."""
    return task(n, **kw).replace("- **Acceptance:**", extra + "\n- **Acceptance:**")


TC = ("- **Test changes:**\n"
      "  - delete: `tests/a.py::test_x`, `tests/b.py`\n"
      "  - rewrite: `tests/a.py::TestK`")


class TestChangesParseTests(unittest.TestCase):
    def test_delete_and_rewrite_lists(self):
        t = parse_text(task_with(1, TC))[0]
        self.assertEqual(t["test_changes"], {"delete": ["tests/a.py::test_x", "tests/b.py"],
                                             "rewrite": ["tests/a.py::TestK"]})
        self.assertEqual(t["test_changes_errors"], [])
        self.assertEqual(lint_text(task_with(1, TC)), ([], []))

    def test_a_task_without_the_field_declares_nothing(self):
        t = parse_text(task(1))[0]
        self.assertEqual(t["test_changes"], {"delete": [], "rewrite": []})
        self.assertEqual(t["subset"], "")
        self.assertEqual(lint_text(task(1)), ([], []))

    def test_a_title_with_a_comma_or_double_colon_is_one_entry(self):
        extra = "- **Test changes:**\n  rewrite: `t.test.js::returns a, b`, `u.test.js::a::b`"
        t = parse_text(task_with(1, extra))[0]
        self.assertEqual(t["test_changes"]["rewrite"], ["t.test.js::returns a, b", "u.test.js::a::b"])
        self.assertEqual(lint_text(task_with(1, extra)), ([], []))

    def test_test_changes_does_not_leak_into_tests_and_none_expected_declares_nothing(self):
        t = parse_text(task_with(1, "- **Test changes:** none expected."))[0]
        self.assertEqual(t["test_changes"], {"delete": [], "rewrite": []})
        self.assertNotIn("none expected", t["tests"])

    def test_subset_line(self):
        t = parse_text(task_with(1, "- **Subset:** the full suite takes   ten minutes"))[0]
        self.assertEqual(t["subset"], "the full suite takes ten minutes")


class TestChangesLintTests(unittest.TestCase):
    def errors(self, extra):
        return lint_text(task_with(1, extra))[0]

    def test_an_entry_without_backticks_fails(self):
        errs = self.errors("- **Test changes:**\n  delete: tests/a.py::test_x")
        self.assertEqual(len(errs), 1)
        self.assertIn("not in backticks", errs[0])
        self.assertIn("write each entry in backticks", errs[0])

    def test_entries_need_commas_and_closed_backticks(self):
        self.assertTrue(self.errors("- **Test changes:**\n  delete: `a.py` `b.py`"))
        self.assertTrue(self.errors("- **Test changes:**\n  delete: `a.py"))

    def test_a_bare_file_under_rewrite_fails_but_not_under_delete(self):
        errs = self.errors("- **Test changes:**\n  rewrite: `tests/a.py`")
        self.assertEqual(len(errs), 1)
        self.assertIn("bare file", errs[0])
        self.assertEqual(self.errors("- **Test changes:**\n  delete: `tests/a.py`"), [])

    def test_an_empty_name_or_file_fails(self):
        self.assertIn("needs both a file and a name", self.errors("- **Test changes:**\n  delete: `tests/a.py::`")[0])
        self.assertIn("needs both a file and a name", self.errors("- **Test changes:**\n  rewrite: `::test_x`")[0])
        self.assertTrue(self.errors("- **Test changes:**\n  delete: ``"))

    def test_missing_declared_tests_warn_without_failing(self):
        seen = []

        def exists(f, name):
            seen.append((f, name))
            return (f, name) == ("tests/a.py", "test_x")
        text = task_with(1, TC)
        errors, warnings = tp.lint(parse_text(text), text, exists=exists)
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 2)
        self.assertTrue(all("does not exist at the run's base" in w for w in warnings))
        self.assertIn("`tests/b.py`", warnings[0])
        self.assertIn("`tests/a.py::TestK`", warnings[1])
        self.assertEqual(len(seen), 3)

    def test_acceptance_without_the_test_command_warns_unless_a_subset_is_given(self):
        text = task(1, acceptance="```\npython3 -m unittest tests.test_a\n```")
        errors, warnings = tp.lint(parse_text(text), text, test_command="python3 -m unittest discover -s tests")
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("**Subset:**", warnings[0])
        sub = task_with(1, "- **Subset:** too slow", acceptance="```\npython3 -m unittest tests.test_a\n```")
        self.assertEqual(tp.lint(parse_text(sub), sub, test_command="python3 -m unittest discover -s tests"), ([], []))
        # no test_command configured: no warning
        self.assertEqual(tp.lint(parse_text(text), text, test_command=""), ([], []))
        # the command present (whitespace aside): no warning
        full = task(1, acceptance="```\nother\npython3   -m unittest discover -s tests\n```")
        self.assertEqual(tp.lint(parse_text(full), full, test_command="python3 -m unittest discover -s tests"), ([], []))


class DeclaredDiffTests(unittest.TestCase):
    def test_diff_lists_new_entries_and_new_or_changed_subsets(self):
        old = parse_text(task_with(1, TC) + task_with(2, "- **Subset:** slow"))
        new = parse_text(task_with(1, TC + "\n  - delete: `tests/c.py::test_y`")
                         + task_with(2, "- **Subset:** slower") + task_with(3, "- **Subset:** x"))
        self.assertEqual(tp.diff_declared(old, new),
                         {"tests": ["task 1 delete: tests/c.py::test_y"], "subset": [2, 3]})
        self.assertEqual(tp.diff_declared(new, new), {"tests": [], "subset": []})


class BaseCheckTests(unittest.TestCase):
    def test_cli_lint_with_base_warns_on_missing_declared_tests_and_reads_test_command(self):
        import shutil
        sys.path.insert(0, os.path.join(ROOT, "tests"))
        from helpers import temp_git_repo
        with temp_git_repo() as repo:
            def w(rel, text):
                os.makedirs(os.path.dirname(os.path.join(repo, rel)) or repo, exist_ok=True)
                with open(os.path.join(repo, rel), "w", encoding="utf-8") as fh:
                    fh.write(text)
            w("tests/test_a.py", "class TestK(unittest.TestCase):\n    def test_x(self):\n        pass\n")
            w("temper.toml", 'test_command = "make check"\n')
            plan = ("# P\n\n" + task_with(1, TC.replace("tests/a.py", "tests/test_a.py")
                                            + "\n  - delete: `tests/test_a.py::test_gone`"))
            w("docs/plan.md", plan)
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "x"], cwd=repo, check=True)
            proc = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "temper_plan.py"), "lint",
                                   os.path.join(repo, "docs/plan.md"), "--base", "HEAD"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("`tests/test_a.py::test_gone` does not exist at the run's base", proc.stdout)
            self.assertIn("`tests/b.py`", proc.stdout)  # bare file missing at base
            self.assertNotIn("`tests/test_a.py::test_x` does not exist", proc.stdout)
            self.assertNotIn("TestK` does not exist", proc.stdout)
            self.assertIn("leaves out the test command `make check`", proc.stdout)


if __name__ == "__main__":
    unittest.main()
