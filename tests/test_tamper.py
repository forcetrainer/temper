import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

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
        run = temper_record.new_run("t", cwd=self.repo)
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
        # a module-level table belongs to no single test: shared test code (BU1.7)
        self.edit("tests/test_x.py", "EXPECTED = [1, 2,\n            3]", "EXPECTED = [1, 2,\n            4]")
        self.assertEqual(kinds(self.scan()), ["shared-test-code"])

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
        self.edit("tests/test_x.py", "admin = 5", "admin = 1")  # "admin" holds "min" but isn't a threshold
        self.assertEqual(kinds(self.scan()), ["shared-test-code"])
        self.edit("tests/test_x.py", "MIN_SCORE = 5", "MIN_SCORE = 1")
        self.assertEqual(kinds(self.scan()), ["loosened-threshold", "shared-test-code"])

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
        self.assertIn("edited-assertion", kinds(self.scan()))  # --text reads NUL-containing files as text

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
        run = temper_record.new_run("t", cwd=self.repo)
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
        run = temper_record.new_run("t", cwd=self.repo)
        temper_record.append_event(run, {"ev": "spec.change", "path": "docs/temper/specs/s.md"}, cwd=self.repo)
        with open(temper_record.live_path(run, self.repo), "a", encoding="utf-8") as fh:
            fh.write("{not json\n")
        err = io.StringIO()
        with redirect_stderr(err):
            events = temper_tamper.load_amendments(run, self.repo)
        self.assertEqual(len(events), 1)
        self.assertIn("1 unreadable line", err.getvalue())
        self.assertIn("restore it from a backup", err.getvalue())


DECL_OLD = (
    "import unittest\n\n\n"
    "def helper():\n    return 1\n\n\n"
    "class T(unittest.TestCase):\n"
    "    def setUp(self):\n        self.v = 1\n\n"
    "    def test_a(self):\n"
    "        self.assertEqual(add(1, 2), 3)\n"
    "        self.assertTrue(ok())\n"
    "        self.assertGreaterEqual(score(), 0.9)\n\n"
    "    def test_b(self):\n        self.assertEqual(sub(3, 1), 2)\n\n\n"
    "class U(unittest.TestCase):\n    def test_basic(self):\n        self.assertEqual(one(), 1)\n\n\n"
    "class V(unittest.TestCase):\n    def test_basic(self):\n        self.assertEqual(two(), 2)\n"
)
TEST_A = ("    def test_a(self):\n        self.assertEqual(add(1, 2), 3)\n        self.assertTrue(ok())\n"
          "        self.assertGreaterEqual(score(), 0.9)\n\n")
JS_TITLE = "it(\"returns a, b\", () => {\n  expect(pair()).toEqual(['a', 'b']);\n});\n"
RS_OLD = "#[test]\nfn adds() {\n    assert_eq!(add(1, 2), 3);\n}\n"
X = "tests/test_x.py"
PW_OLD = (
    "import { test, expect } from '@playwright/test';\n\n"
    "test.beforeEach(async ({ page }) => {\n  await makeUser({ admin: true });\n});\n\n"
    "test.describe('users', () => {\n  test.use({ locale: 'en' });\n\n"
    "  test('lists', async ({ page }) => {\n    await expect(page.locator('li')).toHaveCount(2);\n  });\n});\n"
)


def tc(delete=(), rewrite=()):
    return {"delete": list(delete), "rewrite": list(rewrite)}


