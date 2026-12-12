import json
import os
import re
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
        self.assertEqual((flag["kind"], flag["test"]), ("edited-assertion", "test_a"))
        self.assertRegex(flag["id"], r"^[0-9a-f]{16}$")
        self.assertEqual(flag["id"], self.scan()["flags"][0]["id"])

    def test_a_moved_line_keeps_its_id_and_changed_text_changes_it(self):
        # RV8.3: the identity hashes the flag's unit (here test_b, whole) as it is at head,
        # byte for byte: moving the unit within its file keeps it; any change to it doesn't.
        test_b = "    def test_b(self):\n        self.assertEqual(sub(3, 1), 2)\n\n"
        edited = test_b.replace("2)", "5)")

        def flag_id_at(text):
            write(self.repo, X, text)
            commit(self.repo)
            flags = self.scan()["flags"]
            self.reset()
            self.assertEqual([(f["kind"], f["test"]) for f in flags], [("edited-assertion", "test_b")])
            return flags[0]["id"]

        in_place = flag_id_at(DECL_OLD.replace(test_b, edited))
        moved = flag_id_at(DECL_OLD.replace(test_b, "").replace(TEST_A, edited + TEST_A))
        spaced = flag_id_at(DECL_OLD.replace(test_b, edited.replace(", 5)", ",  5)")))
        other = flag_id_at(DECL_OLD.replace(test_b, test_b.replace("2)", "6)")))
        self.assertEqual(in_place, moved)
        self.assertNotEqual(in_place, spaced)  # whitespace is part of the unit
        self.assertNotEqual(in_place, other)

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
    """Final-review findings: full numeric literals, unclear threshold names, flag identity
    with groups and config text, module-level skips, JS titles, and scan time (RV8)."""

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
        for what, flags in (
                ("edited", self.ids(rel, py, "f(), 1)", "f(), 2)")),
                ("deleted", self.ids(rel, py, "    def test_basic(self):\n        self.assertEqual(f(), 1)\n", "")),
                ("shared", self.ids(rel, py, "self.v = 1", "self.v = 2")),
                ("skipped", self.ids(rel, py, "    def test_basic", "    @unittest.skip('x')\n    def test_basic")),
                ("js", self.ids("web/g.test.js", js, "toBe(1)", "toBe(2)"))):
            with self.subTest(what=what):
                self.assertEqual(len(flags), 2, flags)
                self.assertNotEqual(flags[0]["id"], flags[1]["id"])

    def test_a_package_json_test_script_identity_holds_what_it_became(self):
        self.edit("package.json", '"jest"', '"jest --ci"')
        first = self.scan()["flags"]
        self.reset()
        self.edit("package.json", '"jest"', '"echo ok"')
        second = self.scan()["flags"]
        self.assertEqual([f["kind"] for f in first + second], ["skipped-test", "skipped-test"])
        self.assertNotEqual(first[0]["id"], second[0]["id"])

    def test_module_level_skip_markers_are_flagged(self):
        for line in ('pytestmark = pytest.mark.skip(reason="x")', "pytestmark = [pytest.mark.skipif(True, reason='x')]",
                     "pytestmark = pytest.mark.xfail", "test_a = unittest.skip('x')(test_a)",
                     "test_a = unittest.expectedFailure(test_a)"):
            with self.subTest(line=line):
                flags = self.ids("tests/test_m.py", "import pytest\n\n\ndef test_a():\n    assert f()\n",
                                 "import pytest\n", "import pytest\n" + line + "\n")
                self.assertEqual([f["kind"] for f in flags], ["skipped-test"])

    def test_a_js_title_holding_class_or_def_is_named_by_its_title(self):
        title = "adds the active class to the tab"
        for line in ('it("%s", () => {' % title, "test('def x then func y', () => {"):
            with self.subTest(line=line):
                self.assertEqual(temper_tamper.def_name(line), re.search(r"[\"'](.*?)[\"']", line).group(1))
        self.assertEqual(temper_tamper.def_name("    def test_a(self):"), "test_a")
        self.assertEqual(temper_tamper.def_name("func (s *S) TestX(t *testing.T) {"), "TestX")
        self.assertIn(title, temper_tamper.def_counts('it("%s", () => {\n  expect(1).toBe(1);\n});\n' % title))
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


