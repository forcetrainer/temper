import contextlib
import io
import os
import shutil
import tempfile
import unittest

from scripts import temper_lint
from tests.helpers import temp_git_repo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIX = os.path.join(ROOT, "tests", "fixtures", "specs")


def fx(name):
    return os.path.join(FIX, name)


def has(items, *needles):
    return any(all(n in i for n in needles) for i in items)


class ErrorTests(unittest.TestCase):
    def test_clean_fixture_has_no_errors_or_warnings(self):
        self.assertEqual(temper_lint.lint(fx("clean")), ([], []))

    def test_broken_link(self):
        errors, _ = temper_lint.lint(fx("broken_link"))
        self.assertTrue(has(errors, "broken link", "gone.md"), errors)

    def test_spec_missing_from_index(self):
        errors, _ = temper_lint.lint(fx("missing_from_index"))
        self.assertTrue(has(errors, "b.md", "not listed in index.md"), errors)

    def test_two_specs_owning_one_path(self):
        errors, _ = temper_lint.lint(fx("overlap"))
        self.assertTrue(has(errors, "may own the same path"), errors)

    def test_exclusion_resolves_overlap(self):
        errors, _ = temper_lint.lint(fx("overlap_excluded"))
        self.assertEqual(errors, [])

    def test_same_rule_sentence_in_two_specs(self):
        errors, _ = temper_lint.lint(fx("duplicate_rule"))
        self.assertTrue(has(errors, "rule stated in more than one spec"), errors)

    def test_missing_owns_header(self):
        errors, _ = temper_lint.lint(fx("no_owns"))
        self.assertTrue(has(errors, "b.md", "Owns"), errors)

    def test_index_and_glossary_need_no_owns(self):
        errors, _ = temper_lint.lint(fx("clean"))
        self.assertFalse(has(errors, "index.md"))
        self.assertFalse(has(errors, "GLOSSARY.md"))

    def test_index_table_disagreeing_with_header(self):
        errors, _ = temper_lint.lint(fx("index_mismatch"))
        self.assertTrue(has(errors, "b.md", "disagrees with index.md"), errors)


class WarningTests(unittest.TestCase):
    def test_unowned_code_path(self):
        with temp_git_repo() as repo:
            os.makedirs(os.path.join(repo, "lib"))
            with open(os.path.join(repo, "lib", "stray.py"), "w") as fh:
                fh.write("x = 1\n")
            errors, warnings = temper_lint.lint(fx("clean"), repo=repo)
        self.assertEqual(errors, [])
        self.assertTrue(has(warnings, "lib/stray.py", "no spec owns"), warnings)

    def test_owned_path_not_warned(self):
        with temp_git_repo() as repo:
            os.makedirs(os.path.join(repo, "src", "a"))
            with open(os.path.join(repo, "src", "a", "m.py"), "w") as fh:
                fh.write("x = 1\n")
            _, warnings = temper_lint.lint(fx("clean"), repo=repo)
        self.assertFalse(has(warnings, "src/a/m.py"))

    def test_long_spec_warns_only(self):
        tmp = tempfile.mkdtemp(prefix="temper-lint-")
        try:
            dest = os.path.join(tmp, "specs")
            shutil.copytree(fx("clean"), dest)
            with open(os.path.join(dest, "a.md"), "a") as fh:
                fh.write("\n" * 520)
            errors, warnings = temper_lint.lint(dest)
        finally:
            shutil.rmtree(tmp)
        self.assertEqual(errors, [])
        self.assertTrue(has(warnings, "a.md", "lines"), warnings)

    def test_legacy_overlap_is_warning(self):
        errors, warnings = temper_lint.lint(fx("legacy_overlap"))
        self.assertEqual(errors, [])
        self.assertTrue(has(warnings, "may own the same path"), warnings)

    def test_undefined_glossary_term(self):
        errors, warnings = temper_lint.lint(fx("undefined_term"))
        self.assertEqual(errors, [])
        self.assertTrue(has(warnings, "Frobnicator", "GLOSSARY.md"), warnings)

    def test_defined_term_not_warned(self):
        _, warnings = temper_lint.lint(fx("clean"))
        self.assertFalse(has(warnings, "Widget"))


