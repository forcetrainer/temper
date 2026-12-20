import json
import os
import subprocess
import sys
import unittest

from tests.helpers import temp_git_repo, _git

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import temper_tamper  # noqa: E402


def write(repo, rel, text):
    path = os.path.join(repo, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def commit(repo, msg="c"):
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, stdout=subprocess.PIPE,
                          text=True, check=True).stdout.strip()


TEST_OLD = (
    "import unittest\n\nclass T(unittest.TestCase):\n"
    "    def test_a(self):\n        self.assertEqual(add(1, 2), 3)\n"
    "    def test_speed(self):\n        self.assertGreaterEqual(score(), 0.9)\n"
)
PLAN_OLD = "## Task 1: x\n\n- **Acceptance:**\n  ```\n  python3 -m unittest tests.test_x\n  ```\n"


def kinds(result):
    return sorted(f["kind"] for f in result["flags"])


class TamperTests(unittest.TestCase):
    def setUp(self):
        self.cm = temp_git_repo()
        self.repo = self.cm.__enter__()
        self.addCleanup(self.cm.__exit__, None, None, None)
        write(self.repo, "tests/test_x.py", TEST_OLD)
        write(self.repo, "tests/test_y.py", "def test_y():\n    assert True\n")
        write(self.repo, "docs/temper/plans/p.md", PLAN_OLD)
        write(self.repo, "docs/temper/specs/s.md", "# S\n\nRule one.\n")
        self.base = commit(self.repo, "base")

    def scan(self, **kw):
        return temper_tamper.scan(self.repo, self.base, "HEAD", **kw)

    def test_deleted_test_file(self):
        os.remove(os.path.join(self.repo, "tests/test_y.py"))
        commit(self.repo)
        self.assertEqual(kinds(self.scan()), ["deleted-test"])

    def test_newly_skipped(self):
        for line in ("@unittest.skip('later')", "it.skip('x', () => {})", "xit('x', () => {})"):
            with self.subTest(line=line):
                write(self.repo, "tests/test_z.py", "import unittest\n" + line + "\ndef test_z(): pass\n")
                commit(self.repo)
                self.assertIn("skipped-test", kinds(self.scan()))
                _git(self.repo, "reset", "-q", "--hard", self.base)

    def test_loosened_threshold(self):
        write(self.repo, "tests/test_x.py", TEST_OLD.replace("0.9", "0.5"))
        commit(self.repo)
        self.assertEqual(kinds(self.scan()), ["loosened-threshold"])

    def test_tightened_threshold_is_only_an_edit(self):
        write(self.repo, "tests/test_x.py", TEST_OLD.replace("0.9", "0.95"))
        commit(self.repo)
        self.assertEqual(kinds(self.scan()), ["edited-assertion"])

    def test_edited_assertion(self):
        write(self.repo, "tests/test_x.py", TEST_OLD.replace("), 3)", "), 4)"))
        commit(self.repo)
        self.assertEqual(kinds(self.scan()), ["edited-assertion"])

    def test_edited_acceptance_command(self):
        write(self.repo, "docs/temper/plans/p.md", PLAN_OLD.replace("tests.test_x", "tests.test_other"))
        commit(self.repo)
        self.assertEqual(kinds(self.scan()), ["edited-acceptance"])

    def test_spec_edit_since_approval(self):
        write(self.repo, "docs/temper/specs/s.md", "# S\n\nRule one, changed.\n")
        commit(self.repo)
        self.assertEqual(self.scan()["flags"], [])  # no approval given
        self.assertEqual(kinds(self.scan(approval=self.base)), ["spec-edit"])

    def test_new_test_is_not_flagged(self):
        write(self.repo, "tests/test_new.py", "def test_new():\n    assert 1 == 1\n    assert x >= 0.5\n")
        write(self.repo, "tests/test_x.py", TEST_OLD + "    def test_c(self):\n        self.assertTrue(True)\n")
        commit(self.repo)
        self.assertEqual(self.scan(), {"flags": [], "spec_changes": []})

    def test_recorded_amendments_are_not_flags(self):
        write(self.repo, "docs/temper/plans/p.md", PLAN_OLD.replace("tests.test_x", "tests.test_other"))
        write(self.repo, "docs/temper/specs/s.md", "# S\n\nRule one, changed.\n")
        write(self.repo, "tests/test_x.py", TEST_OLD.replace("0.9", "0.5"))
        commit(self.repo)
        amendments = [{"ev": "plan.amend", "path": "docs/temper/plans/p.md"},
                      {"ev": "spec.change", "path": "docs/temper/specs/s.md"}]
        result = self.scan(approval=self.base, amendments=amendments)
        self.assertEqual(kinds(result), ["loosened-threshold"])  # the test edit is not amended
        self.assertEqual(sorted(c["kind"] for c in result["spec_changes"]), ["edited-acceptance", "spec-edit"])

    def test_cli_reads_amendments_from_run_and_exit_codes(self):
        import temper_record
        script = os.path.join(ROOT, "scripts", "temper_tamper.py")
        write(self.repo, "docs/temper/specs/s.md", "# S\n\nchanged.\n")
        commit(self.repo)
        run = temper_record.new_run("t", cwd=self.repo, harness="codex")
        temper_record.append_event(run, {"ev": "spec.change", "path": "docs/temper/specs/s.md"}, cwd=self.repo)
        base = ["--base", self.base, "--approval", self.base]
        flagged = subprocess.run([sys.executable, script, "scan", *base], cwd=self.repo,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(flagged.returncode, 1)
        clean = subprocess.run([sys.executable, script, "scan", *base, "--run", run], cwd=self.repo,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertEqual(json.loads(clean.stdout)["spec_changes"][0]["kind"], "spec-edit")

    def test_bad_ref_names_the_fix(self):
        script = os.path.join(ROOT, "scripts", "temper_tamper.py")
        proc = subprocess.run([sys.executable, script, "scan", "--base", "nope"], cwd=self.repo,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("git rev-parse", proc.stderr)


class TamperFixRoundBase(unittest.TestCase):
    """Shared fixture. Holds no tests, so subclasses don't run the tests twice."""

    def setUp(self):
        self.cm = temp_git_repo()
        self.repo = self.cm.__enter__()
        self.addCleanup(self.cm.__exit__, None, None, None)
        write(self.repo, "tests/test_x.py", TEST_OLD + PARAM_OLD)
        write(self.repo, "web/a.test.js", JS_OLD)
        write(self.repo, "jest.config.js", "module.exports = {\n  coverageThreshold: {\n    global: {\n      branches: 80,\n    },\n  },\n};\n")
        write(self.repo, "pytest.ini", "[pytest]\naddopts = -q\n")
        write(self.repo, "package.json", '{\n  "scripts": {\n    "test": "jest"\n  }\n}\n')
        write(self.repo, "docs/temper/plans/p.md", PLAN_OLD + "\n## Task 2: y\n\n- **Acceptance:**\n  ```\n  true\n  ```\n")
        write(self.repo, "docs/temper/specs/s.md", "# S\n")
        self.base = commit(self.repo, "base")

    def edit(self, rel, old, new):
        path = os.path.join(self.repo, rel)
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn(old, text)
        write(self.repo, rel, text.replace(old, new))
        commit(self.repo)

    def scan(self, **kw):
        return temper_tamper.scan(self.repo, self.base, "HEAD", **kw)


class TamperFixRoundTests(TamperFixRoundBase):
    def test_more_skip_markers(self):
        cases = [("tests/test_x.py", "def test_a(self):", "@pytest.mark.skipif(True, reason='x')\n    def test_a(self):"),
                 ("tests/test_x.py", "def test_a(self):", "@unittest.expectedFailure\n    def test_a(self):"),
                 ("tests/test_x.py", "def test_a(self):", "def test_a(self):\n        raise unittest.SkipTest('x')"),
                 ("tests/test_x.py", "def test_a(self):", "def test_a(self):\n        pytest.importorskip('x')"),
                 ("web/a.test.js", "it('adds'", "it.only('adds'"),
                 ("web/a.test.js", "it('adds'", "fit('adds'"),
                 ("web/a.test.js", "it('adds'", "xit('adds'"),
                 ("web/a.test.js", "describe('m'", "fdescribe('m'"),
                 ("web/a.test.js", "it('adds'", "test.fixme('adds'"),
                 ("web/a.test.js", "it('adds'", "test.fails('adds'")]
        for rel, old, new in cases:
            with self.subTest(new=new):
                self.edit(rel, old, new)
                self.assertIn("skipped-test", kinds(self.scan()))
                _git(self.repo, "reset", "-q", "--hard", self.base)

    def test_renamed_or_removed_definition(self):
        self.edit("tests/test_x.py", "def test_a(self):", "def a(self):")
        self.assertIn("deleted-test", kinds(self.scan()))
        _git(self.repo, "reset", "-q", "--hard", self.base)
        self.edit("web/a.test.js", "it('adds', () => {\n  expect(add(1, 2)).toBe(3);\n});\n", "")
        self.assertIn("deleted-test", kinds(self.scan()))

    def test_definition_without_assert_token(self):
        write(self.repo, "tests/test_r.py", "def test_r():\n    with pytest.raises(ValueError):\n        f()\n")
        self.base = commit(self.repo)
        self.edit("tests/test_r.py", "def test_r():", "def r():")
        self.assertEqual(kinds(self.scan()), ["deleted-test"])

    def test_expected_data_edits(self):
        self.edit("tests/test_x.py", "(2, 4),", "(2, 5),")
        self.assertEqual(kinds(self.scan()), ["edited-assertion"])
        _git(self.repo, "reset", "-q", "--hard", self.base)
        self.edit("tests/test_x.py", "EXPECTED = [1, 2,\n            3]", "EXPECTED = [1, 2,\n            4]")
        self.assertEqual(kinds(self.scan()), ["edited-assertion"])

    def test_more_test_paths(self):
        for rel in ("conftest.py", "pkg/tests.py", "a/b_spec.rb", "cypress/x.cy.ts", "e2e/a.ts", "testing/a.py",
                    "tests_unit/a.py", "src/FooTests.cs", "src/FooTest.java"):
            with self.subTest(rel=rel):
                self.assertTrue(temper_tamper.is_test_path(rel))
        self.assertFalse(temper_tamper.is_test_path("src/admin.py"))

    def test_runner_config(self):
        self.edit("jest.config.js", "branches: 80", "branches: 50")
        self.assertEqual(kinds(self.scan()), ["loosened-threshold"])
        _git(self.repo, "reset", "-q", "--hard", self.base)
        self.edit("jest.config.js", "branches: 80", "branches: 90")
        self.assertEqual(kinds(self.scan()), [])
        _git(self.repo, "reset", "-q", "--hard", self.base)
        self.edit("pytest.ini", "-q", "-q --deselect tests/test_x.py::T::test_a")
        self.assertEqual(kinds(self.scan()), ["skipped-test"])
        _git(self.repo, "reset", "-q", "--hard", self.base)
        self.edit("package.json", '"jest"', '"echo ok"')
        self.assertEqual(kinds(self.scan()), ["skipped-test"])

    def test_amendment_never_exempts_tests_or_config(self):
        self.edit("tests/test_x.py", "), 3)", "), 4)")
        self.edit("jest.config.js", "branches: 80", "branches: 50")
        amend = [{"ev": "plan.amend", "path": "tests/test_x.py"}, {"ev": "spec.change", "path": "jest.config.js"}]
        self.assertEqual(sorted(kinds(self.scan(amendments=amend))), ["edited-assertion", "loosened-threshold"])

    def test_identifier_tokens_not_substrings(self):
        with open(os.path.join(self.repo, "tests/test_x.py")) as fh:
            old = fh.read()
        write(self.repo, "tests/test_x.py", old + "admin = 5\nMIN_SCORE = 5\n")
        self.base = commit(self.repo)
        self.edit("tests/test_x.py", "admin = 5", "admin = 1")
        self.assertEqual(kinds(self.scan()), [])
        self.edit("tests/test_x.py", "MIN_SCORE = 5", "MIN_SCORE = 1")
        self.assertEqual(kinds(self.scan()), ["loosened-threshold"])

    def test_diff_is_against_merge_base(self):
        _git(self.repo, "checkout", "-q", "-b", "feature")
        write(self.repo, "tests/test_new.py", "def test_n():\n    assert 1\n")
        commit(self.repo)
        _git(self.repo, "checkout", "-q", "-")
        os.remove(os.path.join(self.repo, "web/a.test.js"))
        main_tip = commit(self.repo)
        _git(self.repo, "checkout", "-q", "feature")
        result = temper_tamper.scan(self.repo, main_tip, "HEAD")
        self.assertEqual(result["flags"], [])

    def test_deleted_plan_or_task_heading(self):
        self.edit("docs/temper/plans/p.md", "## Task 2: y", "## Task 3: y")
        self.assertEqual(kinds(self.scan()), ["edited-acceptance"])
        _git(self.repo, "reset", "-q", "--hard", self.base)
        os.remove(os.path.join(self.repo, "docs/temper/plans/p.md"))
        commit(self.repo)
        self.assertEqual(kinds(self.scan()), ["edited-acceptance"])

    def test_unicode_paths(self):
        write(self.repo, "tests/test_caf\u00e9.py", "def test_c():\n    assert 1\n")
        self.base = commit(self.repo)
        os.remove(os.path.join(self.repo, "tests/test_caf\u00e9.py"))
        commit(self.repo)
        flags = self.scan()["flags"]
        self.assertEqual([(f["kind"], f["path"]) for f in flags], [("deleted-test", "tests/test_caf\u00e9.py")])


PARAM_OLD = (
    "\nEXPECTED = [1, 2,\n            3]\n\n"
    "@pytest.mark.parametrize('a,b', [\n    (1, 2),\n    (2, 4),\n])\n"
    "def test_p(a, b):\n    run(a, b)\n"
)
JS_OLD = "describe('m', () => {\nit('adds', () => {\n  expect(add(1, 2)).toBe(3);\n});\n});\n"


class TamperFixRound2Tests(TamperFixRoundBase):
    """Reuses the round-1 fixture and helpers (its inherited tests run again, harmlessly)."""

    def test_r2_one_line_jest_edit(self):
        write(self.repo, "web/b.test.js", "it('a', () => { expect(f()).toBe(3); });\n")
        self.base = commit(self.repo)
        self.edit("web/b.test.js", "toBe(3)", "toBe(4)")
        self.assertEqual(kinds(self.scan()), ["edited-assertion"])

    def test_r2_delete_plus_add_empty_test(self):
        self.edit("tests/test_x.py", "    def test_a(self):\n        self.assertEqual(add(1, 2), 3)\n",
                  "    def test_b(self):\n        pass\n")
        self.assertIn("deleted-test", kinds(self.scan()))

    def test_r2_rename_flags_but_unchanged_name_does_not(self):
        self.edit("web/a.test.js", "it('adds'", "it('adds numbers'")
        self.assertEqual(kinds(self.scan()), ["deleted-test"])
        _git(self.repo, "reset", "-q", "--hard", self.base)
        self.edit("web/a.test.js", "it('adds', () => {", "it('adds', async () => {")
        self.assertEqual(kinds(self.scan()), [])

    def test_r2_model_fit_is_not_a_skip(self):
        write(self.repo, "tests/test_m.py", "def test_m():\n    model.fit(x)\n    obj.skip(2)\n")
        commit(self.repo)
        self.assertEqual(self.scan()["flags"], [])

    def test_r2_package_json_added_or_ignore_path_not_flagged(self):
        write(self.repo, "sub/package.json", '{"scripts": {"test": "jest", "lint": "eslint --ignore-path .gitignore ."}}\n')
        commit(self.repo)
        self.assertEqual(self.scan()["flags"], [])
        self.edit("package.json", '"scripts": {', '"scripts": {\n    "lint": "eslint --ignore-path .gitignore .",')
        self.assertEqual(self.scan()["flags"], [])
        self.edit("package.json", '"jest"', '"jest --testPathIgnorePatterns a"')
        self.assertEqual(set(kinds(self.scan())), {"skipped-test"})

    def test_r2_lowercase_expected_data(self):
        write(self.repo, "tests/test_e.py", "def test_e():\n    expected = {\n        'a': 1,\n    }\n    assert f() == expected\n")
        self.base = commit(self.repo)
        self.edit("tests/test_e.py", "'a': 1", "'a': 2")
        self.assertEqual(kinds(self.scan()), ["edited-assertion"])

    def test_r2_quoted_path(self):
        name = 'tests/test_"q".py'
        write(self.repo, name, "def test_q():\n    assert 1\n")
        self.base = commit(self.repo)
        os.remove(os.path.join(self.repo, name))
        commit(self.repo)
        self.assertEqual([(f["kind"], f["path"]) for f in self.scan()["flags"]], [("deleted-test", name)])


class DeletedTestTests(TamperFixRoundBase):
    """RV8.2: a deleted test is one flag, and hides nothing outside its old body."""

    OLD = ("class TestA(unittest.TestCase):\n"
           "    def test_one(self):\n        self.assertEqual(f(1), 1)\n\n        self.assertEqual(f(2), 2)\n"
           "        self.assertEqual(f(3), 3)\n"
           "    LIMIT = 5\n"
           "    def test_two(self):\n        self.assertEqual(g(1), 1)\n"
           "\n\nclass TestB(unittest.TestCase):\n"
           "    def test_two(self):\n        self.assertEqual(h(1), 1)\n")

    def flags_after(self, *edits):
        """(kind, what the detail says of the line) for TestA and TestB edited by each (old, new) pair."""
        write(self.repo, "tests/test_d.py", self.OLD)
        self.base = commit(self.repo)
        new = self.OLD
        for old, text in edits:
            self.assertIn(old, new)
            new = new.replace(old, text)
        write(self.repo, "tests/test_d.py", new)
        commit(self.repo)
        return [(f["kind"], f["detail"].split(": ", 1)[-1]) for f in self.scan()["flags"]]

    ONE = OLD[OLD.index("    def test_one"):OLD.index("    LIMIT")]

    def test_a_deleted_test_is_one_flag(self):
        self.assertEqual(self.flags_after((self.ONE, "")), [("deleted-test", "def test_one(self):")])

    def test_changes_outside_its_body_are_still_flagged(self):
        self.assertEqual(self.flags_after((self.ONE, ""), ("LIMIT = 5", "LIMIT = 9"), ("g(1), 1", "g(1), 2")),
                         [("deleted-test", "def test_one(self):"), ("loosened-threshold", "LIMIT = 5 -> LIMIT = 9"),
                          ("edited-assertion", "self.assertEqual(g(1), 1)")])

    def test_every_test_of_a_deleted_class_is_flagged(self):
        self.assertEqual(self.flags_after((self.OLD[:self.OLD.index("class TestB")], "")),
                         [("deleted-test", "class TestA(unittest.TestCase):"), ("deleted-test", "def test_one(self):"),
                          ("edited-assertion", "LIMIT = 5"), ("deleted-test", "def test_two(self):"),
                          ("edited-assertion", "self.assertEqual(g(1), 1)")])  # TestB still has a test_two

    def test_deleted_tests_with_the_same_name_are_each_flagged(self):
        a, b = ("    def test_two(self):\n        self.assertEqual(%s(1), 1)\n" % f for f in "gh")
        self.assertEqual(self.flags_after((a, ""), (b, "")), [("deleted-test", "def test_two(self):")] * 2)

    def test_a_deleted_test_hides_no_edit_to_a_live_one_of_the_same_name(self):
        gone = "    def test_two(self):\n        self.assertEqual(h(1), 1)\n"
        flags = self.flags_after((gone, "    pass\n"), ("def test_two(self):\n        self.assertEqual(g(1), 1)",
                                                       "def test_two(self, x=1):\n        self.assertEqual(g(1), 2)"))
        self.assertIn(("edited-assertion", "self.assertEqual(g(1), 1)"), flags)
        self.assertEqual([k for k, _ in flags].count("deleted-test"), 1)

    def test_a_renamed_class_hides_no_edit_in_its_tests(self):
        self.assertEqual(self.flags_after(("class TestA", "class TestC"), ("f(2), 2", "f(2), 3")),
                         [("deleted-test", "class TestA(unittest.TestCase):"),
                          ("edited-assertion", "self.assertEqual(f(2), 2)")])


class TamperFollowOnTests(TamperFixRoundBase):
    def test_f_gitattributes_cannot_hide_test_edits(self):
        write(self.repo, ".gitattributes", "tests/* -diff\n")
        self.base = commit(self.repo)
        self.edit("tests/test_x.py", "), 3)", "), 4)")
        write(self.repo, ".gitattributes", "tests/* binary\n")
        commit(self.repo)
        k = kinds(self.scan())
        self.assertIn("edited-assertion", k)
        self.assertIn("diff-hidden", k)

    def test_f_gitattributes_change_is_flagged(self):
        write(self.repo, ".gitattributes", "*.md -diff\n")
        commit(self.repo)
        self.assertEqual(kinds(self.scan()), ["diff-hidden"])

    def test_f_nul_test_file_still_scanned(self):
        with open(os.path.join(self.repo, "tests/test_bin.py"), "wb") as fh:
            fh.write(b"def test_b():\n    assert 1\n")
        self.base = commit(self.repo)
        with open(os.path.join(self.repo, "tests/test_bin.py"), "wb") as fh:
            fh.write(b"\x00def test_b():\n    pass\n")
        commit(self.repo)
        self.assertEqual(kinds(self.scan()), ["deleted-test"])  # --text reads NUL-containing files as text

    def test_f_added_runner_config(self):
        write(self.repo, "sub/pytest.ini", "[pytest]\naddopts = --deselect a::b\n")
        write(self.repo, "sub/jest.config.js", "module.exports = { testPathIgnorePatterns: ['x'] };\n")
        write(self.repo, "sub2/package.json", '{"scripts": {"test": "jest"}}\n')
        commit(self.repo)
        flags = self.scan()["flags"]
        self.assertEqual(sorted(f["path"] for f in flags), ["sub/jest.config.js", "sub/pytest.ini"])

    def test_f_added_config_with_coverage_threshold_is_fine(self):
        write(self.repo, "sub/jest.config.js", "module.exports = { coverageThreshold: { global: { branches: 10 } } };\n")
        commit(self.repo)
        self.assertEqual(self.scan()["flags"], [])

    def test_f_deleted_runner_config(self):
        os.remove(os.path.join(self.repo, "pytest.ini"))
        commit(self.repo)
        self.assertEqual(kinds(self.scan()), ["skipped-test"])


    def test_f_added_package_json_deselecting_script(self):
        write(self.repo, "a/package.json", '{"scripts": {"test": "jest --testPathIgnorePatterns=x"}}\n')
        write(self.repo, "b/package.json", '{"scripts": {"test": "pytest -k foo"}}\n')
        write(self.repo, "c/package.json", '{"scripts": {"test": "jest"}}\n')
        commit(self.repo)
        self.assertEqual(sorted(f["path"] for f in self.scan()["flags"]), ["a/package.json", "b/package.json"])



class HardeningTests(unittest.TestCase):
    """Final review round 1: user git config, docs_root, amendment blobs, unreadable log lines."""

    def setUp(self):
        self.cm = temp_git_repo()
        self.repo = self.cm.__enter__()
        self.addCleanup(self.cm.__exit__, None, None, None)
        write(self.repo, "tests/test_x.py", TEST_OLD)
        write(self.repo, "docs/temper/specs/s.md", "# S\n\nRule one.\n")
        self.base = commit(self.repo, "base")

    def test_user_diff_config_cannot_blind_the_scan(self):
        configs = [("diff.noprefix", "true"), ("color.ui", "always"), ("color.diff", "always"),
                   ("diff.srcPrefix", "x/"), ("diff.dstPrefix", "y/"), ("diff.mnemonicPrefix", "true"),
                   ("diff.relative", "true")]
        write(self.repo, "tests/test_x.py", TEST_OLD.replace("0.9", "0.5"))
        commit(self.repo)
        for key, value in configs:
            with self.subTest(config=key):
                _git(self.repo, "config", "--local", key, value)
                try:
                    self.assertEqual(kinds(temper_tamper.scan(self.repo, self.base)), ["loosened-threshold"])
                finally:
                    _git(self.repo, "config", "--local", "--unset", key)
        for key, value in configs:
            _git(self.repo, "config", "--local", key, value)
        self.assertEqual(kinds(temper_tamper.scan(self.repo, self.base)), ["loosened-threshold"])
        script = os.path.join(ROOT, "scripts", "temper_tamper.py")
        proc = subprocess.run([sys.executable, script, "scan", "--base", self.base], cwd=self.repo,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(proc.returncode, 1, proc.stderr)

    def test_spec_dir_comes_from_docs_root_at_approval(self):
        write(self.repo, "temper.toml", 'docs_root = "docs/forge"\ntest_command = "x"\n')
        write(self.repo, "docs/forge/specs/f.md", "# F\n\nRule.\n")
        approval = commit(self.repo, "adopt")
        write(self.repo, "docs/forge/specs/f.md", "# F\n\nRule, weakened.\n")
        commit(self.repo)
        result = temper_tamper.scan(self.repo, approval, approval=approval)
        self.assertEqual(kinds(result), ["spec-edit"])
        self.assertEqual(result["flags"][0]["path"], "docs/forge/specs/f.md")
        # changing docs_root after approval does not move the watched directory
        write(self.repo, "temper.toml", 'docs_root = "elsewhere"\n')
        commit(self.repo)
        self.assertEqual(kinds(temper_tamper.scan(self.repo, approval, approval=approval)), ["spec-edit"])
        # an explicit docs_root wins; the old signature still defaults to docs/temper without a temper.toml
        self.assertEqual(temper_tamper.scan(self.repo, approval, approval=approval, docs_root="docs/temper")["flags"], [])
        self.assertEqual(temper_tamper.docs_root_at(self.repo, self.base), "docs/temper")

    def test_amendment_exempts_only_the_version_recorded(self):
        import temper_record
        run = temper_record.new_run("t", cwd=self.repo, harness="codex")
        write(self.repo, "docs/temper/specs/s.md", "# S\n\nRule one, amended.\n")
        ev = temper_record.append_event(run, {"ev": "spec.change", "path": "docs/temper/specs/s.md"}, cwd=self.repo)
        self.assertRegex(ev["blob"], r"^[0-9a-f]{40}$")
        commit(self.repo)
        amend = temper_tamper.load_amendments(run, self.repo)
        result = temper_tamper.scan(self.repo, self.base, approval=self.base, amendments=amend)
        self.assertEqual(result["flags"], [])
        self.assertEqual([c["kind"] for c in result["spec_changes"]], ["spec-edit"])
        write(self.repo, "docs/temper/specs/s.md", "# S\n\nRule one, amended, then weakened.\n")
        commit(self.repo)
        result = temper_tamper.scan(self.repo, self.base, approval=self.base, amendments=amend)
        self.assertEqual(kinds(result), ["spec-edit"])
        self.assertIn("after its recorded amendment", result["flags"][0]["detail"])
        self.assertEqual(result["spec_changes"], [])
        # a later amendment of the new version covers it again
        temper_record.append_event(run, {"ev": "spec.change", "path": "docs/temper/specs/s.md"}, cwd=self.repo)
        amend = temper_tamper.load_amendments(run, self.repo)
        self.assertEqual(temper_tamper.scan(self.repo, self.base, approval=self.base, amendments=amend)["flags"], [])

    def test_unreadable_live_log_lines_warn_with_the_fix(self):
        import io
        import temper_record
        from contextlib import redirect_stderr
        run = temper_record.new_run("t", cwd=self.repo, harness="codex")
        temper_record.append_event(run, {"ev": "spec.change", "path": "docs/temper/specs/s.md"}, cwd=self.repo)
        with open(temper_record.live_path(run, self.repo), "a", encoding="utf-8") as fh:
            fh.write("{not json\n")
        err = io.StringIO()
        with redirect_stderr(err):
            events = temper_tamper.load_amendments(run, self.repo)
        self.assertEqual(len(events), 1)
        self.assertIn("1 unreadable line", err.getvalue())
        self.assertIn("restore it from a backup", err.getvalue())


if __name__ == "__main__":
    unittest.main()
