import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import temper_lint  # noqa: E402
import temper_preflight as pf  # noqa: E402
import temper_setup as ts  # noqa: E402
from helpers import temp_git_repo  # noqa: E402

LEVELS = ["low", "medium", "high", "xhigh"]
CATALOG = {"models": [{"slug": s, "visibility": "list",
                       "supported_reasoning_levels": [{"effort": e} for e in LEVELS]}
                      for s in ("gpt-6-sol", "gpt-6.2-sol", "gpt-6-luna")]}

FORGE_SPEC = """---
system: execution
supersedes:
  - archive/specs/old.md
---

# Execution

How a plan is executed.

## Details

Body text stays.
"""


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True).stdout


def write(repo, rel, text):
    path = os.path.join(repo, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def read(repo, rel):
    with open(os.path.join(repo, rel), encoding="utf-8") as fh:
        return fh.read()


def ok(repo, args, timeout=None):
    return 0, "", ""


def fake_which(name):
    return "/usr/bin/" + name


def run_setup(repo, harness="claude-code", **kw):
    plan = ts.make_plan(repo, harness, **kw)
    ts.apply_plan(repo, plan)
    return plan


class Scaffold(unittest.TestCase):
    def test_empty_repo_gets_docs_root_ignore_rule_and_security_seed(self):
        with temp_git_repo() as repo:
            plan = run_setup(repo)
            self.assertEqual(plan["mode"], "scaffold")
            for rel in ("docs/temper/specs/index.md", "docs/temper/specs/GLOSSARY.md",
                        "docs/temper/plans/.gitkeep", "docs/temper/constraints.md",
                        "docs/temper/security.md", "temper.toml"):
                self.assertTrue(os.path.exists(os.path.join(repo, rel)), rel)
            sec = read(repo, "docs/temper/security.md")
            for head in ("## Sensitive paths", "## Approval classes", "## Precedents"):
                self.assertIn(head, sec)
            self.assertIn("migrations", sec)
            git(repo, "check-ignore", "-q", ".temper/runs/x/live.jsonl")
            errors, _ = temper_lint.lint(os.path.join(repo, "docs/temper/specs"))
            self.assertEqual(errors, [])

    def test_scaffold_commits_nothing_and_rerun_adds_nothing(self):
        with temp_git_repo() as repo:
            before = git(repo, "rev-list", "--count", "HEAD")
            run_setup(repo)
            self.assertEqual(git(repo, "rev-list", "--count", "HEAD"), before)
            again = ts.make_plan(repo, "claude-code")
            self.assertEqual(again["adds"], {})
            self.assertFalse(again["append_ignore"])

    def test_detects_test_command_and_ci_and_records_them(self):
        with temp_git_repo() as repo:
            write(repo, "tests/test_a.py", "")
            write(repo, ".github/workflows/ci.yml", "on: push\n")
            run_setup(repo)
            cfg = read(repo, "temper.toml")
            self.assertIn('test_command = "python3 -m unittest discover -s tests"', cfg)
            self.assertIn(".github/workflows/ci.yml", cfg)

    def test_existing_files_are_never_overwritten(self):
        with temp_git_repo() as repo:
            write(repo, "docs/temper/security.md", "mine\n")
            run_setup(repo)
            self.assertEqual(read(repo, "docs/temper/security.md"), "mine\n")


    def test_brief_works_on_a_freshly_scaffolded_repo(self):
        import temper_brief
        import temper_memory
        with temp_git_repo() as repo:
            run_setup(repo)
            path = os.path.join(repo, "docs/temper/constraints.md")
            self.assertEqual(temper_memory.load_constraints(path), [])
            self.assertEqual(temper_memory.check_constraints(path), [])
            write(repo, "docs/temper/specs/alpha.md",
                  "# alpha\n\n**Owns:** alpha things. **Paths:** `src/alpha/**`.\n\n## AL1. First\n\nIt works.\n")
            write(repo, "docs/temper/plans/plan.md",
                  "# Plan: fresh\n\n## Task 1: First\n\n- **Goal:** build it\n- **Spec:** [alpha#AL1]\n"
                  "- **Files:** `src/alpha/one.py`\n- **Tests:** it works\n- **Acceptance:**\n  ```\n"
                  "  python3 -c \"pass\"\n  ```\n- **Tier:** standard (fixture)\n- **Depends:** none\n\n"
                  "## Decisions made while planning\n\n- none\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "scaffold, spec and plan")
            res = temper_brief.brief_for_task(repo, "docs/temper/plans/plan.md", 1)
            self.assertEqual(res["constraints"], [])
            self.assertIn("## Constraints\n\nNone recorded.", res["text"])


class Adopt(unittest.TestCase):
    def forge_repo(self, repo):
        write(repo, "docs/forge/specs/execution.md", FORGE_SPEC)
        write(repo, "docs/forge/plans/p.md", "plan\n")
        write(repo, ".gitignore", "node_modules/\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "forge docs")

    def test_adopt_keeps_forge_docs_adds_only_in_one_commit(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            before = git(repo, "rev-list", "--count", "HEAD")
            plan = run_setup(repo)
            self.assertEqual(plan["mode"], "adopt")
            self.assertEqual(int(git(repo, "rev-list", "--count", "HEAD")), int(before) + 1)
            self.assertEqual(git(repo, "status", "--porcelain"), "")
            # additive only: no deleted lines anywhere in the commit
            numstat = git(repo, "show", "--numstat", "--format=", "HEAD").splitlines()
            self.assertTrue(numstat)
            for line in numstat:
                self.assertEqual(line.split("\t")[1], "0", line)
            self.assertEqual(read(repo, "docs/forge/plans/p.md"), "plan\n")
            spec = read(repo, "docs/forge/specs/execution.md")
            self.assertTrue(spec.startswith(FORGE_SPEC.split("# Execution")[0]))
            self.assertIn("## Details\n\nBody text stays.", spec)
            self.assertIn("legacy: true", spec)
            self.assertIn("**Owns:**", spec)
            self.assertIn("docs/forge", read(repo, "temper.toml"))
            self.assertTrue(os.path.exists(os.path.join(repo, "docs/forge/security.md")))
            self.assertIn("node_modules/", read(repo, ".gitignore"))
            s = temper_lint.Spec(os.path.join(repo, "docs/forge/specs/execution.md"), spec)
            self.assertTrue(s.legacy)
            errors, _ = temper_lint.lint(os.path.join(repo, "docs/forge/specs"))
            self.assertEqual(errors, [])

    def test_adopted_front_matter_still_passes_forge_grammar(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            run_setup(repo)
            head = read(repo, "docs/forge/specs/execution.md").split("---")[1]
            self.assertEqual(head, FORGE_SPEC.split("---")[1])

    def test_apply_refuses_to_commit_adoption_on_the_default_branch(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            before = git(repo, "rev-parse", "HEAD")
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                rc = ts.main(["apply", "--repo", repo, "--harness", "claude-code"])
            self.assertEqual(rc, 2)
            self.assertIn("default branch", err.getvalue())
            self.assertIn("git switch -c temper/setup", err.getvalue())
            self.assertEqual(git(repo, "rev-parse", "HEAD"), before)
            self.assertEqual(git(repo, "status", "--porcelain"), "")  # nothing written
            self.assertFalse(os.path.exists(os.path.join(repo, "temper.toml")))
            # origin's default decides when there is one
            git(repo, "switch", "-q", "-c", "trunk")
            git(repo, "update-ref", "refs/remotes/origin/trunk", "HEAD")
            git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
            with self.assertRaises(ts.SetupError):
                ts.check_commit_branch(repo, ts.make_plan(repo, "claude-code"))

    def test_adoption_on_its_own_branch_commits_there(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            default = git(repo, "symbolic-ref", "--short", "HEAD").strip()
            before = git(repo, "rev-parse", "HEAD")
            git(repo, "switch", "-q", "-c", "temper/setup")
            plan = ts.make_plan(repo, "claude-code")
            ts.check_commit_branch(repo, plan)
            ts.apply_plan(repo, plan)
            self.assertEqual(git(repo, "rev-parse", default), before)  # the default branch is untouched
            self.assertEqual(git(repo, "log", "-1", "--format=%s").strip(),
                             "docs: adopt temper (adds only; specs marked legacy)")

    def test_scaffold_commits_nothing_so_the_default_branch_is_fine(self):
        with temp_git_repo() as repo:
            ts.check_commit_branch(repo, ts.make_plan(repo, "claude-code"))

    def test_refuses_while_a_forge_run_is_in_progress(self):
        for status in ("running", None, "something-new"):
            with temp_git_repo() as repo:
                self.forge_repo(repo)
                data = {} if status is None else {"status": status}
                write(repo, ".forge/.gitignore", "*\n")
                write(repo, ".forge/runs/20261210/run.json", json.dumps(data))
                with self.assertRaises(ts.SetupError) as cm:
                    ts.make_plan(repo, "claude-code")
                self.assertIn("forge run is in progress", str(cm.exception))
                self.assertIn("re-run setup", str(cm.exception))

    def test_finished_forge_run_does_not_block(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            write(repo, ".forge/.gitignore", "*\n")  # forge's self-ignoring run dir
            write(repo, ".forge/runs/20261210/run.json", json.dumps({"status": "passed"}))
            self.assertEqual(ts.make_plan(repo, "claude-code")["mode"], "adopt")

    def test_refuses_on_dirty_tree(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            write(repo, "stray.txt", "x")
            with self.assertRaises(ts.SetupError) as cm:
                ts.make_plan(repo, "claude-code")
            self.assertIn("uncommitted", str(cm.exception))


import re  # noqa: E402


def forge_lint_rules(repo):
    """Forge's living-spec rules (scripts/forge_lint.py lint_living_spec / lint_spec_corpus),
    encoded here so the test does not need a forge checkout: every top-level
    docs/forge/specs/*.md has no YYYY-MM-DD- prefix, opens with a `---` block that holds only
    `system:` and `supersedes:` (list) keys, and `system` equals the file stem."""
    defects = []
    d = os.path.join(repo, "docs", "forge", "specs")
    for name in sorted(os.listdir(d)):
        if not name.endswith(".md"):
            continue
        stem = name[:-3]
        if re.match(r"^\d{4}-\d{2}-\d{2}-", name):
            defects.append(name + ": dated")
        lines = read(repo, "docs/forge/specs/" + name).split("\n")
        system = None
        if lines[0] == "---":
            i = 1
            while i < len(lines) and lines[i] != "---":
                raw = lines[i]
                if raw.strip():
                    m = re.match(r"^(system|supersedes):\s*(.*)$", raw)
                    if not m and not re.match(r"^  - \S", raw):
                        defects.append("%s: bad frontmatter line %r" % (name, raw))
                    elif m and m.group(1) == "system":
                        system = m.group(2).strip()
                i += 1
            if i >= len(lines):
                defects.append(name + ": unterminated")
        if system is None:
            defects.append(name + ": no system")
        elif system != stem:
            defects.append(name + ": system disagrees with stem")
    return defects


class AdoptFixes(unittest.TestCase):
    forge_repo = Adopt.forge_repo

    def test_adopted_tree_passes_forge_lint_rules(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            self.assertEqual(forge_lint_rules(repo), [])
            run_setup(repo)
            self.assertEqual(forge_lint_rules(repo), [])
            self.assertTrue(read(repo, "docs/forge/specs/index.md").startswith("---\nsystem: index\n---\n"))
            self.assertTrue(read(repo, "docs/forge/specs/GLOSSARY.md").startswith("---\nsystem: GLOSSARY\n---\n"))
            errors, _ = temper_lint.lint(os.path.join(repo, "docs/forge/specs"))
            self.assertEqual(errors, [])

    def test_rerun_after_adopt_is_a_noop(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            run_setup(repo)
            head = git(repo, "rev-parse", "HEAD")
            plan = ts.make_plan(repo, "claude-code")
            self.assertIn("nothing to add", ts.format_plan(plan))
            self.assertEqual(ts.apply_plan(repo, plan), [])
            self.assertEqual(git(repo, "rev-parse", "HEAD"), head)

    def test_adoption_commit_holds_exactly_the_added_files(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            plan = run_setup(repo)
            names = set(git(repo, "show", "--name-only", "--format=", "HEAD").split())
            self.assertEqual(names, set(plan["adds"]) | set(plan["edits"]) | {".gitignore"})

    def test_nested_specs_are_marked_and_indexed(self):
        with temp_git_repo() as repo:
            write(repo, "docs/forge/specs/execution.md", FORGE_SPEC)
            write(repo, "docs/forge/specs/sub/deep.md", "# Deep\n\n## Body\n\nx\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "x")
            run_setup(repo)
            self.assertIn("legacy: true", read(repo, "docs/forge/specs/sub/deep.md"))
            self.assertIn("(sub/deep.md)", read(repo, "docs/forge/specs/index.md"))

    def test_ignored_file_to_commit_errors_before_writing(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            write(repo, ".gitignore", "node_modules/\nsecurity.md\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "ignore")
            with self.assertRaises(ts.SetupError) as cm:
                ts.make_plan(repo, "claude-code")
            self.assertIn(".gitignore", str(cm.exception))
            self.assertIn("security.md", str(cm.exception))
            self.assertFalse(os.path.exists(os.path.join(repo, "temper.toml")))

    def test_commit_error_includes_git_output(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            hook = os.path.join(repo, ".git", "hooks", "pre-commit")
            write(repo, ".git/hooks/pre-commit", "#!/bin/sh\necho HOOK-SAYS-NO\necho hook-err >&2\nexit 1\n")
            os.chmod(hook, 0o755)
            with self.assertRaises(ts.SetupError) as cm:
                run_setup(repo)
            self.assertIn("HOOK-SAYS-NO", str(cm.exception))


LONG_RULE = " ".join(["word%d" % i for i in range(32)])  # 32 words, over the 30-word rule budget

ADOPT_SPEC = """# Execution

How a plan is executed.

## EX1. Runs

A run executes a plan, EX1-MARK.
"""

ADOPT_PLAN = """# Plan: adopted

## Task 1: Run it

- **Goal:** build the run
- **Spec:** [execution#EX1]
- **Files:** `src/run.py`
- **Tests:** it runs
- **Acceptance:**
  ```
  python3 -c "pass"
  ```
- **Tier:** standard (fixture)
- **Depends:** none

## Decisions made while planning

- none
"""


def forge_constraint(cid, rule, because="Floating point rounding loses cents in the ledger totals."):
    import temper_memory
    return temper_memory.Constraint(id=cid, rule=rule, scope="repo", because=because, source="forge")


class AdoptedConstraints(unittest.TestCase):
    """DM7.3: setup records an adopted forge repo's constraints as approved."""

    def forge_repo(self, repo, records=None, text=None):
        import temper_memory
        write(repo, "docs/forge/specs/execution.md", ADOPT_SPEC)
        write(repo, "docs/forge/plans/plan.md", ADOPT_PLAN)
        if records is None and text is None:
            records = [forge_constraint("money-cents", "Keep money as integer cents everywhere."),
                       forge_constraint("long-rule", LONG_RULE)]
        if text is None:
            text = temper_memory.render_constraints(records)
        write(repo, "docs/forge/constraints.md", text)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "forge docs")

    def path(self, repo):
        return os.path.join(repo, "docs/forge/constraints.md")

    def marker_names(self, repo):
        d = os.path.join(repo, "docs/forge/constraints.approved")
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def brief(self, repo):
        import temper_brief
        return temper_brief.brief_for_task(repo, "docs/forge/plans/plan.md", 1)

    def test_reproduction_adopted_repo_with_an_over_budget_rule_builds_its_first_brief(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            self.assertFalse(os.path.exists(os.path.join(repo, "docs/forge/constraints.approved")))
            run_setup(repo)
            res = self.brief(repo)
            self.assertEqual(res["constraints"], ["money-cents", "long-rule"])
            self.assertIn("EX1-MARK", res["text"])
            notes = "\n".join(res["notes"])
            self.assertIn("long-rule", notes)
            self.assertIn("word-budget", notes)
            self.assertIn("temper_memory.py edit long-rule", notes)

    def test_preview_lists_the_adopted_rules_and_warnings_before_anything_is_written(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            plan = ts.make_plan(repo, "claude-code")
            text = ts.format_plan(plan)
            self.assertIn("2 rule(s)", text)
            self.assertIn("adopts them as approved", text)
            self.assertIn("money-cents: Keep money as integer cents everywhere.", text)
            self.assertIn("long-rule: " + LONG_RULE, text)
            self.assertRegex(text, r"warning.*'long-rule'.*32 words.*temper_memory.py edit long-rule --rule")
            self.assertNotIn("fix before the first run", text)
            self.assertEqual(self.marker_names(repo), [])
            self.assertFalse(os.path.exists(os.path.join(repo, "temper.toml")))

    def test_apply_prints_the_same_constraints_report_as_the_preview(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            git(repo, "switch", "-q", "-c", "temper/setup")
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                ts.main(["apply", "--repo", repo, "--harness", "claude-code"])
            self.assertIn("money-cents: Keep money as integer cents everywhere.", out.getvalue())
            self.assertIn("applied.", out.getvalue())

    def test_marker_is_in_the_adoption_commit_records_each_id_and_the_check_passes(self):
        import temper_memory
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            before = int(git(repo, "rev-list", "--count", "HEAD"))
            run_setup(repo)
            self.assertEqual(int(git(repo, "rev-list", "--count", "HEAD")), before + 1)
            names = self.marker_names(repo)
            self.assertEqual(len(names), 1)
            committed = git(repo, "show", "--name-only", "--format=", "HEAD").split()
            self.assertIn("docs/forge/constraints.approved/" + names[0], committed)
            for line in git(repo, "show", "--numstat", "--format=", "HEAD").splitlines():
                self.assertEqual(line.split("\t")[1], "0", line)
            body = json.loads(read(repo, "docs/forge/constraints.approved/" + names[0]))
            self.assertEqual(body["action"], "adopt")
            self.assertEqual(body["ids"], ["money-cents", "long-rule"])
            self.assertEqual(temper_memory.check_constraints(self.path(repo)), [])
            problems, warnings = temper_memory.check_report(self.path(repo))
            self.assertEqual(problems, [])
            self.assertEqual(len(warnings), 1)

    def test_hand_edit_after_adoption_fails_and_rerunning_setup_does_not_clear_it(self):
        import temper_memory
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            run_setup(repo)
            with open(self.path(repo), "a", encoding="utf-8") as fh:
                fh.write("\n## sneaky\n**Rule:** Do anything at all.\n**Scope:** repo\n"
                         "**Because:** It was edited by hand here.\n**Source:** x\n")
            git(repo, "commit", "-q", "-am", "hand edit")
            again = ts.make_plan(repo, "claude-code")
            self.assertEqual([a for a in again["adds"] if "constraints.approved" in a], [])
            self.assertIn("writes no adoption marker", ts.format_plan(again))
            self.assertIn("fix before the first run", ts.format_plan(again))
            ts.apply_plan(repo, again)
            self.assertEqual(len(self.marker_names(repo)), 1)
            problems = temper_memory.check_constraints(self.path(repo))
            self.assertEqual(len(problems), 1)
            self.assertIn("[direct-edit]", problems[0])
            import temper_brief
            with self.assertRaises(temper_brief.BriefError):
                self.brief(repo)

    def test_emptying_or_deleting_the_file_after_adoption_is_a_direct_edit(self):
        import temper_brief
        import temper_memory
        for how in ("empty", "delete"):
            with self.subTest(how=how), temp_git_repo() as repo:
                self.forge_repo(repo)
                run_setup(repo)
                if how == "empty":
                    write(repo, "docs/forge/constraints.md", "")
                else:
                    os.remove(self.path(repo))
                problems = temper_memory.check_constraints(self.path(repo))
                self.assertEqual(len(problems), 1)
                self.assertIn("[direct-edit]", problems[0])
                self.assertIn("money-cents", problems[0])
                with self.assertRaises(temper_brief.BriefError) as cm:
                    self.brief(repo)
                self.assertIn("direct-edit", str(cm.exception))

    def test_repo_adopted_before_this_change_is_told_to_run_setup_again(self):
        import temper_brief
        import temper_memory
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            run_setup(repo)
            git(repo, "rm", "-q", "-r", "docs/forge/constraints.approved")
            git(repo, "commit", "-q", "-m", "as adopted before the adoption marker existed")
            problems = temper_memory.check_constraints(self.path(repo))
            self.assertEqual(len(problems), 1)
            self.assertIn(temper_memory.ADOPTION_HINT, problems[0])
            with self.assertRaises(temper_brief.BriefError) as cm:
                self.brief(repo)
            self.assertIn("run setup again", str(cm.exception))
            head = git(repo, "rev-parse", "HEAD").strip()
            plan = run_setup(repo)
            self.assertEqual(list(plan["edits"]), [])
            self.assertEqual(git(repo, "rev-parse", "HEAD~1").strip(), head)
            names = git(repo, "show", "--name-only", "--format=", "HEAD").split()
            self.assertEqual(names, ["docs/forge/constraints.approved/" + self.marker_names(repo)[0]])
            for line in git(repo, "show", "--numstat", "--format=", "HEAD").splitlines():
                self.assertEqual(line.split("\t")[1], "0", line)
            self.assertEqual(self.brief(repo)["constraints"], ["money-cents", "long-rule"])

    def test_cap_or_duplicate_rule_is_adopted_but_listed_to_fix_and_still_fails(self):
        import temper_memory
        cases = {
            "cap": [forge_constraint("rule-%d" % i, "Keep rule number %d." % i) for i in range(13)],
            "not-duplicate": [forge_constraint("one", "Keep money as integer cents."),
                              forge_constraint("two", "Keep money as integer cents.")],
        }
        for tag, records in cases.items():
            with self.subTest(tag=tag), temp_git_repo() as repo:
                self.forge_repo(repo, records=records)
                plan = ts.make_plan(repo, "claude-code")
                text = ts.format_plan(plan)
                self.assertRegex(text, r"fix before the first run: .*(cap|repeats)")
                ts.apply_plan(repo, plan)
                self.assertEqual(len(self.marker_names(repo)), 1)
                problems = temper_memory.check_constraints(self.path(repo))
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith("[%s]" % tag), problems)

    def test_unparseable_file_gets_no_marker_and_the_preview_names_the_line(self):
        with temp_git_repo() as repo:
            self.forge_repo(repo, text="## ok-id\nnot a field line\n")
            plan = ts.make_plan(repo, "claude-code")
            text = ts.format_plan(plan)
            self.assertEqual([a for a in plan["adds"] if "constraints.approved" in a], [])
            self.assertIn("can't be parsed", text)
            self.assertIn("fix before the first run: line 2", text)
            self.assertIn("temper_memory.py", text)
            ts.apply_plan(repo, plan)
            self.assertEqual(self.marker_names(repo), [])

    def test_existing_marker_means_setup_writes_none(self):
        import temper_memory
        with temp_git_repo() as repo:
            self.forge_repo(repo)
            temper_memory.add_constraint(
                self.path(repo), forge_constraint("more", "Keep logs free of secrets."),
                frozenset(temper_memory.JUDGMENT_TESTS),
                specs_dir=os.path.join(repo, "docs/forge/specs"))
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "a marker of its own")
            plan = ts.make_plan(repo, "claude-code")
            self.assertEqual([a for a in plan["adds"] if "constraints.approved" in a], [])

    def test_scaffold_writes_no_marker(self):
        with temp_git_repo() as repo:
            plan = run_setup(repo)
            self.assertIsNone(plan["constraints"])
            self.assertFalse(os.path.exists(os.path.join(repo, "docs/temper/constraints.approved")))
            self.assertNotIn("constraints:", ts.format_plan(plan))

    def test_guide_says_what_adoption_does_with_constraints(self):
        guide = read(ROOT, "docs/guide/flow.md")
        section = guide.split("**If your project used forge.**", 1)[1].split("**Before your first run", 1)[0]
        for words in ("docs/forge/constraints.md", "approve", "constraints.approved",
                      "warning", "fix before the first run", "run setup again", "temper_memory.py"):
            self.assertIn(words, section)


class CodexNoClobber(unittest.TestCase):
    def dist(self, tmp):
        return CodexInstall.dist(self, tmp)

    def test_existing_agent_and_rules_are_not_overwritten_and_noted(self):
        with temp_git_repo() as repo, tempfile.TemporaryDirectory() as tmp:
            d = self.dist(tmp)
            write(tmp, "catalog.json", json.dumps(CATALOG))
            cat = os.path.join(tmp, "catalog.json")
            write(repo, ".codex/agents/worker.toml", '# temper-tier: standard\nmodel = "gpt-5-sol"\nname = "worker"\n')
            write(repo, ".codex/rules/temper.rules", "mine\n")
            plan = ts.make_plan(repo, "codex", dist=d, catalog=cat)
            ts.apply_plan(repo, plan)
            self.assertIn("gpt-5-sol", read(repo, ".codex/agents/worker.toml"))
            self.assertEqual(read(repo, ".codex/rules/temper.rules"), "mine\n")
            joined = "\n".join(plan["notes"])
            self.assertIn("worker.toml exists and was left alone", joined)
            self.assertIn("keeps its old model gpt-5-sol (now resolves to gpt-6.2-sol)", joined)
            self.assertIn("delete the file and re-run setup", joined)
            self.assertIn("temper.rules exists and was left alone", joined)

    def test_missing_dist_tree_errors_with_fix(self):
        with temp_git_repo() as repo, tempfile.TemporaryDirectory() as tmp:
            write(tmp, "catalog.json", json.dumps(CATALOG))
            with self.assertRaises(ts.SetupError) as cm:
                ts.make_plan(repo, "codex", dist=os.path.join(tmp, "nope"),
                             catalog=os.path.join(tmp, "catalog.json"))
            self.assertIn("build/generate.py", str(cm.exception))
            self.assertIn("--dist", str(cm.exception))

    def test_default_dist_is_repo_dist_codex_or_plugin_root(self):
        self.assertTrue(ts.default_dist().endswith(os.path.join("dist", "codex")) or
                        os.path.isfile(os.path.join(ts.default_dist(), "plugin.json")))


class Symlinks(unittest.TestCase):
    def outside(self):
        d = tempfile.mkdtemp(prefix="temper-outside-")
        self.addCleanup(__import__("shutil").rmtree, d, True)
        return d

    def listing(self, d):
        return sorted(os.listdir(d))

    def test_symlinked_docs_dir_pointing_outside_is_refused_before_any_write(self):
        with temp_git_repo() as repo:
            out = self.outside()
            os.makedirs(os.path.join(repo, "docs"))
            os.symlink(out, os.path.join(repo, "docs", "temper"))
            with self.assertRaises(ts.SetupError) as cm:
                run_setup(repo)
            self.assertIn("outside the repo", str(cm.exception))
            self.assertEqual(self.listing(out), [])
            self.assertFalse(os.path.exists(os.path.join(repo, "temper.toml")))

    def test_dangling_symlink_at_a_target_path_is_refused(self):
        with temp_git_repo() as repo:
            out = self.outside()
            os.symlink(os.path.join(out, "gone.toml"), os.path.join(repo, "temper.toml"))
            with self.assertRaises(ts.SetupError) as cm:
                run_setup(repo)
            self.assertIn("symbolic link", str(cm.exception))
            self.assertEqual(self.listing(out), [])
            self.assertFalse(os.path.exists(os.path.join(repo, "docs")))

    def test_symlinked_codex_agents_dir_is_refused(self):
        with temp_git_repo() as repo, tempfile.TemporaryDirectory() as tmp:
            out = self.outside()
            os.makedirs(os.path.join(repo, ".codex"))
            os.symlink(out, os.path.join(repo, ".codex", "agents"))
            write(tmp, "catalog.json", json.dumps(CATALOG))
            d = CodexInstall.dist(self, tmp)
            with self.assertRaises(ts.SetupError):
                run_setup(repo, "codex", dist=d, catalog=os.path.join(tmp, "catalog.json"))
            self.assertEqual(self.listing(out), [])

    def test_symlinked_spec_during_adoption_is_refused(self):
        with temp_git_repo() as repo:
            out = self.outside()
            target = os.path.join(out, "real.md")
            write(out, "real.md", "# Real\n\n## B\n\nx\n")
            os.makedirs(os.path.join(repo, "docs/forge/specs"))
            os.symlink(target, os.path.join(repo, "docs/forge/specs/linked.md"))
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "x")
            with self.assertRaises(ts.SetupError) as cm:
                run_setup(repo)
            self.assertIn("linked.md", str(cm.exception))
            self.assertIn("regular file", str(cm.exception))
            self.assertEqual(read(out, "real.md"), "# Real\n\n## B\n\nx\n")
            self.assertFalse(os.path.exists(os.path.join(repo, "temper.toml")))


class SecuritySeed(unittest.TestCase):
    def test_seed_covers_dm8_default_sensitive_paths(self):
        for needle in ("auth", "session", "api", "handlers", "templates", "logging", "secrets",
                       "crypto", "payments", ".github/**", "AGENTS.md", "CLAUDE.md", "package.json",
                       "requirements", "go.mod"):
            self.assertIn(needle, ts.SECURITY_SEED)
        for cls in ("migrations", "CI files", "new dependencies", "permission or auth rules"):
            self.assertIn(cls, ts.SECURITY_SEED)


class CodexInstall(unittest.TestCase):
    def dist(self, tmp):
        d = os.path.join(tmp, "dist-codex")
        write(d, "agents/worker.toml", '# temper-tier: standard\nname = "worker"\n'
                                      'description = "d"\ndeveloper_instructions = "x"\n')
        write(d, "agents/lite.toml", '# temper-tier: trivial\nname = "lite"\n'
                                    'description = "d"\ndeveloper_instructions = "x"\n')
        write(d, "plugin.json", "{}")
        write(d, "rules/temper.rules", 'prefix_rule(pattern=["gh","pr","merge"], decision="forbidden")\n')
        return d

    def test_installs_agents_with_resolved_models_and_rules(self):
        import tomllib
        with temp_git_repo() as repo, tempfile.TemporaryDirectory() as tmp:
            cat = os.path.join(tmp, "catalog.json")
            write(tmp, "catalog.json", json.dumps(CATALOG))
            plan = ts.make_plan(repo, "codex", dist=self.dist(tmp), catalog=cat)
            text = ts.format_plan(plan)
            self.assertIn(".codex/agents/worker.toml", text)  # shown before anything is written
            self.assertFalse(os.path.exists(os.path.join(repo, ".codex")))
            ts.apply_plan(repo, plan)
            w = tomllib.loads(read(repo, ".codex/agents/worker.toml"))
            self.assertEqual((w["model"], w["model_reasoning_effort"]), ("gpt-6.2-sol", "medium"))
            lite = tomllib.loads(read(repo, ".codex/agents/lite.toml"))
            self.assertEqual((lite["model"], lite["model_reasoning_effort"]), ("gpt-6-luna", "high"))
            self.assertTrue(read(repo, ".codex/agents/worker.toml").startswith("# temper-tier: standard"))
            self.assertIn("prefix_rule", read(repo, ".codex/rules/temper.rules"))

    def test_claude_code_installs_nothing_into_codex_dir(self):
        with temp_git_repo() as repo, tempfile.TemporaryDirectory() as tmp:
            run_setup(repo, "claude-code", dist=self.dist(tmp))
            self.assertFalse(os.path.exists(os.path.join(repo, ".codex")))

    def test_missing_tier_line_names_the_fix(self):
        with temp_git_repo() as repo, tempfile.TemporaryDirectory() as tmp:
            d = self.dist(tmp)
            write(d, "agents/bad.toml", 'name = "bad"\n')
            write(tmp, "catalog.json", json.dumps(CATALOG))
            with self.assertRaises(ts.SetupError) as cm:
                ts.make_plan(repo, "codex", dist=d, catalog=os.path.join(tmp, "catalog.json"))
            self.assertIn("build/generate.py", str(cm.exception))


class Probes(unittest.TestCase):
    def digest(self, repo):
        out = {}
        for base in (".claude", ".codex", "settings.json"):
            p = os.path.join(repo, base)
            if os.path.isfile(p):
                out[base] = hashlib.sha256(open(p, "rb").read()).hexdigest()
            for d, _, fs in os.walk(p):
                for f in fs:
                    q = os.path.join(d, f)
                    out[q] = hashlib.sha256(open(q, "rb").read()).hexdigest()
        return out

    def test_failed_probe_prints_cause_and_fix_and_changes_no_settings(self):
        def gh_bad(repo, args, timeout=None):
            return 1, "", "not logged in"
        with temp_git_repo() as repo:
            run_setup(repo)
            before = self.digest(repo)
            res = ts.run_checks(repo, "claude-code", gh=gh_bad, which=fake_which)
            text = ts.format_checks(res)
            gh = next(p for p in res["probes"] if p["name"] == "gh")
            self.assertEqual((gh["status"], gh["cause"]), ("fail", "auth"))
            self.assertIn("gh auth login", gh["fix"])
            self.assertIn("cause: auth", text)
            self.assertIn("re-run setup", text)
            self.assertTrue(res["failed"])
            self.assertEqual(self.digest(repo), before)
            self.assertFalse(os.path.exists(os.path.join(repo, ".claude")))

    def test_all_probes_plus_python_and_test_command_are_reported(self):
        with temp_git_repo() as repo:
            run_setup(repo)
            res = ts.run_checks(repo, "codex", test_command="python3 -m unittest", gh=ok, which=fake_which)
            names = [p["name"] for p in res["probes"]]
            for n in ("git_writable", "network", "push", "ignore_rule", "gh",
                      "clean_tree", "reviewer", "python3", "test_command"):
                self.assertIn(n, names)
            self.assertNotIn("worktrees", names)
            self.assertNotIn("claude_ignore", names)  # Codex: no .claude/worktrees/ probe

    def test_missing_test_command_is_a_failed_probe_with_fix(self):
        with temp_git_repo() as repo:
            run_setup(repo)
            res = ts.run_checks(repo, "claude-code", test_command="nosuchtool run", gh=ok,
                                which=lambda n: None if n == "nosuchtool" else "/usr/bin/" + n)
            p = next(p for p in res["probes"] if p["name"] == "test_command")
            self.assertEqual(p["status"], "fail")
            self.assertIn("temper.toml", p["fix"])


class ClaudeWorktreesTests(unittest.TestCase):
    """HA4.1 and HA4.6: the `.claude/worktrees/` ignore rule and the run-checkout note."""

    NOTE_WORDS = ("needs no sandbox setting", "only when a run starts")  # HA4.6: records are in the git dir

    def test_claude_code_appends_the_rule_when_missing(self):
        with temp_git_repo() as repo:
            plan = run_setup(repo, "claude-code")
            self.assertTrue(plan["append_claude_ignore"])
            self.assertIn("will append `.claude/worktrees/` to .gitignore", ts.format_plan(plan))
            self.assertIn(".claude/worktrees/", read(repo, ".gitignore").splitlines())
            git(repo, "check-ignore", "-q", ".claude/worktrees/20261210-x-ab12/file.txt")
            again = ts.make_plan(repo, "claude-code")
            self.assertFalse(again["append_claude_ignore"])
            self.assertFalse(again["append_ignore"])

    def test_claude_code_leaves_an_existing_rule_alone(self):
        with temp_git_repo() as repo:
            write(repo, ".gitignore", ".temper/\n.claude/worktrees/\n")
            plan = run_setup(repo, "claude-code")
            self.assertFalse(plan["append_claude_ignore"])
            self.assertEqual(read(repo, ".gitignore"), ".temper/\n.claude/worktrees/\n")

    def test_a_broader_rule_that_already_ignores_run_checkouts_counts(self):
        for rule in (".claude/", ".claude", "**/worktrees/"):
            with self.subTest(rule=rule), temp_git_repo() as repo:
                write(repo, ".gitignore", ".temper/\n%s\n" % rule)
                plan = ts.make_plan(repo, "claude-code")
                self.assertFalse(plan["append_claude_ignore"])
                self.assertFalse(ts._ignore_change(plan))

    def test_adds_only_the_missing_rule(self):
        with temp_git_repo() as repo:
            write(repo, ".gitignore", ".temper/\n")
            run_setup(repo, "claude-code")
            lines = read(repo, ".gitignore").splitlines()
            self.assertEqual(lines.count(".temper/"), 1)
            self.assertEqual(lines.count(".claude/worktrees/"), 1)

    def test_codex_adds_no_rule(self):
        with temp_git_repo() as repo:
            plan = run_setup(repo, "codex")
            self.assertFalse(plan["append_claude_ignore"])
            self.assertNotIn(".claude", read(repo, ".gitignore"))

    def test_claude_code_check_prints_the_run_checkout_note(self):
        with temp_git_repo() as repo:
            run_setup(repo, "claude-code")
            res = ts.run_checks(repo, "claude-code", gh=ok, which=fake_which)
            text = ts.format_checks(res)
            for word in self.NOTE_WORDS:
                self.assertIn(word, text)
            self.assertNotIn("blockWritesOutsideWorkingDirectories", text)
            self.assertNotIn("allowWrite", text)
            self.assertIn(os.path.realpath(repo), text)
            p = next(p for p in res["probes"] if p["name"] == "claude_ignore")
            self.assertEqual(p["status"], "pass")

    def test_claude_code_check_flags_a_missing_rule_with_its_fix(self):
        with temp_git_repo() as repo:
            write(repo, ".gitignore", ".temper/\n")
            res = ts.run_checks(repo, "claude-code", gh=ok, which=fake_which)
            p = next(p for p in res["probes"] if p["name"] == "claude_ignore")
            self.assertEqual((p["status"], p["cause"]), ("fail", "setup"))
            self.assertIn("re-run setup", p["fix"])

    def test_codex_check_prints_no_note(self):
        with temp_git_repo() as repo:
            run_setup(repo, "codex")
            res = ts.run_checks(repo, "codex", gh=ok, which=fake_which)
            text = ts.format_checks(res)
            for word in self.NOTE_WORDS:
                self.assertNotIn(word, text)
            self.assertEqual(res["notes"], [])


class Cli(unittest.TestCase):
    def test_plan_changes_nothing(self):
        with temp_git_repo() as repo:
            r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "temper_setup.py"),
                                "plan", "--repo", repo, "--harness", "claude-code"],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("docs/temper/security.md", r.stdout)
            self.assertFalse(os.path.exists(os.path.join(repo, "docs")))

    def test_not_a_git_repo_names_the_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "temper_setup.py"),
                                "plan", "--repo", tmp, "--harness", "claude-code"],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(r.returncode, 2)
            self.assertIn("git init", r.stderr)



class TomllibGuardTest(unittest.TestCase):
    """Final review round 1: without tomllib (Python < 3.11) setup names the fix."""

    def test_missing_tomllib_names_python_311(self):
        script = os.path.join(ROOT, "scripts", "temper_setup.py")
        code = ("import sys, runpy; sys.modules['tomllib'] = None; "
                "sys.argv = [%r, 'check', '--harness', 'codex']; runpy.run_path(%r, run_name='__main__')"
                % (script, script))
        r = subprocess.run([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("Python 3.11", r.stderr)


if __name__ == "__main__":
    unittest.main()