class OwnerTests(unittest.TestCase):
    def test_owner_and_one_hop(self):
        owner, linked = temper_lint.find_owner(fx("clean"), "src/b/deep/x.py")
        self.assertEqual(owner.name, "b.md")
        self.assertEqual([s.name for s in linked], ["a.md"])

    def test_owner_respects_exclusions(self):
        owner, _ = temper_lint.find_owner(fx("overlap_excluded"), "src/b/x.py")
        self.assertEqual(owner.name, "b.md")
        owner, _ = temper_lint.find_owner(fx("overlap_excluded"), "src/c.py")
        self.assertEqual(owner.name, "a.md")

    def test_owner_none(self):
        owner, linked = temper_lint.find_owner(fx("clean"), "elsewhere/x.py")
        self.assertIsNone(owner)
        self.assertEqual(linked, [])

    def test_cli_owner_output(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = temper_lint.main(["owner", "src/b/x.py", "--specs", fx("clean")])
        self.assertEqual(code, 0)
        out = buf.getvalue()
        self.assertIn("b.md", out)
        self.assertIn("linked", out)
        self.assertIn("a.md", out)

    def test_cli_exit_codes(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(temper_lint.main([fx("clean")]), 0)
            self.assertEqual(temper_lint.main([fx("overlap")]), 1)


def spec_dir(files):
    """Write {name: text} into a temp dir; the caller removes it."""
    d = tempfile.mkdtemp(prefix="temper-lint-")
    for name, text in files.items():
        full = os.path.join(d, name)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as fh:
            fh.write(text)
    return d


PATHS = {}


def sp(name, paths, body="", extra=""):
    PATHS[name] = paths
    return f"# {name}\n\n**Owns:** x. **Paths:** {paths}.\n{extra}\n\n## R1. Rule\n\n{body}\n"


def idx(*names):
    rows = "".join(f"| [{n}]({n}.md) | r | {PATHS[n]} |\n" for n in names)
    return f"# index\n\n| Spec | Rules | Paths |\n|---|---|---|\n{rows}"


class Dir:
    def __init__(self, files):
        self.files = files

    def __enter__(self):
        self.path = spec_dir(self.files)
        return self.path

    def __exit__(self, *a):
        shutil.rmtree(self.path)


def lint_two(pa, pb, **kw):
    # the index table paths column is not compared here: write rows from headers
    files = {
        "a.md": sp("a", pa), "b.md": sp("b", pb),
        "GLOSSARY.md": "# G\n",
        "index.md": ("# index\n\n| Spec | Rules | Paths |\n|---|---|---|\n"
                     f"| [a](a.md) | r | {pa} |\n| [b](b.md) | r | {pb} |\n"),
    }
    with Dir(files) as d:
        return temper_lint.lint(d, **kw)


class GlobOverlapTests(unittest.TestCase):
    def test_wildcard_file_glob_vs_dir_glob(self):
        errors, _ = lint_two("`src/**/*.md`", "`src/skills/**`")
        self.assertTrue(has(errors, "may own the same path"), errors)

    def test_recursive_extension_vs_dir(self):
        errors, _ = lint_two("`**/*.py`", "`src/**`")
        self.assertTrue(has(errors, "may own the same path"), errors)

    def test_disjoint_globs_do_not_overlap(self):
        for pa, pb in [("`src/**/*.md`", "`lib/**`"), ("`src/*.py`", "`src/*.md`"),
                       ("`scripts/a.py`", "`scripts/b.py`")]:
            errors, _ = lint_two(pa, pb)
            self.assertEqual(errors, [], (pa, pb))

    def test_every_pair_reported(self):
        files = {n + ".md": sp(n, "`src/**`") for n in "abc"}
        files["GLOSSARY.md"] = "# G\n"
        files["index.md"] = idx("a", "b", "c")
        with Dir(files) as d:
            errors, _ = temper_lint.lint(d)
        self.assertEqual(len([e for e in errors if "may own the same path" in e]), 3)

    def test_exclusion_covering_the_overlap_excuses_it(self):
        errors, _ = lint_two("`src/**`, `!src/b/**`", "`src/b/**`")
        self.assertEqual(errors, [])

    def test_bare_dir_exclusion_covers_contents(self):
        errors, _ = lint_two("`src/**`, `!src/b`", "`src/b/**`")
        self.assertEqual(errors, [])
        a = type("S", (), {"globs": ["src/**", "!src/b"]})
        self.assertTrue(temper_lint.owns(a, "src/c/x.py"))
        self.assertFalse(temper_lint.owns(a, "src/b/deep/x.py"))


class RepoFilesTests(unittest.TestCase):
    def _repo(self, repo, files):
        for f, text in files.items():
            full = os.path.join(repo, f)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as fh:
                fh.write(text)

    def test_source_markdown_checked_gitignore_and_docs_honoured(self):
        with temp_git_repo() as repo:
            self._repo(repo, {
                "src/skills/x/SKILL.md": "x\n", "docs/guide/g.md": "x\n",
                "build/out.txt": "x\n", ".gitignore": "ignored/\n",
                "ignored/y.py": "x\n", "src/build/deep.py": "x\n"})
            files = temper_lint.repo_files(repo, "docs/temper/specs")
        self.assertIn("src/skills/x/SKILL.md", files)
        self.assertIn("src/build/deep.py", files)  # SKIP_DIRS only at the root
        self.assertNotIn("docs/guide/g.md", files)
        self.assertNotIn("ignored/y.py", files)

    def test_walk_fallback_skips_root_dirs_only(self):
        tmp = tempfile.mkdtemp(prefix="temper-lint-")
        try:
            self._repo(tmp, {"build/o.txt": "x", "src/build/k.py": "x", "src/a.md": "x"})
            files = temper_lint.repo_files(tmp)
        finally:
            shutil.rmtree(tmp)
        self.assertNotIn("build/o.txt", files)
        self.assertIn("src/build/k.py", files)
        self.assertIn("src/a.md", files)


class LinkResolutionTests(unittest.TestCase):
    def test_index_links_resolved_not_text_matched(self):
        files = {
            "a.md": sp("a", "`x/**`"), "GLOSSARY.md": "# G\n",
            "index.md": "# index\n\n| [a](./a.md) | r | `x/**` |\n",
        }
        with Dir(files) as d:
            errors, _ = temper_lint.lint(d)
        self.assertEqual(errors, [])
        files["index.md"] = "# index\n\nsee [other](../elsewhere/a.md)\n"
        with Dir(files) as d:
            errors, _ = temper_lint.lint(d)
        self.assertTrue(has(errors, "not listed in index.md"), errors)

    def test_links_header_with_dot_slash_found_by_owner(self):
        files = {
            "a.md": sp("a", "`x/**`", extra="**Links:** [b](./b.md)."),
            "b.md": sp("b", "`y/**`"), "GLOSSARY.md": "# G\n", "index.md": idx("a", "b"),
        }
        with Dir(files) as d:
            owner, linked = temper_lint.find_owner(d, "x/f.py")
        self.assertEqual([s.name for s in linked], ["b.md"])

    def test_link_in_inline_code_not_checked(self):
        files = {"a.md": sp("a", "`x/**`", body="Write `[t](nowhere.md)` like so."),
                 "GLOSSARY.md": "# G\n", "index.md": idx("a")}
        with Dir(files) as d:
            errors, _ = temper_lint.lint(d)
        self.assertEqual(errors, [])


class OwnerPathTests(unittest.TestCase):
    def test_absolute_and_dotdot_paths(self):
        specs = os.path.join(ROOT, "docs", "temper", "specs")
        o, _ = temper_lint.find_owner(specs, os.path.join(ROOT, "scripts", "temper_lint.py"))
        self.assertEqual(o.name, "docs-model.md")
        prev = os.getcwd()
        os.chdir(os.path.join(ROOT, "tests"))
        try:
            o, _ = temper_lint.find_owner(specs, "../scripts/temper_lint.py")
        finally:
            os.chdir(prev)
        self.assertEqual(o.name, "docs-model.md")

    def test_ambiguous_owner_prints_all(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = temper_lint.main(["owner", "src/b/x.py", "--specs", fx("legacy_overlap")])
        out = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("ambiguous", out)
        self.assertEqual(out.count("owner:"), 2)


class HeaderAndGlossaryTests(unittest.TestCase):
    def test_legacy_only_as_header_field(self):
        prose = {"a.md": sp("a", "`src/**`", body="Notes say legacy: true here."),
                 "b.md": sp("b", "`src/b/**`", body="Also legacy: true in prose."),
                 "GLOSSARY.md": "# G\n", "index.md": idx("a", "b")}
        with Dir(prose) as d:
            errors, _ = temper_lint.lint(d)
        self.assertTrue(has(errors, "may own the same path"), errors)
        for form in ("legacy: true", "**Legacy:** true"):
            files = dict(prose, **{
                "a.md": sp("a", "`src/**`", extra=form),
                "b.md": sp("b", "`src/b/**`", extra=form)})
            with Dir(files) as d:
                errors, warnings = temper_lint.lint(d)
            self.assertEqual(errors, [], form)
            self.assertTrue(has(warnings, "may own the same path"), form)

    def test_legacy_inline_in_owns_line_but_not_in_prose(self):
        def mk(extra_a, extra_b):
            return {"a.md": sp("a", "`src/**`") .replace("`src/**`.", "`src/**`." + extra_a),
                    "b.md": sp("b", "`src/b/**`").replace("`src/b/**`.", "`src/b/**`." + extra_b),
                    "GLOSSARY.md": "# G\n", "index.md": idx("a", "b")}
        with Dir(mk(" legacy: true", " legacy: true")) as d:
            errors, warnings = temper_lint.lint(d)
        self.assertEqual(errors, [])
        self.assertTrue(has(warnings, "may own the same path"))
        with Dir(mk(" Not legacy: true", " Not legacy: true")) as d:
            errors, _ = temper_lint.lint(d)
        self.assertTrue(has(errors, "may own the same path"), errors)

    def test_bold_emphasis_is_not_a_glossary_warning(self):
        body = "The **Frobnicator** must be blue in every release build."
        files = {"a.md": sp("a", "`a/**`", body=body), "b.md": sp("b", "`b/**`", body=body + " Also."),
                 "GLOSSARY.md": "# G\n", "index.md": idx("a", "b")}
        with Dir(files) as d:
            _, warnings = temper_lint.lint(d)
        self.assertFalse(has(warnings, "Frobnicator"), warnings)

    def test_as_built_block_exempt_from_duplicate_rules(self):
        rule = "The gadget must be green in every release build."
        files = {"a.md": sp("a", "`a/**`", body=rule),
                 "b.md": sp("b", "`b/**`", body=f"<!-- as-built -->\n{rule}\n<!-- /as-built -->"),
                 "GLOSSARY.md": "# G\n", "index.md": idx("a", "b")}
        with Dir(files) as d:
            errors, _ = temper_lint.lint(d)
        self.assertEqual(errors, [])


class OwnSpecsTest(unittest.TestCase):
    def test_temper_specs_have_no_errors(self):
        errors, _ = temper_lint.lint(os.path.join(ROOT, "docs", "temper", "specs"))
        self.assertEqual(errors, [])

    def test_temper_specs_have_no_glossary_noise(self):
        _, warnings = temper_lint.lint(os.path.join(ROOT, "docs", "temper", "specs"))
        self.assertEqual([w for w in warnings if "GLOSSARY" in w], [])


if __name__ == "__main__":
    unittest.main()