class DeclaredTestChangesTests(unittest.TestCase):
    """RV8 / BU1.7: deleted or rewritten tests flag only outside the Test changes that apply."""

    def setUp(self):
        self.cm = temp_git_repo()
        self.repo = self.cm.__enter__()
        self.addCleanup(self.cm.__exit__, None, None, None)
        write(self.repo, X, DECL_OLD)
        write(self.repo, "tests/helpers.py", "def make():\n    return 1\n")
        write(self.repo, "web/a.test.js", JS_TITLE)
        write(self.repo, "tests/a.rs", RS_OLD)
        write(self.repo, "pytest.ini", "[pytest]\naddopts = -q\n")
        write(self.repo, "docs/temper/plans/p.md", PLAN_OLD)
        write(self.repo, "docs/temper/specs/s.md", "# S\n\nRule one.\n")
        self.base = commit(self.repo, "base")

    def edit(self, rel, old, new):
        with open(os.path.join(self.repo, rel), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn(old, text)
        write(self.repo, rel, text.replace(old, new))
        commit(self.repo)

    def reset(self):
        _git(self.repo, "reset", "-q", "--hard", self.base)

    def scan(self, **kw):
        return temper_tamper.scan(self.repo, self.base, "HEAD", **kw)

    # --- declared deletions --------------------------------------------------

    def test_a_declared_deletion_is_not_flagged_and_an_undeclared_one_is_one_flag(self):
        self.edit(X, TEST_A, "")
        self.assertEqual(self.scan(test_changes=tc(delete=[X + "::test_a"]))["flags"], [])
        flags = self.scan()["flags"]
        self.assertEqual([(f["kind"], f["test"]) for f in flags], [("deleted-test", "test_a")])

    def test_a_rewrite_entry_does_not_cover_a_deletion(self):
        self.edit(X, TEST_A, "")
        self.assertEqual(kinds(self.scan(test_changes=tc(rewrite=[X + "::test_a"]))), ["deleted-test"])

    def test_a_deleted_file_is_covered_by_a_bare_file_entry(self):
        os.remove(os.path.join(self.repo, X))
        commit(self.repo)
        self.assertEqual(self.scan(test_changes=tc(delete=[X]))["flags"], [])
        self.assertEqual([(f["kind"], f["test"]) for f in self.scan()["flags"]], [("deleted-test", None)])
        self.assertEqual(kinds(self.scan(test_changes=tc(delete=[X + "::test_a"]))), ["deleted-test"])

    # --- declared rewrites ---------------------------------------------------

    def test_a_declared_rewrite_covers_only_its_test(self):
        self.edit(X, "add(1, 2), 3)", "add(1, 2), 4)")
        self.assertEqual(self.scan(test_changes=tc(rewrite=[X + "::test_a"]))["flags"], [])
        self.reset()
        self.edit(X, "sub(3, 1), 2)", "sub(3, 1), 5)")
        flags = self.scan(test_changes=tc(rewrite=[X + "::test_a"]))["flags"]
        self.assertEqual([(f["kind"], f["test"]) for f in flags], [("edited-assertion", "test_b")])

    def test_a_rewrite_never_covers_a_skip_or_a_loosened_threshold(self):
        declared = tc(rewrite=[X + "::test_a"])
        self.edit(X, "    def test_a(self):", "    @unittest.skip('later')\n    def test_a(self):")
        flags = self.scan(test_changes=declared)["flags"]
        self.assertEqual([(f["kind"], f["test"]) for f in flags], [("skipped-test", "test_a")])
        self.reset()
        self.edit(X, "score(), 0.9)", "score(), 0.5)")
        self.assertEqual(kinds(self.scan(test_changes=declared)), ["loosened-threshold"])

    def test_a_class_entry_under_rewrite_covers_its_tests(self):
        self.edit(X, "add(1, 2), 3)", "add(1, 2), 4)")
        self.assertEqual(self.scan(test_changes=tc(rewrite=[X + "::T"]))["flags"], [])
        self.assertEqual(kinds(self.scan(test_changes=tc(rewrite=[X + "::U"]))), ["edited-assertion"])

    # --- shared test code ----------------------------------------------------

    def test_changed_shared_code_is_flagged_whatever_is_declared(self):
        every = tc(rewrite=[X + "::" + n for n in ("test_a", "test_b", "test_basic", "T", "U", "V")]
                   + ["tests/helpers.py::make"])
        for rel, old, new in ((X, "    return 1\n", "    return 2\n"),
                              (X, "self.v = 1", "self.v = 2"),
                              ("tests/helpers.py", "return 1", "return 2")):
            with self.subTest(rel=rel, old=old):
                self.edit(rel, old, new)
                flags = self.scan(test_changes=every)["flags"]
                self.assertEqual([(f["kind"], f["path"], f["test"]) for f in flags],
                                 [("shared-test-code", rel, None)])
                self.reset()

    def test_added_helpers_imports_and_test_files_are_not_flagged(self):
        self.edit(X, "import unittest\n", "import os\nimport unittest\n\n\ndef other():\n    return os.sep\n")
        write(self.repo, "tests/helpers.py", "import os\n\n\ndef make():\n    return 1\n\n\ndef more():\n    return 2\n")
        write(self.repo, "tests/test_new.py", "X = 1\n\n\ndef test_new():\n    assert X == 1\n")
        commit(self.repo)
        self.assertEqual(self.scan(), {"flags": [], "spec_changes": []})

    def test_a_class_deleted_whole_under_delete_covers_its_set_up(self):
        start = DECL_OLD.index("class T(")
        end = DECL_OLD.index("class U(")
        self.edit(X, DECL_OLD[start:end], "")
        self.assertEqual(self.scan(test_changes=tc(delete=[X + "::T"]))["flags"], [])
        k = kinds(self.scan(test_changes=tc(rewrite=[X + "::T"])))
        self.assertIn("shared-test-code", k)  # setUp: a rewrite entry doesn't cover it
        self.assertEqual(k.count("deleted-test"), 2)
        k = kinds(self.scan(test_changes=tc(delete=[X + "::test_a", X + "::test_b"])))
        self.assertIn("shared-test-code", k)  # each test declared, but not the class
        self.assertNotIn("deleted-test", k)

    # --- name matching -------------------------------------------------------

    def test_a_name_covers_same_named_methods_in_two_classes(self):
        self.edit(X, "one(), 1)", "one(), 3)")
        self.edit(X, "two(), 2)", "two(), 3)")
        self.assertEqual(self.scan(test_changes=tc(rewrite=[X + "::test_basic"]))["flags"], [])
        self.assertEqual(kinds(self.scan()), ["edited-assertion", "edited-assertion"])
        self.assertEqual(kinds(self.scan(test_changes=tc(rewrite=[X + "::U"]))), ["edited-assertion"])

    def test_a_javascript_test_is_matched_by_its_title(self):
        self.edit("web/a.test.js", "['a', 'b']", "['a', 'c']")
        self.assertEqual(self.scan(test_changes=tc(rewrite=["web/a.test.js::returns a, b"]))["flags"], [])
        flags = self.scan(test_changes=tc(rewrite=["web/a.test.js::returns a"]))["flags"]
        self.assertEqual([(f["kind"], f["test"]) for f in flags], [("edited-assertion", "returns a, b")])

    def test_a_go_test_is_matched_by_its_name(self):
        go = "package x\n\nfunc helper() int { return 1 }\n\nfunc TestAdd(t *testing.T) {\n\tif add(1, 2) != 3 {\n\t\tt.Errorf(\"bad\")\n\t}\n}\n"
        write(self.repo, "pkg/x_test.go", go)
        self.base = commit(self.repo)
        self.edit("pkg/x_test.go", "t.Errorf(\"bad\")", "t.Errorf(\"wrong\")")
        self.assertEqual(self.scan(test_changes=tc(rewrite=["pkg/x_test.go::TestAdd"]))["flags"], [])
        self.assertEqual(kinds(self.scan()), ["edited-assertion"])
        self.edit("pkg/x_test.go", "return 1", "return 2")
        self.assertEqual(kinds(self.scan(test_changes=tc(rewrite=["pkg/x_test.go::TestAdd"]))), ["shared-test-code"])

    def test_any_entry_covers_a_file_whose_tests_cant_be_named(self):
        self.edit("tests/a.rs", "3);", "4);")
        self.assertEqual(kinds(self.scan()), ["edited-assertion"])
        self.assertEqual(self.scan(test_changes=tc(rewrite=["tests/a.rs::anything"]))["flags"], [])
        self.reset()
        os.remove(os.path.join(self.repo, "tests/a.rs"))
        commit(self.repo)
        self.assertEqual(kinds(self.scan()), ["deleted-test"])
        self.assertEqual(self.scan(test_changes=tc(delete=["tests/a.rs::adds"]))["flags"], [])

    # --- counts --------------------------------------------------------------

    def test_counts_of_deleted_and_rewritten_tests(self):
        text = DECL_OLD.replace(TEST_A, "").replace("    def test_b(self):\n        self.assertEqual(sub(3, 1), 2)\n", "")
        text = text.replace("    def test_basic(self):\n        self.assertEqual(one(), 1)\n", "    pass\n")
        write(self.repo, X, text.replace("two(), 2)", "two(), 3)"))
        commit(self.repo)
        declared = tc(delete=[X + "::test_a", X + "::test_b"], rewrite=[X + "::V"])
        result = self.scan(test_changes=declared, with_counts=True)
        self.assertEqual(result["counts"], {"deleted": 3, "rewritten": 1, "declared": 3, "undeclared": 1})
        self.assertEqual([(f["kind"], f["test"]) for f in result["flags"]], [("deleted-test", "test_basic")])
        self.assertNotIn("counts", self.scan(test_changes=declared))

    def test_a_deleted_file_counts_its_tests(self):
        os.remove(os.path.join(self.repo, X))
        commit(self.repo)
        counts = self.scan(test_changes=tc(delete=[X]), with_counts=True)["counts"]
        self.assertEqual(counts, {"deleted": 4, "rewritten": 0, "declared": 4, "undeclared": 0})

    # --- review round 1 ------------------------------------------------------

    def base_with(self, rel, text):
        write(self.repo, rel, text)
        self.base = commit(self.repo)

    def test_js_hooks_and_describe_blocks_are_shared_code_not_tests(self):
        rel = "web/p.spec.ts"
        self.base_with(rel, PW_OLD)
        self.edit(rel, "admin: true", "admin: false")
        self.assertEqual(kinds(self.scan()), ["shared-test-code"])
        self.assertEqual(kinds(self.scan(test_changes=tc(rewrite=[rel + "::lists", rel + "::users"]))),
                         ["shared-test-code"])
        self.reset()
        self.edit(rel, "locale: 'en'", "locale: 'fr'")
        self.assertEqual(kinds(self.scan(test_changes=tc(rewrite=[rel + "::users"]))), ["shared-test-code"])
        self.reset()
        self.edit(rel, "toHaveCount(2)", "toHaveCount(3)")
        flags = self.scan()["flags"]
        self.assertEqual([(f["kind"], f["test"]) for f in flags], [("edited-assertion", "lists")])
        self.assertEqual(self.scan(test_changes=tc(rewrite=[rel + "::lists"]))["flags"], [])
        self.assertEqual(self.scan(test_changes=tc(rewrite=[rel + "::users"]))["flags"], [])

    def test_unbalanced_brackets_in_literals_and_comments_dont_hide_later_code(self):
        helper = "\nfunction helper() {\n  return 1;\n}\n"
        for name, body in (("regex", "  expect(s).toMatch(/[(]/);\n"),
                           ("template", "  const s = `a (\n  b`;\n  expect(s).toBe('x');\n"),
                           ("comment", "  /* note (\n  */\n  expect(1).toBe(1);\n")):
            with self.subTest(name):
                rel = "web/%s.test.js" % name
                self.base_with(rel, "it('t', () => {\n" + body + "});\n" + helper)
                self.edit(rel, "return 1;", "return 2;")
                self.assertEqual(kinds(self.scan(test_changes=tc(rewrite=[rel + "::t"]))), ["shared-test-code"])

    def test_a_block_that_never_closes_ends_before_the_next_outer_line(self):
        lines = ["it('x', () => {", "  a(", "function h() {", "  return 1;", "}"]
        self.assertEqual(temper_tamper._brace_end(lines, temper_tamper._line_deltas(lines, "js"), 1), 2)

    def test_a_continuation_line_of_a_multi_line_assertion_is_an_assertion_edit(self):
        rel = "tests/test_m.py"
        self.base_with(rel, "import unittest\n\n\nclass M(unittest.TestCase):\n    def test_m(self):\n"
                            "        self.assertEqual(\n            build(),\n            {\"a\": 1},\n        )\n")
        self.edit(rel, '{"a": 1}', '{"a": 2}')
        flags = self.scan()["flags"]
        self.assertEqual([(f["kind"], f["test"]) for f in flags], [("edited-assertion", "test_m")])
        self.assertEqual(self.scan(test_changes=tc(rewrite=[rel + "::test_m"]))["flags"], [])

    def test_a_loosened_bound_on_a_continuation_line_is_a_loosened_threshold(self):
        rel = "tests/test_l.py"
        head = "import unittest\n\n\nclass L(unittest.TestCase):\n    def test_a(self):\n"
        declared = tc(rewrite=[rel + "::test_a"])
        self.base_with(rel, head + "        self.assertGreaterEqual(\n            score(),\n            0.9,\n        )\n")
        self.edit(rel, "0.9,", "0.5,")
        self.assertEqual([(f["kind"], f["test"]) for f in self.scan(test_changes=declared)["flags"]],
                         [("loosened-threshold", "test_a")])
        rel = "tests/test_t.py"
        declared = tc(rewrite=[rel + "::test_a"])
        self.base_with(rel, head + "        self.assertLess(elapsed(),\n                        2.0)\n")
        self.edit(rel, "2.0)", "9.0)")
        self.assertEqual(kinds(self.scan(test_changes=declared)), ["loosened-threshold"])
        self.reset()
        self.edit(rel, "2.0)", "1.0)")
        self.assertEqual(kinds(self.scan()), ["edited-assertion"])  # tightened: an ordinary rewrite
        self.assertEqual(self.scan(test_changes=declared)["flags"], [])

    def test_a_comparator_nested_in_an_assertion_does_not_govern_its_numbers(self):
        for rel, text, old, new in (
                ("web/throw.test.js", "it('t', () => {\n  expect(() => {\n    if (a < b) go(1);\n    setup(2);\n"
                                      "  }).toThrow();\n});\n", "setup(2)", "setup(7)"),
                ("web/loop.test.js", "it('t', () => {\n  expect(() => {\n    for (let i = 0; i < 3; i++) go(i);\n"
                                     "  }).not.toThrow();\n});\n", "i < 3", "i < 5"),
                ("tests/test_c.py", "import unittest\n\n\nclass C(unittest.TestCase):\n    def test_c(self):\n"
                                    "        self.assertEqual(\n            [x for x in xs if x > 3],\n"
                                    "            [4, 5],\n        )\n", "[4, 5]", "[4, 2]")):
            with self.subTest(rel):
                name = "test_c" if rel.endswith(".py") else "t"
                self.base_with(rel, text)
                self.edit(rel, old, new)
                self.assertEqual(kinds(self.scan()), ["edited-assertion"])
                self.assertEqual(self.scan(test_changes=tc(rewrite=[rel + "::" + name]))["flags"], [])

    def test_a_loosened_bound_that_moves_to_another_line_is_a_loosened_threshold(self):
        rel = "tests/test_mv.py"
        head = "import unittest\n\n\nclass M(unittest.TestCase):\n    def test_a(self):\n"
        self.base_with(rel, head + "        self.assertGreaterEqual(\n            score(),\n            0.9,\n        )\n")
        self.edit(rel, "score(),\n            0.9,\n", "score(), 0.1,\n")
        self.assertEqual(kinds(self.scan(test_changes=tc(rewrite=[rel + "::test_a"]))), ["loosened-threshold"])
        self.reset()
        self.edit(rel, "score(),\n            0.9,\n", "score(), 0.95,\n")  # tightened
        self.assertEqual(self.scan(test_changes=tc(rewrite=[rel + "::test_a"]))["flags"], [])

    def test_a_backslash_continued_assertion_is_one_assertion(self):
        rel = "tests/test_bs.py"
        self.base_with(rel, "def test_a():\n    assert score() >= \\\n        0.9\n")
        self.edit(rel, "        0.9\n", "        0.1\n")
        self.assertEqual(kinds(self.scan(test_changes=tc(rewrite=[rel + "::test_a"]))), ["loosened-threshold"])
        self.reset()
        self.edit(rel, "        0.9\n", "        0.95\n")
        self.assertEqual(kinds(self.scan()), ["edited-assertion"])
        self.assertEqual(self.scan(test_changes=tc(rewrite=[rel + "::test_a"]))["flags"], [])

    def test_a_loosened_bound_whose_comparator_sits_in_brackets_is_a_loosened_threshold(self):
        py = "import unittest\n\n\nclass B(unittest.TestCase):\n    def test_a(self):\n"
        for rel, text, old in (
                ("tests/test_x.py", "def test_a():\n    assert (\n        score()\n        >= 0.9\n    )\n",
                 ">= 0.9"),
                ("tests/test_y.py", py + "        self.assertTrue(\n            score() >=\n            0.9)\n",
                 "0.9)"),
                ("web/b.test.js", "it('test_a', () => {\n  expect(score() >=\n    0.9).toBe(true);\n});\n",
                 "0.9)")):
            with self.subTest(rel):
                declared = tc(rewrite=[rel + "::test_a"])
                self.base_with(rel, text)
                self.edit(rel, old, old.replace("0.9", "0.1"))
                self.assertEqual([(f["kind"], f["test"]) for f in self.scan(test_changes=declared)["flags"]],
                                 [("loosened-threshold", "test_a")])
                self.reset()
                self.edit(rel, old, old.replace("0.9", "0.95"))  # tightened
                self.assertEqual(self.scan(test_changes=declared)["flags"], [])

    def test_an_upper_bound_in_brackets_loosens_upward(self):
        rel = "tests/test_u.py"
        declared = tc(rewrite=[rel + "::test_a"])
        self.base_with(rel, "def test_a():\n    assert (\n        elapsed()\n        < 2.0\n    )\n")
        self.edit(rel, "< 2.0", "< 9.0")
        self.assertEqual(kinds(self.scan(test_changes=declared)), ["loosened-threshold"])
        self.reset()
        self.edit(rel, "< 2.0", "< 1.0")
        self.assertEqual(self.scan(test_changes=declared)["flags"], [])

    def test_a_bound_before_a_word_operator_is_a_loosened_threshold(self):
        for rel, text, old in (
                ("tests/test_w1.py", "def test_a():\n    assert x() >= 0.9 and y() == 1\n", ">= 0.9 and"),
                ("tests/test_w2.py", "def test_a():\n    assert (\n        x() >= 0.9 or y()\n    )\n", ">= 0.9 or"),
                ("tests/test_w3.py", "def test_a():\n    assert x() >= 0.9 if ok else True\n", ">= 0.9 if")):
            with self.subTest(rel):
                self.base_with(rel, text)
                self.edit(rel, old, old.replace("0.9", "0.1"))
                self.assertEqual(kinds(self.scan(test_changes=tc(rewrite=[rel + "::test_a"]))),
                                 ["loosened-threshold"])

    def test_a_negated_or_reversed_bound_flags_any_change(self):
        py = "import unittest\n\n\nclass N(unittest.TestCase):\n    def test_a(self):\n"
        for rel, body in (("tests/test_n1.py", "        self.assertFalse(\n            score() < 0.9)\n"),
                          ("tests/test_n2.py", "        self.assertTrue(\n            not score() <= 0.9)\n"),
                          ("tests/test_n3.py", "        self.assertTrue(\n            0.9 <= score())\n"),
                          ("tests/test_n4.py", "        self.assertTrue(0.9 <= score())\n")):
            for new in ("0.1", "0.95"):  # either direction: the direction is unclear
                with self.subTest(rel, new=new):
                    self.base_with(rel, py + body)
                    self.edit(rel, "0.9", new)
                    flags = self.scan(test_changes=tc(rewrite=[rel + "::test_a"]))["flags"]
                    self.assertEqual([(f["kind"], f["test"]) for f in flags], [("loosened-threshold", "test_a")])
                    if body.count("\n") > 1:  # judged as a whole assertion
                        self.assertIn("direction unclear", flags[0]["detail"])

    def test_a_go_failure_guard_is_an_assertion_whose_bound_change_flags(self):
        head = "package x\n\nimport \"testing\"\n\nfunc TestA(t *testing.T) {\n"
        for rel, guard in (("pkg/g1_test.go", "\tif got := score(); got < 0.9 {\n"),
                           ("pkg/g2_test.go", "\tif got := score(); got <\n\t\t0.9 {\n")):
            for call in ("t.Fatalf(\"low: %v\", got)", "t.Errorf(\"low\")", "t.Error(\"low\")"):
                with self.subTest(rel, call=call):
                    self.base_with(rel, head + guard + "\t\t" + call + "\n\t}\n}\n")
                    self.edit(rel, "0.9", "0.1")
                    flags = self.scan(test_changes=tc(rewrite=[rel + "::TestA"]))["flags"]
                    self.assertEqual([(f["kind"], f["test"]) for f in flags], [("loosened-threshold", "TestA")])

    def test_a_go_if_that_does_not_fail_the_test_is_not_an_assertion(self):
        rel = "pkg/h_test.go"
        self.base_with(rel, "package x\n\nfunc TestA(t *testing.T) {\n\tif n < 3 {\n\t\tn = 3\n\t}\n"
                            "\tassert.Equal(t, 1, n)\n}\n")
        self.edit(rel, "n < 3", "n < 5")
        self.assertEqual(self.scan()["flags"], [])

    def test_an_arrow_in_a_multi_line_assertion_is_not_a_comparator(self):
        rel = "web/arrow.test.js"
        self.base_with(rel, "it('doubles', () => {\n  expect(\n    [1, 2].map((x) => x * 2),\n"
                            "  ).toEqual([2, 4]);\n});\n")
        self.edit(rel, "x * 2", "x * 1")
        self.assertEqual(kinds(self.scan()), ["edited-assertion"])
        self.assertEqual(self.scan(test_changes=tc(rewrite=[rel + "::doubles"]))["flags"], [])

    def test_a_regex_literal_bracket_does_not_stretch_a_test_over_later_helpers(self):
        rel = "web/re.test.js"
        # Without regex-literal lexing, `/\(/` opens a bracket that `/\)/` closes much
        # later, so the test would swallow helper() and the indentation fallback never runs.
        self.base_with(rel, "it('t', () => {\n  expect(/\\(/.test(s)).toBe(true);\n});\n\n"
                            "function helper() {\n  return 1;\n}\n\nconst CLOSE = /\\)/;\n")
        self.edit(rel, "return 1;", "return 2;")
        self.assertEqual(kinds(self.scan(test_changes=tc(rewrite=[rel + "::t"]))), ["shared-test-code"])

    def test_go_suite_methods_are_named(self):
        rel = "pkg/s_test.go"
        self.base_with(rel, "package x\n\ntype Suite struct{ suite.Suite }\n\n"
                            "func (s *Suite) TestAdd() {\n\tassert.Equal(s.T(), 3, add(1, 2))\n}\n")
        self.edit(rel, "3, add", "4, add")
        self.assertEqual([(f["kind"], f["test"]) for f in self.scan()["flags"]], [("edited-assertion", "TestAdd")])
        self.assertEqual(self.scan(test_changes=tc(rewrite=[rel + "::TestAdd"]))["flags"], [])
        self.assertEqual(self.scan(test_changes=tc(rewrite=[rel + "::Suite"]))["flags"], [])

    def test_support_and_fixture_files_the_scan_cant_name_are_shared_code(self):
        for rel, text, old, new in (("tests/fixtures/expected.json", '{\n  "total": 5\n}\n', '"total": 5', '"total": 6'),
                                    ("spec/support/h.rb", "def make\n  1\nend\n", "  1\n", "  2\n")):
            with self.subTest(rel):
                self.base_with(rel, text)
                self.edit(rel, old, new)
                self.assertEqual(kinds(self.scan(test_changes=tc(rewrite=[rel + "::make"]))), ["shared-test-code"])

    def test_an_unnamed_js_test_is_covered_by_any_entry_for_its_file(self):
        rel = "web/v.test.js"
        self.base_with(rel, "const title = 'dyn';\nit(title, () => {\n  expect(f()).toBe(1);\n});\n")
        self.edit(rel, "toBe(1)", "toBe(2)")
        self.assertEqual([(f["kind"], f["test"]) for f in self.scan()["flags"]], [("edited-assertion", None)])
        self.assertEqual(self.scan(test_changes=tc(rewrite=[rel + "::anything"]))["flags"], [])

    def test_deleting_one_of_two_same_named_tests_is_one_flag(self):
        rel = "web/d.test.js"
        first = "it('same', () => {\n  expect(a()).toBe(1);\n});\n"
        second = "it('same', () => {\n  expect(b()).toBe(2);\n});\n"
        self.base_with(rel, first + second)
        for gone in (first, second):
            with self.subTest(gone=gone):
                self.edit(rel, gone, "")
                self.assertEqual([(f["kind"], f["test"]) for f in self.scan()["flags"]], [("deleted-test", "same")])
                self.assertEqual(self.scan(test_changes=tc(delete=[rel + "::same"]))["flags"], [])
                self.reset()

    # --- flag identity -------------------------------------------------------

    def test_flags_carry_a_test_name_and_a_stable_id(self):
        self.edit(X, "add(1, 2), 3)", "add(1, 2), 4)")
        flag = self.scan()["flags"][0]
        self.assertEqual((flag["kind"], flag["path"], flag["test"], flag["groups"]),
                         ("edited-assertion", X, "test_a", ["T"]))
        self.assertEqual(sorted(flag), ["detail", "groups", "kind", "path", "test"])
        self.assertEqual(self.scan()["flags"], [flag])  # a second scan raises the same flag

    # --- no --allow ----------------------------------------------------------

    def test_allow_no_longer_exists(self):
        import inspect
        self.assertNotIn("allow", inspect.signature(temper_tamper.scan).parameters)
        import temper_run
        self.assertNotIn("allow", inspect.signature(temper_run.tamper_check).parameters)
        run_script = os.path.join(ROOT, "scripts", "temper_run.py")
        proc = subprocess.run([sys.executable, run_script, "tamper", "r", "1", "--allow", X],
                              cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unrecognized arguments: --allow", proc.stderr)
        script = os.path.join(ROOT, "scripts", "temper_tamper.py")
        proc = subprocess.run([sys.executable, script, "scan", "--base", self.base, "--allow", X],
                              cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("unrecognized arguments: --allow", proc.stderr)

    # --- precise checks ------------------------------------------------------

    def test_precise_checks_flag_whatever_is_declared(self):
        every = tc(delete=[X, "tests/helpers.py", "pytest.ini", "docs/temper/specs/s.md"],
                   rewrite=[X + "::T", X + "::test_a", "docs/temper/plans/p.md::Task 1"])
        self.edit("docs/temper/specs/s.md", "Rule one.", "Rule one, weakened.")
        self.edit("docs/temper/plans/p.md", "tests.test_x", "tests.test_other")
        self.edit("pytest.ini", "-q", "-q --deselect tests/test_x.py::T::test_a")
        write(self.repo, ".gitattributes", "tests/* -diff\n")
        commit(self.repo)
        result = self.scan(approval=self.base, test_changes=every)
        self.assertEqual(kinds(result), ["diff-hidden", "edited-acceptance", "skipped-test", "spec-edit"])
        amend = [{"ev": "plan.amend", "path": "docs/temper/plans/p.md"},
                 {"ev": "spec.change", "path": "docs/temper/specs/s.md"}]
        result = self.scan(approval=self.base, amendments=amend, test_changes=every)
        self.assertEqual(kinds(result), ["diff-hidden", "skipped-test"])
        self.assertEqual(sorted(c["kind"] for c in result["spec_changes"]), ["edited-acceptance", "spec-edit"])


def plan_task(n, test_changes):
    return ("## Task %d: t%d\n\n- **Goal:** do it\n- **Spec:** [build#BU1]\n- **Files:** `a.py`\n- **Tests:** - t\n"
            "- **Test changes:**\n  - rewrite: %s\n- **Acceptance:**\n  ```\n  true\n  ```\n"
            "- **Tier:** standard (ok)\n- **Depends:** none\n\n" % (n, n, test_changes))


class CliTestChangesTests(unittest.TestCase):
    """`scan --run R [--task N]` reads Test changes from the plan pinned in the run record."""

    def setUp(self):
        self.cm = temp_git_repo()
        self.repo = self.cm.__enter__()
        self.addCleanup(self.cm.__exit__, None, None, None)
        write(self.repo, X, DECL_OLD)
        self.base = commit(self.repo, "base")
        self.edit_a_and_b()

    def edit_a_and_b(self):
        text = DECL_OLD.replace("add(1, 2), 3)", "add(1, 2), 4)").replace("sub(3, 1), 2)", "sub(3, 1), 5)")
        write(self.repo, X, text)
        commit(self.repo)

    def cli(self, *args):
        script = os.path.join(ROOT, "scripts", "temper_tamper.py")
        return subprocess.run([sys.executable, script, "scan", "--base", self.base, *args], cwd=self.repo,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def new_run(self):
        import temper_record
        run = temper_record.new_run("t", cwd=self.repo)
        temper_record.append_event(run, {"ev": "spec.change", "path": "docs/temper/specs/s.md"}, cwd=self.repo)
        return run

    def pin(self, run, text):
        import temper_record
        write(temper_record.run_dir(run, self.repo), "plan.md", text)

    def test_task_and_combined_test_changes_from_the_pinned_plan(self):
        run = self.new_run()
        self.pin(run, "# Plan\n\n" + plan_task(1, "`%s::test_a`" % X) + plan_task(2, "`%s::test_b`" % X))
        one = self.cli("--run", run, "--task", "1")
        self.assertEqual(one.returncode, 1, one.stderr)
        self.assertEqual([f["test"] for f in json.loads(one.stdout)["flags"]], ["test_b"])
        two = self.cli("--run", run, "--task", "2")
        self.assertEqual([f["test"] for f in json.loads(two.stdout)["flags"]], ["test_a"])
        combined = self.cli("--run", run)
        self.assertEqual(combined.returncode, 0, combined.stderr)
        self.assertEqual(json.loads(combined.stdout)["flags"], [])
        none = self.cli()
        self.assertEqual(sorted(f["test"] for f in json.loads(none.stdout)["flags"]), ["test_a", "test_b"])
        unknown = self.cli("--run", run, "--task", "9")
        self.assertEqual(unknown.returncode, 2)
        self.assertIn("no task 9", unknown.stderr)

    def test_a_run_without_a_pinned_plan(self):
        run = self.new_run()
        alone = self.cli("--run", run)
        self.assertEqual(alone.returncode, 1)
        self.assertIn("no pinned plan", alone.stderr)
        task = self.cli("--run", run, "--task", "1")
        self.assertEqual(task.returncode, 2)
        self.assertIn("temper_run.py init", task.stderr)



class FinalReviewFixTests(unittest.TestCase):
    """Final-review findings: full numeric literals, unclear threshold names, a flag's groups,
    module-level skips, JS titles, and scan time (RV8)."""

    def setUp(self):
        self.cm = temp_git_repo()
        self.repo = self.cm.__enter__()
        self.addCleanup(self.cm.__exit__, None, None, None)
        write(self.repo, "package.json", '{\n  "scripts": {\n    "test": "jest"\n  }\n}\n')
        self.base = commit(self.repo, "base")
        self.start = self.base

    def base_with(self, rel, text):
        write(self.repo, rel, text)
        self.base = commit(self.repo)

    def edit(self, rel, old, new):
        with open(os.path.join(self.repo, rel), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn(old, text)
        write(self.repo, rel, text.replace(old, new))
        commit(self.repo)

    def reset(self):
        _git(self.repo, "reset", "-q", "--hard", self.start)
        self.base = self.start

    def scan(self, **kw):
        return temper_tamper.scan(self.repo, self.base, "HEAD", **kw)

    def rewritten(self, body, old, new):
        """Flags for a rewrite-declared edit of test_a's body."""
        rel = "tests/test_n.py"
        self.base_with(rel, "import pytest\n\n\ndef test_a():\n" + body)
        self.edit(rel, old, new)
        flags = self.scan(test_changes=tc(rewrite=[rel + "::test_a"]))["flags"]
        self.reset()
        return [f["kind"] for f in flags]

    def test_exponent_and_leading_dot_numbers_are_read_whole(self):
        for body, old, new in (
                ("    assert x == pytest.approx(1.0, rel=1e-6)\n", "rel=1e-6", "rel=1e-2"),
                ("    assertAlmostEqual(a, b, delta=1e-6)\n", "delta=1e-6", "delta=1e-2"),
                ("    assert abs(x - 1) < 1e-6\n", "< 1e-6", "< 1e-2"),
                ("    assert score() >= 0.9\n", ">= 0.9", ">= .5"),
                ("    assert n < 1_000\n", "1_000", "2_000"),
                ("    assert n < 0x10\n", "0x10", "0x20")):  # can't be read as a value: unclear
            with self.subTest(new=new):
                self.assertEqual(self.rewritten(body, old, new), ["loosened-threshold"])
        for body, old, new in (
                ("    assert x == pytest.approx(1.0, rel=1e-6)\n", "rel=1e-6", "rel=1e-8"),  # tighter
                ("    assert abs(x - 1) < 1e-6\n", "< 1e-6", "< 0.000001"),  # the same value
                ("    assert score() >= .5\n", ">= .5", ">= 0.9")):
            with self.subTest(new=new):
                self.assertEqual(self.rewritten(body, old, new), [])

    def test_a_threshold_name_with_no_direction_hint_flags_any_change(self):
        for name, old, new, want in (("threshold", "0.9", "0.5", ["loosened-threshold"]),
                                     ("threshold", "0.5", "0.9", ["loosened-threshold"]),
                                     ("limit", "5", "3", ["loosened-threshold"]),
                                     ("budget", "5", "7", ["loosened-threshold"]),
                                     ("min_score", "0.9", "0.95", []),
                                     ("min_score", "0.9", "0.5", ["loosened-threshold"]),
                                     ("timeout", "5", "3", []),
                                     ("max_threshold", "5", "3", [])):
            with self.subTest(name=name, new=new):
                body = "    %s = %s\n    assert score() >= %s\n" % (name, old, name)
                self.assertEqual(self.rewritten(body, "%s = %s" % (name, old), "%s = %s" % (name, new)), want)

    def ids(self, rel, base, old, new, **kw):
        self.base_with(rel, base)
        self.edit(rel, old, new)
        flags = self.scan(**kw)["flags"]
        self.reset()
        return flags

    def test_the_enclosing_class_or_describe_is_part_of_a_flag_identity(self):
        py = ("import unittest\n\n\nclass A(unittest.TestCase):\n    def setUp(self):\n        self.v = 1\n\n"
              "    def test_basic(self):\n        self.assertEqual(f(), 1)\n\n\n"
              "class B(unittest.TestCase):\n    def setUp(self):\n        self.v = 1\n\n"
              "    def test_basic(self):\n        self.assertEqual(f(), 1)\n")
        js = ("describe('a', () => {\n  it('x', () => {\n    expect(f()).toBe(1);\n  });\n});\n"
              "describe('b', () => {\n  it('x', () => {\n    expect(f()).toBe(1);\n  });\n});\n")
        rel = "tests/test_g.py"
        for what, groups, flags in (
                ("edited", [["A"], ["B"]], self.ids(rel, py, "f(), 1)", "f(), 2)")),
                ("deleted", [["A"], ["B"]],
                 self.ids(rel, py, "    def test_basic(self):\n        self.assertEqual(f(), 1)\n", "")),
                ("skipped", [["A"], ["B"]],
                 self.ids(rel, py, "    def test_basic", "    @unittest.skip('x')\n    def test_basic")),
                ("js", [["a"], ["b"]], self.ids("web/g.test.js", js, "toBe(1)", "toBe(2)")),
                ("shared", [[]], self.ids(rel, py, "self.v = 1", "self.v = 2"))):  # one per file
            with self.subTest(what=what):
                self.assertEqual([f["groups"] for f in flags], groups)

    def test_module_level_skip_markers_are_flagged(self):
        for line in ('pytestmark = pytest.mark.skip(reason="x")', "pytestmark = [pytest.mark.skipif(True, reason='x')]",
                     "pytestmark = pytest.mark.xfail", "test_a = unittest.skip('x')(test_a)",
                     "test_a = unittest.expectedFailure(test_a)"):
            with self.subTest(line=line):  # outside any test: the flag is the file's
                flags = self.ids("tests/test_m.py", "import pytest\n\n\ndef test_a():\n    assert f()\n",
                                 "import pytest\n", "import pytest\n" + line + "\n")
                self.assertEqual([(f["kind"], f["test"], f["groups"]) for f in flags], [("skipped-test", None, [])])

    def test_a_js_title_holding_class_or_def_is_named_by_its_title(self):
        title = "adds the active class to the tab"
        for line in ('it("%s", () => {' % title, "test('def x then func y', () => {"):
            with self.subTest(line=line):
                self.assertEqual(temper_tamper.test_names("a.test.js", line + "\n});\n"),
                                 {re.search(r"[\"'](.*?)[\"']", line).group(1)})
        self.assertEqual(temper_tamper.test_names("test_a.py", "class T:\n    def test_a(self):\n        pass\n"),
                         {"T", "test_a"})
        self.assertEqual(temper_tamper.test_names("a_test.go", "func (s *S) TestX(t *testing.T) {\n}\n"), {"S", "TestX"})
        flags = self.ids("web/t.test.js", 'it("%s", () => {\n  expect(tab()).toBe(1);\n});\n' % title,
                         "toBe(1)", "toBe(2)")
        self.assertEqual([(f["kind"], f["test"]) for f in flags], [("edited-assertion", title)])

    def test_reformatting_2000_assertions_scans_in_seconds(self):
        import time
        rel = "tests/test_p.py"
        old = "def test_many():\n" + "".join("    assert f(%d) == %d\n" % (i, i) for i in range(2000))
        self.base_with(rel, old)
        write(self.repo, rel, old.replace(" == ", "  ==  "))
        commit(self.repo)
        began = time.time()
        flags = self.scan(test_changes=tc(rewrite=[rel + "::test_many"]))["flags"]
        self.assertEqual(flags, [])
        self.assertLess(time.time() - began, 5)


class UnitIdentityTests(unittest.TestCase):
    """RV8.3: the loosened-threshold check judges a gone assertion against every new one of its
    shape in the same test, or the same block of shared code."""

    def setUp(self):
        self.cm = temp_git_repo()
        self.repo = self.cm.__enter__()
        self.addCleanup(self.cm.__exit__, None, None, None)
        write(self.repo, "README.md", "x\n")
        self.start = commit(self.repo, "start")

    def flags(self, rel, base, head, **kw):
        """Flags of base..head for one file, then back to the start."""
        write(self.repo, rel, base)
        base_sha = commit(self.repo)
        write(self.repo, rel, head)
        commit(self.repo)
        flags = temper_tamper.scan(self.repo, base_sha, "HEAD", **kw)["flags"]
        _git(self.repo, "reset", "-q", "--hard", self.start)
        return flags

    def ids(self, rel, base, head, **kw):
        return [(f["kind"], f["test"]) for f in self.flags(rel, base, head, **kw)]

    def test_a_decoy_assertion_does_not_hide_a_loosened_threshold(self):
        rel = "tests/test_d.py"
        declared = tc(rewrite=[rel + "::test_a"])
        base = "import unittest\n\n\nclass D(unittest.TestCase):\n    def test_a(self):\n" \
               "        t = run()\n        self.assertLess(t, 5)\n"
        head = base.replace("        self.assertLess(t, 5)\n",
                            "        self.assertLess(t, 1)\n        self.assertLess(t, 50)\n")
        self.assertEqual([f["kind"] for f in self.flags(rel, base, head, test_changes=declared)],
                         ["loosened-threshold"])
        multi = base.replace("self.assertLess(t, 5)\n", "self.assertLess(\n            t,\n            5)\n")
        decoy = multi.replace("        self.assertLess(\n", "        self.assertLess(\n            t,\n"
                                                           "            1)\n        self.assertLess(\n", 1)
        for head in (multi.replace("    5)", "    50)"), decoy.replace("    5)", "    50)")):
            with self.subTest(head=head):
                self.assertEqual([f["kind"] for f in self.flags(rel, multi, head, test_changes=declared)],
                                 ["loosened-threshold"])
        # a tightened bound with a tighter decoy is still an ordinary declared rewrite
        tight = base.replace("        self.assertLess(t, 5)\n",
                             "        self.assertLess(t, 1)\n        self.assertLess(t, 4)\n")
        self.assertEqual(self.flags(rel, base, tight, test_changes=declared), [])

    # --- review round 1 ------------------------------------------------------

    def test_2000_changed_bounds_of_one_shape_scan_in_seconds(self):
        import time
        rel = "tests/test_p.py"
        body = lambda add: "def test_many():\n" + "".join("    assert x < %d\n" % (10000 + 2 * i + add)
                                                          for i in range(2000))
        began = time.time()
        self.flags(rel, body(1), body(0), test_changes=tc(rewrite=[rel + "::test_many"]))
        self.assertLess(time.time() - began, 5)

    def test_a_repeat_of_the_old_assertion_does_not_hide_a_loosened_threshold(self):
        a = "def test_a():\n    t = run()\n    assertLess(t, 5)\n"
        other = "\n\ndef test_n():\n    t = run()\n    assertLess(t, 5)\n"
        multi = "def test_a():\n    assertLess(\n        t,\n        5)\n"
        rs = "#[test]\nfn a() {\n    assert!(t < 5);\n}\n"
        for what, rel, base, head in (
                ("in a new test", "tests/test_d.py", a, a.replace("5)", "50)") + other),
                ("last line of a multi-line one", "tests/test_d.py", multi,
                 multi.replace("5)", "50)") + "    assertLess(\n        u,\n        5)\n"),
                ("in shared code", "tests/helpers.py", "def check(t):\n    assertLess(t, 5)\n",
                 "def check(t):\n    assertLess(t, 50)\n\n\ndef more(t):\n    assertLess(t, 5)\n"),
                ("where tests can't be named", "tests/a.rs", rs,
                 rs.replace("< 5", "< 50") + "\n" + rs.replace("a()", "n()"))):
            with self.subTest(what):
                flags = self.flags(rel, base, head, test_changes=tc(rewrite=[rel + "::test_a"]))
                self.assertEqual([f["kind"] for f in flags], ["loosened-threshold"])
        # the strict assertion is still there, so nothing was loosened (RV8.3)
        for what, rel, base, head in (
                ("in the same test, after", "tests/test_d.py", a, a.replace("5)", "50)") + "    assertLess(t, 5)\n"),
                ("in the same test, before", "tests/test_d.py", a,
                 a.replace("    assertLess(t, 5)\n", "    assertLess(t, 5)\n    assertLess(t, 50)\n")),
                ("swapped places", "tests/test_d.py", a + "    assertLess(t, 9)\n",
                 a.replace("5)", "8)") + "    assertLess(t, 5)\n")):
            with self.subTest(what):
                self.assertEqual(self.flags(rel, base, head, test_changes=tc(rewrite=[rel + "::test_a"])), [])

    def test_moved_untouched_and_tightened_bounds_raise_no_threshold_flag(self):
        a = "def test_a():\n    assertLess(t, 5)\n    assertLess(t, 9)\n"
        b = "\n\ndef test_b():\n    assertLess(t, 50)\n"
        h = "\n\ndef helper(t):\n    assertLess(t, 70)\n"
        rs = "#[test]\nfn a() {\n    assert!(t < 5);\n}\n"
        every = lambda rel: tc(rewrite=[rel + "::test_a"])
        for what, rel, base, head in (
                ("a reorder", "tests/test_d.py", a, "def test_a():\n    assertLess(t, 9)\n    assertLess(t, 5)\n"),
                ("a moved test", "tests/test_d.py", a + b + h, b.lstrip() + "\n\n" + a + h),
                ("a new test with a higher bound", "tests/test_d.py", a, b.lstrip() + "\n\n" + a),
                ("a tighter second bound", "tests/test_d.py", a, a.replace("9)", "8)")),
                ("a new unnamed test", "tests/a.rs", rs, rs.replace("a()", "n()").replace("< 5", "< 50") + "\n" + rs)):
            with self.subTest(what):
                kinds_ = [f["kind"] for f in self.flags(rel, base, head, test_changes=every(rel))]
                self.assertNotIn("loosened-threshold", kinds_)

    def test_a_deleted_tests_bounds_are_not_judged(self):
        rel = "tests/test_o.py"
        kept = "def test_k():\n    assert f()\n"
        base = kept + "\n\ndef test_o():\n    assert t < 5\n"
        head = kept + "\n\ndef test_new():\n    assert t < 50\n"
        self.assertEqual(self.ids(rel, base, head), [("deleted-test", "test_o")])
        self.assertEqual(self.ids(rel, base, head, test_changes=tc(delete=[rel + "::test_o"])), [])


def _rev(repo, rev="HEAD"):
    return subprocess.run(["git", "rev-parse", rev], cwd=repo, stdout=subprocess.PIPE, text=True, check=True).stdout.strip()


PY, JS, GO, RS = "tests/test_v.py", "web/v.test.js", "pkg/v_test.go", "tests/v.rs"
A = "def test_a():\n    assert f() == 1\n"
JS_A = "it('a', () => {\n  expect(f(1, 2)).toBe(3);\n});\n"
GO_A = ("package p\n\nfunc TestA(t *testing.T) {\n\twant := 5\n\ttests := []struct {\n\t\tin, out int\n\t}{\n"
        "\t\t{1, 2},\n\t\t{2, 4},\n\t}\n\trun(t, want, tests)\n}\n")
RS_A = "#[test]\nfn a() {\n    assert!(t < 5);\n}\n"
JEST = ("module.exports = {\n  testPathIgnorePatterns: ['a'],\n  coverageThreshold: {\n    global: {\n"
        "      lines: 90,\n    },\n  },\n};\n")
PACKAGE = '{\n  "scripts": {\n    "test": "jest"\n  },\n  "jest": {\n    "testPathIgnorePatterns": ["a"]\n  }\n}\n'


class CompareVersionsTests(unittest.TestCase):
    """RV8.3: the old and the new version of a file are compared whole, test by test."""

    def found(self, rel, old, new, **declared):
        """[(kind, test)] for one file's change, old to new."""
        flags, tally = [], {"deleted": {}, "rewritten": {}}
        add = lambda kind, path, detail, test=None, count=1: flags.append((kind, test and test.name))
        if temper_tamper.CONFIG_RE.search(rel):
            temper_tamper.compare_config(rel, old, new, add)
        else:
            temper_tamper.compare_test_file(rel, old, new, temper_tamper.Declared(tc(**declared)), add, tally)
        self.counts = {kind: len(tests) for kind, tests in tally.items()}
        return flags

    def check(self, cases):
        for what, rel, old, new, want in cases:
            with self.subTest(what):
                self.assertNotEqual(old, new)
                self.assertEqual(self.found(rel, old, new), want)

    def test_a_repeat_of_an_old_line_elsewhere_hides_no_edit(self):
        helper = "def help():\n    x = 1\n    return x\n"
        self.check((
            ("a new test", PY, A, A.replace("1", "2") + "\n\ndef test_n():\n    assert f() == 1\n",
             [("edited-assertion", "test_a")]),
            ("a new helper", PY, helper, helper.replace("x = 1", "x = 2") + "\n\ndef more():\n    x = 1\n    return x\n",
             [("shared-test-code", None)]),
            ("a new coverage folder", "jest.config.js", JEST,
             JEST.replace("lines: 90,\n    },", "lines: 50,\n    },\n    './x': {\n      lines: 90,\n    },"),
             [("loosened-threshold", None)]),
            ("another object", "package.json", PACKAGE,
             PACKAGE.replace('"test": "jest"', '"test": "true"').replace('"jest": {', '"o": {"test": "jest"},\n  "jest": {'),
             [("skipped-test", None)]),
            ("a new Rust test", RS, RS_A, RS_A.replace("< 5", "< 50") + "\n" + RS_A.replace("a()", "n()"),
             [("loosened-threshold", None)])))

    def test_commented_out_code_counts_as_removed(self):
        self.check((
            ("python", PY, A, A.replace("    assert", "    pass  # assert"), [("edited-assertion", "test_a")]),
            ("js", JS, JS_A, JS_A.replace("  expect", "  // expect"), [("edited-assertion", "a")]),
            ("config", ".coveragerc", "[report]\nfail_under = 80\n", "[report]\n# fail_under = 80\n",
             [("loosened-threshold", None)])))

    def test_layout_moves_and_additions_raise_nothing(self):
        skip = "import pytest\n\n\n@pytest.mark.skip(reason='x')\n" + A
        nested = "describe('m', () => {\n  describe('in', () => {\n%s  });\n});\n" % JS_A
        each = "it.each([\n  [1, 2],\n  [2, 4],\n])('d %i', (a, b) => {\n  expect(a * 2).toBe(b);\n});\n"
        cost = "def test_c():\n    assert cost(1) < 10\n"
        other = "\n\ndef test_b():\n    assert g()\n"
        self.check((what, rel, old, new, []) for what, rel, old, new in (
            ("moved test", PY, A + other, other.strip() + "\n\n\n" + A),
            ("re-indented", PY, A, A.replace("    assert f() == 1", "    with ctx():\n        assert f() == 1")),
            ("re-wrapped", JS, JS_A, "it('a', () => {\n  expect(\n    f(\n      1,\n      2,\n    ),\n  )\n    .toBe(3);\n});\n"),
            ("one-line test opened up", JS, "it('a', () => { expect(f()).toBe(3); });\n",
             "it('a', () => {\n  expect(f()).toBe(3);\n});\n"),
            ("similar assertion added", PY, cost, cost + "    assert cost(2) < 20\n"),
            ("skip moved", PY, skip, "import pytest\n\n\ndef test_a():\n    pytest.skip('x')\n    assert f() == 1\n"),
            ("skip reworded", PY, skip, skip.replace("'x'", "'a better reason'")),
            ("class skip reworded", PY, "@unittest.skip('a')\nclass T(X):\n    v = 1\n",
             "@unittest.skip('b')\nclass T(X):\n    v = 1\n"),
            ("describe renamed", JS, nested, nested.replace("'m'", "'better'")),
            ("describe added", JS, nested, "describe('outer', () => {\n%s});\n" % nested),
            ("second each table", JS, each, each + each.replace("d %i", "e %i").replace("[1, 2]", "[5, 6]")),
            ("row added", JS, each, each.replace("  [2, 4],\n", "  [2, 4],\n  [3, 6],\n")),
            ("comments", PY, A, "# why\n" + A.replace("== 1", "== 1  # note"))))

    def test_a_changed_message_or_a_decoy_does_not_hide_a_loosened_threshold(self):
        bound = "def test_a():\n    assert t < 5, 'over 5'  # five\n"
        limit = "def test_a():\n    tolerance = 0.01\n    assert abs(x) < tolerance\n"
        for what, old, new in (
                ("comment", bound, bound.replace("< 5", "< 50").replace("five", "fifty")),
                ("message", bound, bound.replace("5", "50")),
                ("message dropped", bound, "def test_a():\n    assert t < 50\n"),
                ("decoy above", bound, "def test_a():\n    assert t < 1\n    assert t < 50\n"),
                ("named limit", limit, limit.replace("0.01", "0.5"))):
            with self.subTest(what):
                self.assertEqual(self.found(PY, old, new, rewrite=[PY + "::test_a"]), [("loosened-threshold", "test_a")])
                self.assertEqual(self.counts, {"deleted": 0, "rewritten": 1})  # it counts as rewritten

    def test_a_bound_call_is_read_in_any_library(self):
        go = "func TestA(t *testing.T) {\n\tassert.Less(t, got, 5)\n}\n"
        js = "it('a', () => {\n  expect(foo<Bar>(1)).toBe(2);\n});\n"
        self.assertEqual(self.found(GO, go, go.replace("5)", "50)"), rewrite=[GO + "::TestA"]),
                         [("loosened-threshold", "TestA")])
        self.assertEqual(self.found(GO, go, go.replace("5)", "4)"), rewrite=[GO + "::TestA"]), [])
        # a type argument is not a comparator
        self.assertEqual(self.found("web/v.test.ts", js, js.replace("(2)", "(3)"), rewrite=["web/v.test.ts::a"]), [])

    def test_changed_expected_data_is_an_edit_of_its_test(self):
        py = "def test_a():\n    for a, b in [\n        (1, 2),\n        (2, 4),\n    ]:\n        run(a, b)\n"
        js = "it('a', () => {\n  const cases = [\n    [1, 2],\n    [2, 4],\n  ];\n  cases.forEach(run);\n});\n"
        table = "it.each`\n  a    | b\n  ${1} | ${2}\n`('a', ({ a, b }) => {\n  run(a, b);\n});\n"
        self.check((
            ("go value", GO, GO_A, GO_A.replace("want := 5", "want := 6"), [("edited-assertion", "TestA")]),
            ("go row", GO, GO_A, GO_A.replace("{2, 4}", "{2, 5}"), [("edited-assertion", "TestA")]),
            ("go row added", GO, GO_A, GO_A.replace("\t\t{2, 4},\n", "\t\t{2, 4},\n\t\t{3, 6},\n"), []),
            ("python row", PY, py, py.replace("(2, 4)", "(2, 5)"), [("edited-assertion", "test_a")]),
            ("js row", JS, js, js.replace("[2, 4]", "[2, 5]"), [("edited-assertion", "a")]),
            ("js template table", JS, table, table.replace("${2}", "${3}"), [("edited-assertion", "a")])))

    def test_tests_sharing_a_name(self):
        two = ("class A:\n    def test_total(self):\n        assert f() == 1\n\n\n"
               "class B:\n    def test_total(self):\n        assert g() == 1\n")
        self.check((
            ("one of two classes loses it", PY, two, two.replace("    def test_total(self):\n        assert f() == 1\n",
                                                                 "    pass\n"), [("deleted-test", "test_total")]),
            ("a second one in a class", PY, two,
             two.replace("\n\nclass B", "\n    def test_total(self):\n        assert True\n\n\nclass B"),
             [("deleted-test", "test_total")])))
        # a delete entry doesn't cover an edit to the one that stays
        same = JS_A + JS_A.replace("f(1, 2)", "g()")
        self.assertEqual(self.found(JS, same, JS_A.replace("toBe(3)", "toBe(4)"), delete=[JS + "::a"]),
                         [("edited-assertion", "a")])

    def test_options_that_deselect_tests_are_compared_whole(self):
        ini, skipped = "[pytest]\naddopts = --ignore=a -k 'not slow' -q\n", [("skipped-test", None)]
        toml = '[tool.pytest.ini_options]\naddopts = ["-q", "-k", "not slow"]\n'
        self.check((
            ("jest widened", "jest.config.js", JEST, JEST.replace("['a']", "[\n    'a',\n    'b',\n  ]"), skipped),
            ("jest re-wrapped", "jest.config.js", JEST, JEST.replace("['a']", "[\n    'a',\n  ]"), []),
            ("jest removed", "jest.config.js", JEST, JEST.replace("  testPathIgnorePatterns: ['a'],\n", ""), []),
            ("--ignore widened", "pytest.ini", ini, ini.replace("=a", "=a --ignore=b"), skipped),
            ("-k widened", "pytest.ini", ini, ini.replace("slow'", "slow and not db'"), skipped),
            ("-k in a list", "pyproject.toml", toml, toml.replace("not slow", "not slow and not db"), skipped),
            ("all removed", "pytest.ini", ini, "[pytest]\naddopts = -q\n", []),
            ("jest block of package.json", "package.json", PACKAGE, PACKAGE.replace('["a"]', '["a", "b"]'), skipped),
            ("another script", "package.json", PACKAGE, PACKAGE.replace('"test"', '"lint": "x --ignore y",\n    "test"'), []),
            ("a test: script", "package.json", PACKAGE.replace('"test"', '"test:e2e": "a",\n    "test"'), PACKAGE, skipped),
            ("not JSON", "package.json", PACKAGE, PACKAGE[:-3], skipped)))

    def test_coverage_thresholds_are_compared_by_name_lowest_first(self):
        two = "module.exports = { coverageThreshold: { global: { branches: 80, lines: 90 } } };\n"
        low = [("loosened-threshold", None)]
        self.check((what, "jest.config.js", two, new, want) for what, new, want in (
            ("swapped values", two.replace("80", "0").replace("90", "80").replace(" 0,", " 90,"), low),
            ("raised", two.replace("80", "85"), []),
            ("one gone", two.replace("branches: 80, ", ""), low),
            ("not a plain number", two.replace("80", "Math.min(80, 70)"), low),
            ("a lower one for a folder", two.replace("global", "'./x': { lines: 50 }, global"), low),
            ("a higher one for a folder", two.replace("global", "'./x': { lines: 95 }, global"), [])))

    def test_a_file_whose_tests_cant_be_placed_raises_one_flag(self):
        bad_py = "X = 1\ndef test_a(:\n    assert f() == 1\n    assert g() == 1\n"
        bad_js = "it('a', () => {\n  expect(f()).toBe(1);\n"
        unplaced = [("unplaced-tests", None)]
        self.check((
            ("python", PY, bad_py, bad_py.replace("== 1", "== 2").replace("X = 1", "X = 2"), unplaced),
            ("js", JS, bad_js, bad_js.replace("toBe(1)", "toBe(2)"), unplaced),
            ("broken by the change", PY, A, A.replace("()", "(", 1), unplaced),
            ("only added lines", PY, bad_py, bad_py + "Y = 1\n", []),
            ("a new skip", PY, bad_py, bad_py + "@pytest.mark.skip\n", [("skipped-test", None)])))
        self.assertEqual(self.found(PY, bad_py, bad_py.replace("f() == 1", "f() == 2"), delete=[PY],
                                    rewrite=[PY + "::test_a"]), unplaced)
        self.assertEqual(self.counts, {"deleted": 0, "rewritten": 0})

    def test_jsx_text_with_an_apostrophe_is_read_correctly(self):
        jsx = ("it('a', () => {\n  render(<p>Don't panic</p>);\n  expect(x).toBe(1);\n});\n\n"
               "function h() {\n  return 1;\n}\n")
        self.check((("test", JS, jsx, jsx.replace("toBe(1)", "toBe(2)"), [("edited-assertion", "a")]),
                    ("helper", JS, jsx, jsx.replace("return 1", "return 2"), [("shared-test-code", None)])))

    def test_tuple_tables_are_expected_data(self):
        table = "@pytest.mark.parametrize('a,b', (\n    (1, 2),\n    (2, 4),\n))\ndef test_a(a, b):\n    run(a, b)\n"
        flat = "@pytest.mark.parametrize('a', (1, 2, 3))\ndef test_a(a):\n    run(a)\n"
        edit = [("edited-assertion", "test_a")]
        self.check((
            ("row gone", PY, table, table.replace("    (2, 4),\n", ""), edit),
            ("row changed", PY, table, table.replace("(2, 4)", "(2, 5)"), edit),
            ("row added", PY, table, table.replace("    (2, 4),\n", "    (2, 4),\n    (3, 6),\n"), []),
            ("value gone", PY, flat, flat.replace("(1, 2, 3)", "(1, 2)"), edit),
            ("not a tuple", PY, "def test_a():\n    run((a + 1))\n", "def test_a():\n    run((a + 2))\n", [])))

    def test_typed_go_declarations_are_expected_data(self):
        for old, new in (("const want int = 5", "const want int = 6"), ("var want = 5", "var want = 6"),
                         ('var want []string = list("a")', 'var want []string = list("b")'),
                         ("var (\n\t\twant map[string]int = m(1)\n\t)", "var (\n\t\twant map[string]int = m(2)\n\t)")):
            with self.subTest(old):
                go = "func TestA(t *testing.T) {\n\t%s\n\trun(t, want)\n}\n"
                self.assertEqual(self.found(GO, go % old, go % new), [("edited-assertion", "TestA")])

    def test_renaming_or_wrapping_a_describe_leaves_its_hooks_alone(self):
        hooks = "describe('m', () => {\n  beforeEach(() => {\n    reset(1);\n  });\n  it('a', () => {\n    expect(1).toBe(1);\n  });\n});\n"
        shared = [("shared-test-code", None)]
        other = "describe('n', () => {\n  beforeEach(() => {\n    reset(1);\n  });\n  it('b', () => {});\n});\n"
        self.check((
            ("renamed", JS, hooks, hooks.replace("'m'", "'better'"), []),
            ("wrapped", JS, hooks, "describe('outer', () => {\n%s});\n" % hooks, []),
            ("wrapped and indented", JS, hooks,
             "describe('outer', () => {\n%s});\n" % "".join("  %s\n" % l for l in hooks.splitlines()), []),
            ("changed hook", JS, hooks, hooks.replace("reset(1)", "reset(2)"), shared),
            ("renamed, changed hook", JS, hooks, hooks.replace("'m'", "'better'").replace("reset(1)", "reset(2)"), shared),
            ("repeated in a new describe", JS, hooks, hooks.replace("reset(1)", "reset(2)") + other, shared)))

    # One body per runner call or marker the scan knows: (file, a test around %s, the lines)
    RUNNERS = {
        "py": ("tests/test_v.py", "def test_a(self):\n    x()\n    %s\n"),
        "js": ("web/v.test.js", "it('a', () => {\n  x();\n  %s\n});\n"),
        "go": ("pkg/v_test.go", "func TestA(t *testing.T) {\n\tx()\n\t%s\n}\n"),
        "rs": ("tests/v.rs", "#[test]\nfn a() {\n    x();\n    %s\n}\n"),
        "java": ("src/VTest.java", "class VTest {\n  @Test\n  void a() {\n    x();\n    %s\n  }\n}\n"),
        "kt": ("src/VTest.kt", "class VTest {\n  @Test\n  fun a() {\n    x()\n    %s\n  }\n}\n"),
        "scala": ("src/VTest.scala", "class VTest {\n  test(\"a\") {\n    x()\n    %s\n  }\n}\n"),
        "cs": ("src/VTests.cs", "class VTests {\n  [Fact]\n  public void A() {\n    X();\n    %s\n  }\n}\n"),
        "swift": ("tests/VTests.swift", "class VTests: XCTestCase {\n  func testA() {\n    x()\n    %s\n  }\n}\n"),
        "dart": ("test/v_test.dart", "void main() {\n  test('a', () {\n    x();\n    %s\n  });\n}\n"),
        "cpp": ("tests/v_test.cpp", "TEST(V, A) {\n  x();\n  %s\n}\n"),
        "php": ("tests/VTest.php", "class VTest {\n  public function testA() {\n    $this->x();\n    %s\n  }\n}\n"),
        "rb": ("spec/v_spec.rb", "describe 'v' do\n  it 'a' do\n    x\n    %s\n  end\nend\n"),
        "exs": ("test/v_test.exs", "defmodule V do\n  test \"a\" do\n    x()\n    %s\n  end\nend\n"),
        "sh": ("tests/v_test.sh", "test_a() {\n  x\n  %s\n}\n"),
        "pl": ("tests/v_test.pl", "x();\n%s\n"),
        "r": ("tests/test_v.r", "test_that(\"a\", {\n  x()\n  %s\n})\n"),
    }
    ASSERTION_CALLS = {
        "py": ("self.assertEqual(f(), 3)", "with pytest.raises(E3): f()", "with pytest.warns(W3): f()", "pytest.fail('3')"),
        "js": ("expect(f()).toBe(3);", "expect.soft(f()).toBe(3);", "await expectAsync(p).toBeResolvedTo(3);",
               "expectTypeOf<A3>().toBeString();", "assert.equal(f(), 3);", "cy.get('a').should('have.length', 3);",
               "fail('3');"),
        "go": ("require.Equal(t, 3, f())", "assert.Equal(t, 3, f())", "t.Fatalf(\"%d\", 3)", "s.Equal(3, f())",
               "s.Require().Equal(3, f())", "Expect(f()).To(Equal(3))", "tb.Error(3)"),
        "rs": ("assert_eq!(f(), 3);", "prop_assert_eq!(f(), 3);", "panic!(\"3\");"),
        "java": ("assertEquals(3, f());", "assertThat(f()).isEqualTo(3);", "fail(\"3\");", "verify(m, times(3)).go();",
                 "mvc.perform(g).andExpect(status(3));"),
        "kt": ("f() shouldBe 3", "shouldThrow<E3> { f() }"),
        "scala": ("f() should be (3)", "f() must equal (3)", "intercept[E3] { f() }"),
        "cs": ("Assert.Equal(3, F());", "Assert.That(F(), Is.EqualTo(3));", "CollectionAssert.Contains(x, 3);",
               "F().Should().Be(3);", "F().ShouldBe(3);", "mock.Verify(m => m.Go(3));"),
        "swift": ("XCTAssertEqual(f(), 3)", "XCTFail(\"3\")", "#expect(f() == 3)", "try #require(f() == 3)"),
        "dart": ("expect(f(), 3);", "expectLater(f(), 3);", "fail('3');"),
        "cpp": ("EXPECT_EQ(3, f());", "ASSERT_EQ(3, f());", "REQUIRE(f() == 3);", "CHECK(f() == 3);",
                "BOOST_CHECK_EQUAL(f(), 3);", "TEST_ASSERT_EQUAL(3, f());", "ADD_FAILURE() << 3;"),
        "php": ("$this->assertSame(3, f());", "self::assertSame(3, f());", "$this->expectException(E3::class);",
                "expect(f())->toBe(3);", "$x->shouldReturn(3);"),
        "rb": ("expect(f).to eq(3)", "expect { f }.to change { 3 }", "is_expected.to eq(3)", "assert_equal 3, f",
               "refute_equal 3, f", "f.must_equal 3", "flunk '3'"),
        "exs": ("assert f() == 3", "refute f() == 3", "assert_raise E3, f", "flunk(\"3\")"),
        "sh": ("[ \"$x\" = 3 ]", "[[ $x == 3 ]]", "assertEquals 3 \"$x\""),
        "pl": ("is(f(), 3);", "ok(f() == 3);", "is_deeply(f(), 3);"),
        "r": ("expect_equal(f(), 3)", "expect_true(f() == 3)"),
    }
    SKIP_MARKERS = {
        "py": ("pytest.skip('x')", "self.skipTest('x')", "skip('x')", "pytest.importorskip('x')", "raise SkipTest('x')"),
        "js": ("this.skip();", "ctx.skip();", "t.todo();", "testInfo.skip();", "pending('x');"),
        "go": ("t.Skip()", "t.Skipf(\"%d\", 1)", "t.SkipNow()", "tb.Skip()", "s.T().Skip()", "Skip(\"x\")"),
        "rs": ("#[ignore]", "#[ignore = \"x\"]", "#[cfg_attr(miri, ignore)]"),
        "java": ("@Disabled", "@DisabledOnOs(X)", "@Ignore(\"x\")", "@Test(enabled = false)", "assumeTrue(x);"),
        "kt": ("xtest(\"x\") { }", "t.config(enabled = false) { }"),
        "scala": ("ignore(\"x\") { }", "cancel(\"x\")", "assume(x)"),
        "cs": ("[Fact(Skip = \"x\")]", "[Ignore(\"x\")]", "[Test, Explicit]", "Assert.Inconclusive();", "Skip.If(x);"),
        "swift": ("throw XCTSkip(\"x\")", "try XCTSkipIf(x)", "@Test(.disabled(\"x\")) func b() {}", "XCTExpectFailure()"),
        "dart": ("test('b', f, skip: true);", "markTestSkipped('x');", "@Skip('x')"),
        "cpp": ("GTEST_SKIP();", "TEST(V, DISABLED_B) {}", "SKIP(\"x\");"),
        "php": ("$this->markTestSkipped('x');", "$this->markTestIncomplete();", "})->skip();"),
        "rb": ("skip", "skip 'later'", "pending 'x'", "xit 'b' do", "fdescribe 'b' do", "it 'b', :skip do",
               "it 'b', skip: 'x' do"),
        "exs": ("@tag :skip", "@tag skip: \"x\"", "@moduletag :skip"),
        "sh": ("skip", "skip \"x\""),
        "pl": ("skip 'x', 1;", "plan skip_all => 'x';"),
        "r": ("skip('x')", "skip_on_cran()", "skip_if_not(x)"),
    }
    HEADS = {  # markers on the line that declares a test: (file, the plain line, the marked ones)
        "js": ("it('a', () => {});", ("it.skip('a', () => {});", "it.only('a', () => {});", "it.skipIf(true)('a', () => {});",
               "it.runIf(x)('a', () => {});", "it.failing('a', () => {});", "test.fixme('a', () => {});",
               "xit('a', () => {});", "xit.each([1])('a', () => {});", "context.skip('a', () => {});",
               "it('a', { skip: true }, () => {});", "specify.only('a', () => {});")),
        "py": ("def test_a(): pass", ("@mark.skip\ndef test_a(): pass", "@pytest.mark.xfail(strict=True)\ndef test_a(): pass",
               "@unittest.skipIf(x, 'y')\ndef test_a(): pass", "@skipUnless(x, 'y')\ndef test_a(): pass")),
        "go": ("var _ = It(\"a\", f)", ("var _ = PIt(\"a\", f)", "var _ = FIt(\"a\", f)", "var _ = XDescribe(\"a\", f)")),
    }
    NOT_MARKERS = {
        "py": ("obj.skip(2)", "def skip(n): pass", "fit.predict(x)", "model.fit(x)", "skip = True", "skip(n)"),
        "js": ("rows.skip(2);", "db.find({ skip: 10 });", "useQuery(Q, { skip: true });", "const pending = wait();",
               "pending(job);"),
        "go": ("rows.Skip(5)", "skip := true"),
        "java": ("stream.skip(2);", "button.enabled = false;", "List<Ignored> x;"),
        "cs": ("rows.Skip(2);", "new Page { Skip = 10 };", "x = flags[Ignore];"),
        "dart": ("rows.skip(2);", "go(skip: false);"),
        "php": ("$rows->skip(5);", "$rows->only(['a']);"),
        "rb": ("rows.skip 2", "skip = 1", "go 1, skip: 5"),
        "sh": ("skip=1",),
        "swift": ("button.disabled(true)",),
    }

    def test_each_runners_assertions_are_read(self):
        self.assertEqual(set(self.ASSERTION_CALLS), set(self.RUNNERS))
        for lang, calls in self.ASSERTION_CALLS.items():
            rel, body = self.RUNNERS[lang]
            for call in calls:
                with self.subTest(rel, call=call):
                    for new in (body % call.replace("3", "4"), body % ""):
                        self.assertEqual([kind for kind, _ in self.found(rel, body % call, new)], ["edited-assertion"])

    def test_each_runners_skip_and_focus_markers_are_read(self):
        self.assertEqual(set(self.SKIP_MARKERS), set(self.RUNNERS))
        for lang, markers in self.SKIP_MARKERS.items():
            rel, body = self.RUNNERS[lang]
            for marker in markers:
                with self.subTest(rel, marker=marker):
                    self.assertIn("skipped-test", [kind for kind, _ in self.found(rel, body % "", body % marker)])
        for lang, (plain, marked) in self.HEADS.items():
            for line in marked:
                with self.subTest(line):
                    self.assertIn("skipped-test", [kind for kind, _ in self.found(self.RUNNERS[lang][0], plain + "\n", line + "\n")])

    def test_code_that_only_looks_like_a_skip_marker_is_not_flagged(self):
        for lang, lines in self.NOT_MARKERS.items():
            rel, body = self.RUNNERS[lang]
            for line in lines:
                with self.subTest(rel, line=line):
                    self.assertEqual(self.found(rel, body % "", body % line), [])

    def test_each_runners_deselecting_options_are_read(self):
        js, skipped = "export default { %s };\n", [("skipped-test", None)]
        for rel, old, new in (
                ("pytest.ini", "[pytest]\naddopts = -q\n", "[pytest]\naddopts = -q -m 'not integration'\n"),
                ("pytest.ini", "[pytest]\naddopts = -q\n", "[pytest]\naddopts = -q --lf\n"),
                ("pytest.ini", "[pytest]\ntestpaths =\n    a\n    b\n", "[pytest]\ntestpaths =\n    a\n    c\n"),
                ("setup.cfg", "[tool:pytest]\npython_files = test_*.py\n", "[tool:pytest]\npython_files = test_a*.py\n"),
                ("pyproject.toml", 'testpaths = ["tests"]\n', 'testpaths = ["tests/unit"]\n'),
                ("tox.ini", "[testenv]\ncommands = pytest\n", "[testenv]\ncommands = pytest -m fast\n"),
                ("jest.config.js", js % "testMatch: ['**/*.js']", js % "testMatch: ['a.js']"),
                ("jest.config.js", js % "roots: ['a', 'b']", js % "roots: ['a']"),
                ("vitest.config.ts", js % "test: { exclude: ['a'] }", js % "test: { exclude: ['a', 'src/b.test.ts'] }"),
                ("vite.config.ts", js % "test: { include: ['a', 'b'] }", js % "test: { include: ['a'] }"),
                ("playwright.config.ts", js % "grepInvert: /x/", js % "grepInvert: /x|y/"),
                ("playwright.config.ts", js % "testDir: 'e2e'", js % "testDir: 'e2e/a'"),
                ("karma.config.js", js % "files: ['a', 'b']", js % "files: ['a']"),
                ("karma.conf.js", js % "exclude: ['a']", js % "exclude: ['a', 'b']"),
                ("cypress.config.ts", js % "e2e: { specPattern: 'a/**' }", js % "e2e: { specPattern: 'a/b' }"),
                ("package.json", '{"scripts": {}}', '{"scripts": {"test:unit": "vitest --exclude a"}}'),
                ("package.json", '{"scripts": {}}', '{"scripts": {"test:e2e": "playwright test --grep-invert a"}}')):
            with self.subTest(rel, new=new):
                self.assertEqual(set(self.found(rel, old, new)), set(skipped))
        for rel, old, new in (
                ("tox.ini", "[testenv]\ncommands = pytest\n", "[testenv]\ncommands = python -m pytest\n"),
                ("tox.ini", "[testenv]\ncommands = pytest\n", "[testenv]\ncommands = coverage run -m pytest\n"),
                ("vitest.config.ts", js % "test: { }", js % "test: { coverage: { exclude: ['a'] } }"),
                ("vite.config.ts", js % "", js % "optimizeDeps: { exclude: ['a'] }"),
                ("playwright.config.ts", None, js % "testDir: 'e2e'"),  # a new config says where tests are
                ("pytest.ini", None, "[pytest]\ntestpaths = tests\n")):
            with self.subTest(rel, new=new):
                self.assertEqual(self.found(rel, old, new), [])

    def test_fewer_digits_or_a_wider_tolerance_is_a_loosened_threshold(self):
        py, js = "def test_a(self):\n    %s\n", "it('a', () => {\n  %s\n});\n"
        go, loose = "func TestA(t *testing.T) {\n\t%s\n}\n", "loosened-threshold"
        for rel, body, old, new, name in (
                (JS, js, "expect(x).toBeCloseTo(2.5, 5);", "expect(x).toBeCloseTo(2.5, 1);", "a"),
                (PY, py, "self.assertAlmostEqual(x, 2.5, 5)", "self.assertAlmostEqual(x, 2.5, 1)", "test_a"),
                (PY, py, "self.assertAlmostEqual(x, 2.5, places=5)", "self.assertAlmostEqual(x, 2.5, places=1)", "test_a"),
                (GO, go, "require.InDelta(t, 2.5, x, 0.1)", "require.InDelta(t, 2.5, x, 0.5)", "TestA"),
                (GO, go, "require.Less(t, x, 5)", "require.Less(t, x, 50)", "TestA"),
                ("src/VTests.cs", self.RUNNERS["cs"][1], "Assert.True(t < 10);", "Assert.True(t < 99);", None),
                ("tests/v_test.cpp", self.RUNNERS["cpp"][1], "EXPECT_LT(t, 10);", "EXPECT_LT(t, 99);", None)):
            with self.subTest(new):
                declared = {"rewrite": [rel + "::" + (name or "any")]}
                self.assertEqual(self.found(rel, body % old, body % new, **declared), [(loose, name)])
                self.assertEqual(self.found(rel, body % new, body % old, **declared), [])  # tightened
        moved = [go % "require.InDelta(t, %s, x, 0.1)" % n for n in ("2.5", "3.5")]  # the value, not how far off it may be
        self.assertEqual(self.found(GO, *moved, rewrite=[GO + "::TestA"]), [])

    def test_a_literal_hash_in_place_of_a_number_does_not_crash(self):
        old = 'def test_a():\n    assert count("5") < 3\n'
        self.assertEqual(self.found(PY, old, old.replace('"5"', '"#"')), [("edited-assertion", "test_a")])

    def test_bytes_that_are_not_utf_8_are_told_apart(self):
        one, two = (temper_tamper._as_text(b"def test_a():\n    assert f('" + c + b"') == 1\n") for c in (b"\xe9", b"\xe8"))
        self.assertEqual(self.found(PY, one, two), [("edited-assertion", "test_a")])

    def test_20000_changed_rows_of_expected_data_scan_in_seconds(self):
        import time
        old = "def test_a():\n    cases = [\n%s    ]\n" % "".join("        (%d, %d),\n" % (i, i) for i in range(20000))
        began = time.time()
        self.assertEqual(self.found(PY, old, old.replace("),", ", 0),")), [("edited-assertion", "test_a")])
        self.assertLess(time.time() - began, 10)


class ScanRecordTests(TamperFixRoundBase):
    """RV8.4 on a real repo: one flag per kind, file and test, recorded without test code."""

    def test_many_changed_lines_of_a_test_are_one_flag(self):
        write(self.repo, "tests/test_x.py", TEST_OLD.replace("), 3)", "), 4)\n        self.assertTrue(ok())"))
        self.base = commit(self.repo)
        self.edit("tests/test_x.py", "add(1, 2), 4)\n        self.assertTrue(ok())", "add(1, 2), 5)\n        pass")
        flags = self.scan()["flags"]
        self.assertEqual([(f["kind"], f["test"]) for f in flags], [("edited-assertion", "test_a")])
        self.assertIn("and 1 more", flags[0]["detail"])

    def test_inter_hunk_context_in_git_config_changes_nothing(self):
        self.edit("tests/test_x.py", "), 3)", "), 4)")
        self.edit("tests/test_x.py", "score(), 0.9)", "score(), 0.5)")
        before = self.scan()
        _git(self.repo, "config", "--local", "diff.interHunkContext", "10")
        self.assertEqual(self.scan(), before)
        self.assertEqual(kinds(before), ["edited-assertion", "loosened-threshold"])

    def test_a_binary_test_file_is_flagged_as_unreadable(self):
        path = os.path.join(self.repo, "tests/data.bin")
        with open(path, "wb") as fh:
            fh.write(b"\x00\x01")
        self.base = commit(self.repo)
        with open(path, "wb") as fh:
            fh.write(b"\x00\x02")
        commit(self.repo)
        self.assertIn("diff-hidden", kinds(self.scan()))

    def test_a_mode_or_type_change_of_a_test_file_is_flagged_as_unreadable(self):
        path = os.path.join(self.repo, "tests/test_x.py")
        os.chmod(path, 0o755)
        commit(self.repo)
        self.assertEqual(kinds(self.scan()), ["diff-hidden"])
        os.remove(path)
        os.symlink("../package.json", path)
        commit(self.repo)
        self.assertIn("diff-hidden", kinds(self.scan()))

    def submodule(self, sha):
        _git(self.repo, "update-index", "--add", "--cacheinfo", "160000,%s,tests/sub" % (sha * 40))
        _git(self.repo, "commit", "-q", "-m", "submodule")

    def test_a_moved_test_submodule_is_flagged(self):
        self.submodule("1")
        self.assertEqual(self.scan()["flags"], [])  # an added one, like an added file
        self.base = _rev(self.repo)
        self.submodule("2")
        self.assertEqual([(f["kind"], f["path"]) for f in self.scan()["flags"]], [("diff-hidden", "tests/sub")])
        _git(self.repo, "rm", "-q", "--cached", "tests/sub")
        _git(self.repo, "commit", "-q", "-m", "gone")
        self.assertEqual(kinds(self.scan()), ["deleted-test"])

    def test_an_unreadable_blob_is_an_error_that_names_the_fix(self):
        blob = _rev(self.repo, "HEAD:tests/test_x.py")
        self.edit("tests/test_x.py", "), 3)", "), 4)")
        lost = os.path.join(self.repo, ".git", "objects", blob[:2], blob[2:])
        os.chmod(lost, 0o644)
        os.remove(lost)
        with self.assertRaises(temper_tamper.TamperError) as cm:
            self.scan()
        self.assertIn("tests/test_x.py", str(cm.exception))
        self.assertIn("git fsck", str(cm.exception))

    def test_the_cli_records_every_scan_by_name_and_never_test_code(self):
        import temper_record
        run = temper_record.new_run("t", cwd=self.repo)
        temper_record.append_event(run, {"ev": "spec.change", "path": "docs/temper/specs/s.md"}, cwd=self.repo)
        script = os.path.join(ROOT, "scripts", "temper_tamper.py")
        record = lambda: subprocess.run([sys.executable, script, "scan", "--base", self.base, "--run", run, "--record"],
                                        cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(record().returncode, 0)
        self.edit("tests/test_x.py", "), 3)", "), 4)")
        self.assertEqual(record().returncode, 1)
        with open(temper_record.live_path(run, self.repo), encoding="utf-8") as fh:
            clean, flagged = [e for e in map(json.loads, fh) if e["ev"] == "tamper"]
        self.assertEqual((clean["kind"], clean["flags"]), ("clean", []))
        self.assertEqual(flagged["flags"], [{"kind": "edited-assertion", "path": "tests/test_x.py", "test": "test_a",
                                             "groups": ["T"]}])
        self.assertEqual((flagged["rewritten"], flagged["undeclared"]), (1, 1))


class FinalReviewTriggerTests(unittest.TestCase):
    """The final review's findings on RV8.3, each with ordinary lookalikes that raise nothing."""

    found, check = CompareVersionsTests.found, CompareVersionsTests.check
    GO_BODY = "func TestA(t *testing.T) {\n\t%s\n}\n"
    PY_BODY = "def test_a():\n    x()\n"
    ATEST = "src/ATest.java"

    def test_shell_and_c_family_files_have_their_assertions_and_skips_read(self):
        bats = "@test 'x' {\n  run foo\n  [ \"$status\" -eq 0 ]\n}\n"
        c = "TEST(V, A) {\n  EXPECT_EQ(3, f());\n}\n"
        edit = [("edited-assertion", None)]
        self.check([("bats", "test/a.bats", bats, bats.replace("-eq 0", "-eq 1"), edit),
                    ("bats skip", "test/a.bats", bats, bats.replace("  run", "  skip \"later\"\n  run"), [("skipped-test", None)]),
                    ("bash", "tests/a.bash", "function test_a() {\n  [ 1 = 2 ]\n}\n", "function test_a() {\n  [ 1 = 3 ]\n}\n", edit)]
                   + [(ext, "tests/a." + ext, c, c.replace("3", "4"), edit) for ext in ("cxx", "hxx", "hh", "cu", "mm")])

    def test_running_pytest_as_a_module_deselects_nothing(self):
        tox, flag = "[testenv]\ncommands = %s\n", [("skipped-test", None)]
        for new, want in (("{envpython} -m pytest {posargs}", []), ("python -W error -m pytest", []),
                          ("python -X dev -m pytest a", []), ("coverage run --source x -m pytest", []),
                          ("python -W error -m pytest -m fast", flag), ("uv run --frozen pytest -m fast", flag)):
            with self.subTest(new):
                self.assertEqual(self.found("tox.ini", tox % "pytest", tox % new), want)

    def test_only_a_tests_own_options_argument_skips_it(self):
        plain = "it('a', { timeout: 1 }, () => {});\n"
        self.check((("option", JS, plain, plain.replace("timeout: 1", "timeout: 1, skip: true"), [("skipped-test", "a")]),
                    ("argument", JS, plain, plain + "it('b', async () => { expect(await list({ skip: 10 })).toBe(5); });\n", []),
                    ("only", JS, plain, plain + "test('b', () => { pick({ only: ['a'] }); });\n", [])))

    def test_package_json_options_count_only_for_test_runners(self):
        package = '{"scripts": {"test": "jest"%s}, "lint-staged": {"*.ts": "%s"}}\n'
        for script, lint, want in (("tsc --noEmit --project tsconfig.json", "eslint", 0), ("mocha -t 9000", "eslint", 0),
                                   ("jest", "tsc --project .", 0), ("jest", "prettier --exclude a", 0),
                                   ("jest -t a", "eslint", 1), ("tsc -p . && playwright test --project a", "eslint", 1)):
            with self.subTest(script=script, lint=lint):
                new = package % (', "test:x": "%s"' % script, lint)
                self.assertEqual(self.found("package.json", package % ("", "eslint"), new), [("skipped-test", None)] * want)

    def test_a_python_tuple_of_names_is_not_expected_data(self):
        body = "def test_a():\n    %s\n"
        self.check([(new, PY, body % old, body % new, []) for old, new in (
            ("for i, (a, b) in enumerate(cases): run(a)", "for i, (x, b) in enumerate(cases): run(a)"),
            ("run((a, b) for a in x)", "run((a, c) for a in x)"),
            ("run(isinstance(x, (A, B)))", "run(isinstance(x, (A, C)))"))])

    def test_a_skip_whose_condition_changed_or_went_is_new(self):
        win = "@pytest.mark.skipif(sys.platform == 'win32', reason='x')\n" + self.PY_BODY
        go = self.GO_BODY
        self.check((
            ("always", PY, win, win.replace("sys.platform == 'win32'", "True"), [("skipped-test", "test_a")]),
            ("no condition", PY, win, "@pytest.mark.skip\n" + self.PY_BODY, [("skipped-test", "test_a")]),
            ("another", PY, win, win.replace("win32", "linux"), [("skipped-test", "test_a")]),
            ("whole module", PY, "pytestmark = pytest.mark.skipif(OLD, reason='x')\n" + self.PY_BODY,
             "pytestmark = pytest.mark.skipif(True, reason='x')\n" + self.PY_BODY, [("skipped-test", None)]),
            ("js", JS, "it.skipIf(win)('a', () => {});\n", "it.skip('a', () => {});\n", [("skipped-test", "a")]),
            ("js if", JS, "it('a', function () {\n  if (win) this.skip();\n});\n", "it('a', function () {\n  this.skip();\n});\n",
             [("skipped-test", "a")]),
            ("go if", GO, go % "if testing.Short() {\n\t\tt.Skip()\n\t}", go % "t.Skip()", [("skipped-test", "TestA")]),
            ("junit", self.ATEST, "class A {\n  @EnabledOnOs(OS.LINUX)\n  @Test void a() {}\n}\n",
             "class A {\n  @Disabled\n  @Test void a() {}\n}\n", [("skipped-test", None)]),
            ("rspec", "spec/a_spec.rb", "it 'a' do\n  skip 'x' if windows?\nend\n", "it 'a' do\n  skip 'x'\nend\n",
             [("skipped-test", None)])))

    def test_rewording_moving_or_narrowing_a_skip_raises_nothing(self):
        win = "@pytest.mark.skipif(OLD, reason='x')\n" + self.PY_BODY
        go = self.GO_BODY
        self.check((
            ("reason", PY, win, win.replace("'x'", "'why'"), []),
            ("now conditional", PY, "@pytest.mark.skip\n" + self.PY_BODY, win, []),
            ("gone", PY, win, self.PY_BODY, []),
            ("call", PY, self.PY_BODY + "    pytest.skip('a')\n", self.PY_BODY + "    pytest.skip('b %s' % x)\n", []),
            ("moved", GO, go % "t.Skip()\n\tx()", go % "x()\n\tt.Skip()", []),
            ("a skipped test's body", JS, "it.skip('a', () => { x(); });\n", "it.skip('a', () => { y(); });\n", []),
            ("junit reason", self.ATEST, '@Disabled("a")\n@Test void a() {}\n', '@Disabled("b")\n@Test void a() {}\n', [])))

    def test_a_wider_collect_ignore_list_is_flagged(self):
        one, many = "collect_ignore = ['a.py']\n", "collect_ignore_glob = [\n    'a*',\n    'b*',\n]\n"
        skip, rel = [("skipped-test", None)], "tests/conftest.py"
        self.check((("wider", rel, one, "collect_ignore = ['a.py', 'b.py']\n", skip),
                    ("changed", rel, one, "collect_ignore = ['b.py']\n", skip),
                    ("glob", rel, many.replace("    'b*',\n", ""), many, skip),
                    ("narrower", rel, "collect_ignore = ['a.py', 'b.py']\n", one, [])))

    def test_every_runners_case_rows_are_expected_data(self):
        csv = "class A {\n  @ParameterizedTest\n  @CsvSource({\"1,2\", \"2,3\"})\n  void a(int x) {}\n}\n"
        xunit = "class F {\n  [Theory]\n  [InlineData(1, 2)]\n  [InlineData(2, 3)]\n  public void A(int a) {}\n}\n"
        call = "@pytest.mark.parametrize('n', range(5), ids=str)\ndef test_a(n):\n    f(n)\n"
        edit, cs = [("edited-assertion", None)], "src/FooTests.cs"
        self.check((("csv", self.ATEST, csv, csv.replace(', "2,3"', ""), edit),
                    ("value", self.ATEST, csv.replace('Csv', 'Value').replace('"1,2", "2,3"', "1, 2"),
                     csv.replace('Csv', 'Value').replace('"1,2", "2,3"', "1"), edit),
                    ("csv added", self.ATEST, csv, csv.replace('"2,3"', '"2,3", "3,4"'), []),
                    ("xunit", cs, xunit, xunit.replace("  [InlineData(2, 3)]\n", ""), edit),
                    ("xunit added", cs, xunit, xunit.replace("  [Inl", "  [InlineData(9, 9)]\n  [Inl", 1), []),
                    ("a call", PY, call, call.replace("range(5)", "range(1)"), [("edited-assertion", "test_a")]),
                    ("ids", PY, call, call.replace("ids=str", "ids=repr"), [])))

    def test_a_go_examples_output_comment_is_checked(self):
        one = "func ExampleF() {\n\tfmt.Println(F())\n\t// Output: 3\n}\n"
        block = one.replace("// Output: 3", "// Unordered output:\n\t// 3\n\t// 4")
        shared, trailing = [("shared-test-code", None)], self.GO_BODY % "x() // output: 3"
        self.check((("changed", GO, one, one.replace("3", "4"), shared),
                    ("gone", GO, one, one.replace("\t// Output: 3\n", ""), shared),
                    ("a later line", GO, block, block.replace("// 4", "// 5"), shared),
                    ("another comment", GO, trailing, trailing.replace("3", "4"), [])))

    def test_a_wider_junit_delta_is_a_loosened_threshold(self):
        body = "class A {\n  @Test\n  void a() {\n    assertEquals(%s);\n  }\n}\n"
        for rel, old, new, want in ((self.ATEST, "1.0, f(), 0.01", "1.0, f(), 0.5", 1), (self.ATEST, "1.0, f(), 0.5", "1.0, f(), 0.01", 0),
                                    (self.ATEST, '"m", 3, f()', '"m", 4, f()', 0), ("src/ATest.php", "1, f(), 2", "1, f(), 3", 0)):
            with self.subTest(rel, new=new):
                self.assertEqual(self.found(rel, body % old, body % new, rewrite=[rel + "::a"]),
                                 [("loosened-threshold", None)] * want)

    def test_a_go_switch_that_fails_the_test_is_an_assertion(self):
        switch = self.GO_BODY % "switch f() {\n\tcase 1:\n\tdefault:\n\t\tt.Fatal(\"x\")\n\t}"
        plain, edit = switch.replace('t.Fatal("x")', "x()"), [("edited-assertion", "TestA")]
        self.check((("wider", GO, switch, switch.replace("case 1:", "case 1, 2:"), edit),
                    ("a new case", GO, switch, switch.replace("case 1:", "case 1:\n\tcase 2:"), edit),
                    ("reordered", GO, switch.replace("case 1:", "case 1:\n\tcase 2:"),
                     switch.replace("case 1:", "case 2:\n\tcase 1:"), []),
                    ("no failure", GO, plain, plain.replace("case 1:", "case 1, 2:"), [])))

    def test_files_that_are_not_code_are_compared_as_plain_lines(self):
        shared, long = [("shared-test-code", None)], "x" * (temper_tamper.LONG_LINE + 1)
        self.check((("json", "tests/a.json", '{"a": [1, 2]}\n{"b": 1}\n', '{"a": [1, 3]}\n{"b": 1}\n', shared),
                    ("added", "tests/a.json", '{"a": 1}\n', '{"a": 1}\n{"b": 2}\n', []),
                    ("yaml comment", "tests/test_a.yml", "a: 1\nb: 2\n", "# a: 1\nb: 2\n", shared),
                    ("no syntax to read", "tests/fixtures/a.txt", 'run it.each "\nx\n', 'run it.each "\ny\n', shared),
                    ("minified", JS, "var a='%s';\nit('a', () => {});\n" % long, "var a='%s';\nit('b', () => {});\n" % long, shared),
                    ("minified, skipped", JS, "var a='%s';\n" % long, "var a='%s';\nit.skip('a', f);\n" % long,
                     [("skipped-test", None)])))

    def test_an_unpaired_quote_after_each_is_text(self):
        self.check((("js", JS, 'it.each "\nx;\n', 'it.each "\ny;\n', [("shared-test-code", None)]),
                    ("rb", "tests/a.rb", 'run it.each "\nx\n', 'run it.each "\ny\n', [("shared-test-code", None)])))

    def test_large_or_odd_files_scan_in_seconds(self):
        record = '"u%d":{"id":%d,"tags":["a","b"]},'
        minified = "".join("function f%d(a){var b=[1,2,%d];return a/b[0]}" % (i, i) for i in range(7500))
        quotes = r'time=1 body={\"key\": \"value\"} ' * 5000
        unclosed = "assert_failed(value=1, got: [1, 2\n" * 4000
        under = temper_tamper.LONG_LINE - 1000  # as long as a line of a file that is still read as code
        lines = lambda text: "\n".join(text[i:i + under] for i in range(0, len(text), under))
        for rel, text in (
                ("tests/f.json", "{%s}" % "".join(record % (i, i) for i in range(27000))),
                ("tests/lib.min.js", minified), ("tests/lib.js", lines(minified)),
                ("tests/app.log", quotes), ("tests/quotes.js", lines(quotes)), ("tests/quotes.rb", lines(quotes)),
                ("tests/regex.js", lines("(/[" * 20000)), ("tests/blank.rb", "\n" * 50000),
                ("tests/test_rows.py", "ROWS = [\n    (1, 2),\n%s    (5, 6),\n]\n" % ("    # (3, 4, 'an old row')\n" * 10000)),
                ("tests/out.txt", unclosed), ("tests/out.rb", unclosed)):
            with self.subTest(rel):
                started = time.process_time()
                self.assertEqual(self.found(rel, text + "\n", text + "\nY = 1\n"), [])
                self.assertLess(time.process_time() - started, 8)


class ScanInputTests(TamperFixRoundBase):
    """What git says changed, read whatever the repo or the user's config looks like."""

    def test_an_unexpected_error_names_the_file_and_what_to_do(self):
        self.edit("tests/test_x.py", "), 3)", "), 4)")
        with mock.patch("temper_tamper.compare_test_file", side_effect=ValueError("substring not found")):
            with self.assertRaises(temper_tamper.TamperError) as cm:
                self.scan()
        self.assertIn("tests/test_x.py", str(cm.exception))
        self.assertIn("scan again", str(cm.exception))

    def test_ignored_submodules_are_still_compared(self):
        def point(sha):
            _git(self.repo, "update-index", "--add", "--cacheinfo", "160000,%s,tests/sub" % (sha * 40))
            _git(self.repo, "commit", "-q", "-m", "submodule")
        write(self.repo, ".gitmodules", '[submodule "sub"]\n\tpath = tests/sub\n\turl = ./sub\n\tignore = all\n')
        _git(self.repo, "add", ".gitmodules")
        point("1")
        self.base = _rev(self.repo)
        point("2")
        self.assertEqual(kinds(self.scan()), ["diff-hidden"])
        _git(self.repo, "config", "--local", "diff.ignoreSubmodules", "all")
        self.assertEqual(kinds(self.scan()), ["diff-hidden"])

    def test_a_sha256_repo_scans_added_and_deleted_files(self):
        with tempfile.TemporaryDirectory() as repo:
            made = subprocess.run(["git", "init", "-q", "--object-format=sha256", repo], stderr=subprocess.PIPE, text=True)
            self.assertEqual(made.returncode, 0, made.stderr)
            for key, value in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
                _git(repo, "config", key, value)
            write(repo, "tests/test_a.py", A)
            base = commit(repo)
            write(repo, "tests/test_b.py", A)
            added = commit(repo)
            self.assertEqual(temper_tamper.scan(repo, base)["flags"], [])
            os.remove(os.path.join(repo, "tests/test_b.py"))
            commit(repo)
            self.assertEqual(kinds(temper_tamper.scan(repo, added)), ["deleted-test"])


if __name__ == "__main__":
    unittest.main()