UNIT_PY = (
    "import unittest\n\n\n"
    "def helper():\n    return 1\n\n\n"
    "class T(unittest.TestCase):\n"
    "    def test_a(self):\n"
    "        self.assertEqual(1, 1)\n"
    "        self.assertEqual(2, 2)\n\n"
    "    def test_b(self):\n"
    "        self.assertEqual(3, 3)\n"
)


class UnitIdentityTests(unittest.TestCase):
    """RV8.3: a flag's identity hashes its whole unit as it is at head, byte for byte;
    the loosened-threshold check judges a changed assertion against every candidate."""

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
        return [(f["kind"], f["test"], f["id"]) for f in self.flags(rel, base, head, **kw)]

    def test_issue_16_an_unchanged_test_keeps_its_ids_and_any_change_to_it_changes_them(self):
        rel = "tests/test_u.py"
        acked = UNIT_PY.replace("(1, 1)", "(1, 10)").replace("(2, 2)", "(2, 20)")
        first = self.ids(rel, UNIT_PY, acked)
        self.assertEqual([k[:2] for k in first], [("edited-assertion", "test_a")] * 2)
        self.assertEqual(first[0], first[1])  # flags of one kind in one unit share an identity
        # a later commit edits a different test in the same file: test_a's flags keep their ids
        other = self.ids(rel, UNIT_PY, acked.replace("(3, 3)", "(3, 30)"))
        self.assertEqual([k for k in other if k[1] == "test_a"], first)
        # adding an assertion inside test_a changes its unit: both flags get a new identity
        grown = self.ids(rel, UNIT_PY, acked.replace("(2, 20)\n", "(2, 20)\n        self.assertEqual(5, 5)\n"))
        self.assertEqual(len(grown), 2)
        self.assertFalse({k[2] for k in grown} & {k[2] for k in first})

    def test_re_indenting_an_acked_line_changes_its_identity(self):
        rel = "tests/test_u.py"
        acked = UNIT_PY.replace("(1, 1)", "(1, 10)")
        first = self.ids(rel, UNIT_PY, acked)
        nested = acked.replace("        self.assertEqual(1, 10)\n",
                               "        if True:\n            self.assertEqual(1, 10)\n")
        again = self.ids(rel, UNIT_PY, nested)
        self.assertEqual([k[:2] for k in again], [("edited-assertion", "test_a")])
        self.assertNotEqual(first[0][2], again[0][2])

    def test_moving_an_acked_edit_to_an_identical_line_changes_its_identity(self):
        rel = "tests/test_u.py"
        dup = UNIT_PY.replace("(1, 1)", "(2, 2)")
        first = self.ids(rel, dup, dup.replace("(2, 2)", "(2, 20)", 1))
        second = dup.replace("        self.assertEqual(2, 2)\n        self.assertEqual(2, 2)\n",
                             "        self.assertEqual(2, 2)\n        self.assertEqual(2, 20)\n")
        again = self.ids(rel, dup, second)
        self.assertEqual([k[:2] for k in again], [("edited-assertion", "test_a")])
        self.assertNotEqual(first[0][2], again[0][2])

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

    def test_a_coverage_threshold_flag_is_identified_by_the_whole_config_file(self):
        rel = "jest.config.js"
        base = "module.exports = {\n  coverageThreshold: {\n    global: {\n      branches: 80,\n" \
               "      lines: 90,\n    },\n  },\n};\n"
        lowered = base.replace("      branches: 80,\n", "      branches: Math.min(80, 70),\n")
        first = self.ids(rel, base, lowered)
        self.assertEqual([k[0] for k in first], ["loosened-threshold"])
        further = self.ids(rel, base, lowered.replace("70)", "60)"))
        other_key = self.ids(rel, base, lowered.replace("lines: 90", "lines: 95"))
        for later in (further, other_key):
            self.assertEqual([k[0] for k in later], ["loosened-threshold"])
            self.assertNotEqual(later[0][2], first[0][2])

    def test_a_package_json_test_script_moved_to_another_hunk_keeps_a_whole_file_identity(self):
        rel = "package.json"
        filler = "".join('    "dep%d": "1",\n' % i for i in range(12))
        base = '{\n  "scripts": {\n    "test": "jest"\n  },\n  "x": {\n' + filler + '    "y": "1"\n  }\n}\n'
        moved = base.replace('    "test": "jest"\n', '    "build": "tsc"\n').replace(
            '    "y": "1"\n', '    "y": "1"\n  },\n  "scripts2": {\n    "test": "jest --ci"\n')
        first = self.ids(rel, base, moved)
        self.assertEqual([k[0] for k in first], ["skipped-test"])
        later = self.ids(rel, base, moved.replace("jest --ci", "jest --ci --bail"))
        self.assertEqual([k[0] for k in later], ["skipped-test"])
        self.assertNotEqual(first[0][2], later[0][2])

    def test_a_decorator_change_above_a_test_or_a_marked_class_changes_the_identity(self):
        rel = "tests/test_s.py"
        base = "import pytest\n\n\n@pytest.mark.skipif(OLD, reason='x')\ndef test_a():\n    assert f() == 1\n"
        edited = base.replace("== 1", "== 2")
        first = self.ids(rel, base, edited)
        self.assertEqual([k[:2] for k in first], [("edited-assertion", "test_a")])
        skipped = self.ids(rel, base, edited.replace("@pytest.mark.skipif(OLD, reason='x')", "@pytest.mark.skip"))
        self.assertEqual(sorted(k[:2] for k in skipped),
                         [("edited-assertion", "test_a"), ("skipped-test", "test_a")])
        self.assertNotIn(first[0][2], [k[2] for k in skipped])
        # a class-level skip: its unit is the class it marks, whole
        cls = "import unittest\n\n\nclass C(unittest.TestCase):\n    def test_c(self):\n        self.assertTrue(f())\n"
        marked = cls.replace("class C", "@unittest.skip('later')\nclass C")
        one = self.ids(rel, cls, marked)
        self.assertEqual([k[0] for k in one], ["skipped-test"])
        self.assertEqual(one, self.ids(rel, cls, marked + "\n\ndef helper():\n    return 1\n"))
        self.assertNotEqual(one, self.ids(rel, cls, marked.replace("f())", "g())")))
        js = "describe('d', () => {\n  it('x', () => {\n    expect(f()).toBe(1);\n  });\n});\n"
        dskip = js.replace("describe(", "describe.skip(")
        skips = lambda head: [k for k in self.ids("web/d.test.js", js, head) if k[0] == "skipped-test"]
        one = skips(dskip)  # the describe line itself is shared code, flagged on its own
        self.assertEqual(len(one), 1)
        self.assertNotEqual(one, skips(dskip.replace("toBe(1)", "toBe(1); g()")))

    def test_two_tests_with_the_same_name_use_the_whole_file(self):
        rel = "tests/test_two.py"
        base = "def test_dup():\n    assert f() == 1\n\n\ndef test_dup():\n    assert g() == 1\n\n\n" \
               "def test_one():\n    assert h() == 1\n"
        unrelated = "\n\ndef test_new():\n    assert True\n"
        for old, new in (("f() == 1", "f() == 2"), ("g() == 1", "g() == 2"), ("h() == 1", "h() == 2")):
            with self.subTest(old):
                first = self.ids(rel, base, base.replace(old, new))
                later = self.ids(rel, base, base.replace(old, new) + unrelated)
                if old.startswith("h"):  # a single test: its own unit
                    self.assertEqual(first, later)
                else:  # either of two same-named tests: the whole file, so any change counts
                    self.assertNotEqual(first, later)

    def test_a_renamed_test_uses_the_whole_file(self):
        rel = "tests/test_u.py"
        renamed = UNIT_PY.replace("def test_a(", "def test_a2(")
        first = self.ids(rel, UNIT_PY, renamed)
        self.assertEqual([k[:2] for k in first], [("deleted-test", "test_a")])
        later = self.ids(rel, UNIT_PY, renamed.replace("(1, 1)", "(1, 10)"))
        self.assertEqual([k[:2] for k in later], [("deleted-test", "test_a")])
        self.assertNotEqual(first, later)

    def test_a_unit_moved_unchanged_within_its_file_keeps_its_identity(self):
        rel = "tests/test_m.py"
        big = "    def test_b(self):\n" + "".join("        self.assertTrue(b%d())\n" % i for i in range(8)) + "\n"
        small = "    def test_a(self):\n        self.assertEqual(1, 1)\n\n"
        head = "import unittest\n\n\nclass M(unittest.TestCase):\n"
        base = head + small + big
        edited = small.replace("(1, 1)", "(1, 10)")
        first = self.ids(rel, base, head + edited + big)
        moved = self.ids(rel, base, head + big + edited)
        self.assertEqual([k[:2] for k in first], [("edited-assertion", "test_a")])
        self.assertEqual(first, moved)

    def test_identities_differ_from_the_earlier_line_based_ones(self):
        import hashlib
        rel = "tests/test_u.py"
        flag = self.flags(rel, UNIT_PY, UNIT_PY.replace("(1, 1)", "(1, 10)"))[0]
        old_text = "        self.assertEqual(1, 1)\n        self.assertEqual(1, 10)"
        parts = ("edited-assertion", rel, "test_a", " ".join(old_text.split()), "T")
        line_based = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:16]
        self.assertNotEqual(flag["id"], line_based)
        self.assertRegex(flag["id"], r"^[0-9a-f]{16}$")

    # --- review round 1 ------------------------------------------------------

    def raw_ids(self, rel, base, head, **kw):
        """Like ids, for byte contents; head None deletes the file."""
        path = os.path.join(self.repo, rel)
        _git(self.repo, "config", "core.autocrlf", "false")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(base)
        base_sha = commit(self.repo)
        if head is None:
            os.remove(path)
        else:
            with open(path, "wb") as fh:
                fh.write(head)
        commit(self.repo)
        flags = temper_tamper.scan(self.repo, base_sha, "HEAD", **kw)["flags"]
        _git(self.repo, "reset", "-q", "--hard", self.start)
        return [(f["kind"], f["test"], f["id"]) for f in flags]

    def test_removed_task_headings_and_a_deleted_plan_have_distinct_identities(self):
        rel = "docs/temper/plans/p.md"
        one, two = PLAN_OLD, PLAN_OLD.replace("Task 1: x", "Task 2: y")
        found = [self.raw_ids(rel, (one + two).encode(), head)
                 for head in (two.encode(), one.encode(), None)]
        self.assertEqual([[k[0] for k in ids] for ids in found], [["edited-acceptance"]] * 3)
        self.assertEqual(len({ids[0][2] for ids in found}), 3)

    def test_the_acceptance_unit_is_the_whole_heading_and_the_commands_as_written(self):
        rel = "docs/temper/plans/p.md"
        edited = PLAN_OLD.replace("tests.test_x", "tests.test_other")
        first = self.ids(rel, PLAN_OLD, edited)
        self.assertEqual([k[0] for k in first], ["edited-acceptance"])
        for later in (edited.replace("Task 1: x", "Task 1: other"), edited.replace("  python3", "    python3")):
            with self.subTest(later=later):
                again = self.ids(rel, PLAN_OLD, later)
                self.assertEqual([k[0] for k in again], ["edited-acceptance"])
                self.assertNotEqual(first, again)
        self.assertEqual(first, self.ids(rel, PLAN_OLD, edited + "\nA note outside the unit.\n"))

    def test_units_are_the_files_raw_bytes(self):
        rel = "tests/test_l1.py"
        base = b"# -*- coding: latin-1 -*-\ndef test_a():\n    x = '\xe9'\n    assert f(x) == 1\n"
        edited = base.replace(b"== 1", b"== 2")
        first = self.raw_ids(rel, base, edited)
        self.assertEqual([k[:2] for k in first], [("edited-assertion", "test_a")])
        for what, later in (("byte", edited.replace(b"\xe9", b"\xfc")), ("crlf", edited.replace(b"'\n", b"'\r\n"))):
            with self.subTest(what):
                again = self.raw_ids(rel, base, later)
                self.assertEqual([k[:2] for k in again], [("edited-assertion", "test_a")])
                self.assertNotEqual(first, again)
        shared = b"def test_a():\n    assert f()\n\n\nNAME = '\xe9'\nSIZE = 1\n"
        one = self.raw_ids(rel, shared, shared.replace(b"SIZE = 1", b"SIZE = 2"))
        two = self.raw_ids(rel, shared.replace(b"\xe9", b"\xfc"),
                           shared.replace(b"\xe9", b"\xfc").replace(b"SIZE = 1", b"SIZE = 2"))
        self.assertEqual([k[0] for k in one + two], ["shared-test-code"] * 2)
        self.assertNotEqual(one, two)

    def test_every_decorator_of_a_test_in_a_file_that_does_not_parse_is_in_its_unit(self):
        rel = "tests/test_py2.py"
        head = "class T(Base):\n    def test_z(self):\n        print 'x'\n\n"
        tail = "    def test_a(self):\n        self.assertEqual(f(), 1)\n"
        multi = "    @pytest.mark.skipif(\n        OLD,\n        reason='x'\n    )\n"
        noted = "    @slow\n    # why it is slow\n"
        for what, above, later in (("multi-line", multi, multi.replace("OLD,\n", "OLD,\n        True,\n")),
                                   ("comment between", noted, "    @other\n" + noted),
                                   ("both", multi + noted, multi.replace("OLD", "NEW") + noted)):
            with self.subTest(what):
                base = head + above + tail
                first = self.ids(rel, base, base.replace("f(), 1", "f(), 2"))
                self.assertEqual([k[:2] for k in first], [("edited-assertion", "test_a")])
                again = self.ids(rel, base, (head + later + tail).replace("f(), 1", "f(), 2"))
                edits = [k for k in again if k[0] == "edited-assertion"]
                self.assertEqual([k[1] for k in edits], ["test_a"])
                self.assertNotEqual(first, edits)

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
                ("in the same test, after", "tests/test_d.py", a, a.replace("5)", "50)") + "    assertLess(t, 5)\n"),
                ("in the same test, before", "tests/test_d.py", a,
                 a.replace("    assertLess(t, 5)\n", "    assertLess(t, 5)\n    assertLess(t, 50)\n")),
                ("swapped places", "tests/test_d.py", a + "    assertLess(t, 9)\n",
                 a.replace("5)", "8)") + "    assertLess(t, 5)\n"),
                ("last line of a multi-line one", "tests/test_d.py", multi,
                 multi.replace("5)", "50)") + "    assertLess(\n        u,\n        5)\n"),
                ("in shared code", "tests/helpers.py", "def check(t):\n    assertLess(t, 5)\n",
                 "def check(t):\n    assertLess(t, 50)\n\n\ndef more(t):\n    assertLess(t, 5)\n"),
                ("where tests can't be named", "tests/a.rs", rs,
                 rs.replace("< 5", "< 50") + "\n" + rs.replace("a()", "n()"))):
            with self.subTest(what):
                flags = self.flags(rel, base, head, test_changes=tc(rewrite=[rel + "::test_a"]))
                self.assertEqual([f["kind"] for f in flags], ["loosened-threshold"])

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
        self.assertEqual([k[:2] for k in self.ids(rel, base, head)], [("deleted-test", "test_o")])
        self.assertEqual(self.ids(rel, base, head, test_changes=tc(delete=[rel + "::test_o"])), [])

    def test_the_shared_code_unit_is_every_line_outside_tests(self):
        rel = "tests/test_u.py"
        edited = UNIT_PY.replace("    return 1\n", "    return 2\n")
        shared = lambda head: [k for k in self.ids(rel, UNIT_PY, head) if k[0] == "shared-test-code"]
        first = shared(edited)
        self.assertEqual(len(first), 1)
        self.assertEqual(first, shared(edited.replace("(3, 3)", "(3, 30)")))  # only a test changed
        for what, later in (("an added line", edited.replace("import unittest\n", "import unittest\nimport os\n")),
                            ("the same line", edited.replace("return 2", "return 3")),
                            ("whitespace", edited.replace("return 2", "return  2"))):
            with self.subTest(what):
                again = shared(later)
                self.assertEqual(len(again), 1)
                self.assertNotEqual(first, again)


if __name__ == "__main__":
    unittest.main()
