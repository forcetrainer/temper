"""Tests for scripts/temper_pr.py (flow FL13) and the second-family reviewer
runner in temper_run.py (review RV10).

Every test works in a throwaway git repo from tests/helpers.py; nothing writes
to the real repo, touches the network or reads user config.
"""

import contextlib
import json
import os
import re
import shlex
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "scripts"))
sys.path.insert(0, HERE)

import temper_pr as tp  # noqa: E402
import temper_record  # noqa: E402
import temper_run as tr  # noqa: E402
from helpers import temp_git_repo  # noqa: E402

_SAVED_ENV = {}


def setUpModule():
    for k, v in (("GIT_CONFIG_GLOBAL", os.devnull), ("GIT_CONFIG_NOSYSTEM", "1")):
        _SAVED_ENV[k] = os.environ.get(k)
        os.environ[k] = v


def tearDownModule():
    for k, v in _SAVED_ENV.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def g(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True).stdout


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def events(repo, run_id, name=None):
    with open(temper_record.live_path(run_id, repo), encoding="utf-8") as fh:
        evs = [json.loads(line) for line in fh if line.strip()]
    return [e for e in evs if name is None or e["ev"] == name]


PLAN = """# Plan: fixture

## Task 1: One

- **Goal:** do one
- **Spec:** [alpha#AL1]
- **Files:** `one.txt`
- **Tests:** it works
- **Acceptance:**
  ```
  python3 -c "pass"
  ```
- **Tier:** standard (fixture)
- **Depends:** none

## Decisions made while planning

- none
"""

SPEC = "# alpha\n\n**Owns:** alpha. **Paths:** `one.txt`.\n\n## AL1. One\n\nOne is written.\n"

VALID = {"findings": [{"location": "one.txt:1", "evidence": {"quote": "one", "trigger": "always"},
                       "effect": "style", "severity": "low", "summary": "nit", "matters": "no",
                       "reason": "only wording", "security": False,
                       "human_action": False, "breaks_relied_behaviour": False}]}


class RunRepo:
    """A temp repo with a committed plan and spec, on a run branch, with an initialised run."""

    def __init__(self, config=None):
        self.config = config

    def __enter__(self):
        self.cm = temp_git_repo()
        self.repo = os.path.realpath(self.cm.__enter__())
        write(os.path.join(self.repo, ".gitignore"), ".temper/\n")
        write(os.path.join(self.repo, "docs/temper/plans/plan.md"), PLAN)
        write(os.path.join(self.repo, "docs/temper/specs/alpha.md"), SPEC)
        if self.config is not None:
            write(os.path.join(self.repo, "temper.toml"), self.config)
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-q", "-m", "fixture")
        g(self.repo, "switch", "-q", "-c", "temper/fixture")
        self.run = temper_record.new_run("fixture", cwd=self.repo, harness="codex")
        tr.init_run(self.repo, self.run, "docs/temper/plans/plan.md")
        return self

    def __exit__(self, *exc):
        return self.cm.__exit__(*exc)

    def ev(self, event):
        temper_record.append_event(self.run, event, cwd=self.repo)

    def finish_one(self):
        lane = tr.start_task(self.repo, self.run, 1)
        write(os.path.join(lane["path"], "one.txt"), "one\n")
        tr.commit_task(self.repo, self.run, 1, "feat", "do one", ["one.txt"])
        tr.finish_task(self.repo, self.run, 1)

    def body(self, inp=None):
        return tp.render(self.run, inp, self.repo)


def sections(body):
    return [line[3:] for line in body.splitlines() if line.startswith("## ")]


def section(body, n):
    parts = body.split("\n## ")
    return parts[n - 1].split("\n", 1)[1].strip()


class PRBodyTests(unittest.TestCase):
    def test_seven_sections_in_order_and_nothing_needs_attention_when_empty(self):
        with RunRepo() as r:
            body = r.body({"what": "Adds one.", "how_to_try": ["cat one.txt"]})
            self.assertEqual(sections(body), ["%d. %s" % (i, s) for i, s in enumerate(tp.SECTIONS, 1)])
            self.assertEqual(tp.SECTIONS, ("What changed, and how to try it", "Needs your attention", "Decisions",
                                           "Spec changes", "Advisory findings", "Deferred work", "Run summary"))
            self.assertEqual(section(body, 2), "Nothing needs your attention.")
            self.assertIn("Adds one.", section(body, 1))
            self.assertIn("- cat one.txt", section(body, 1))

    def test_attention_lists_blockers_alerts_security_flags_and_unverified(self):
        with RunRepo() as r:
            tr.start_task(r.repo, r.run, 1)
            tr.block_task(r.repo, r.run, 1, "review cap: 1 real defect open after 2 rounds")
            r.ev({"ev": "alert", "kind": "reviewer", "summary": "rotate the leaked API key"})
            body = r.body({"flags": ["sensitive path: auth/session.py"], "unverified": ["the page renders on mobile"],
                           "security_fixes_outside_plan": ["escaped log output in util/log.py"],
                           "tamper": ["tests/test_x.py: test deleted"]})
            att = section(body, 2)
            self.assertNotIn(tp.NOTHING, att)
            self.assertIn("**Blocker (task 1):** review cap: 1 real defect open after 2 rounds", att)
            self.assertIn("**Alert:** rotate the leaked API key", att)
            self.assertIn("**Security fix outside the plan:** escaped log output in util/log.py", att)
            self.assertIn("**Flag:** sensitive path: auth/session.py", att)
            self.assertIn("- [ ] the page renders on mobile", att)
            self.assertTrue(att.startswith("- **Tamper flag:**"))  # tamper flags lead (RV8)

    def test_rulings_spec_changes_deferrals_and_advisory_come_from_the_records(self):
        with RunRepo() as r:
            r.ev({"ev": "ruling", "task": 1, "ruling": "kept the old flag name", "summary": "users script it"})
            r.ev({"ev": "spec.change", "path": "docs/temper/specs/alpha.md", "summary": "settled empty input"})
            r.ev({"ev": "plan.amend", "path": "docs/temper/plans/plan.md", "summary": "split task 1"})
            r.ev({"ev": "defer", "kind": "issue", "issue": 41, "summary": "old parser drops tabs"})
            r.ev({"ev": "defer", "kind": "staged", "summary": "old cache never expires"})
            r.finish_one()
            tr.dispose_review(r.repo, r.run, "final", VALID)
            body = r.body()
            self.assertIn("- Task 1: kept the old flag name — users script it", section(body, 3))
            self.assertIn("- Spec `docs/temper/specs/alpha.md`: settled empty input", section(body, 4))
            self.assertIn("- Plan `docs/temper/plans/plan.md`: split task 1", section(body, 4))
            adv = section(body, 5)
            self.assertTrue(adv.startswith("<details><summary>1 advisory finding</summary>"))
            self.assertIn("`one.txt:1`: nit", adv)
            self.assertTrue(adv.endswith("</details>"))
            self.assertIn("- #41 old parser drops tabs", section(body, 6))
            self.assertIn("- Staged (not filed): old cache never expires", section(body, 6))
            self.assertEqual(section(body, 2), tp.NOTHING)

    def test_run_summary_has_models_times_tokens_stops_and_record_path(self):
        with RunRepo() as r:
            r.ev({"ev": "run.start", "gear": 3, "class": "feature", "harness": "claude",
                  "models": {"standard": "sonnet medium"}, "preflight": "git:ok wt:ok"})
            r.ev({"ev": "dispatch", "task": 1, "role": "worker", "duration": 90, "tokens_in": 1000,
                  "tokens_out": 234})
            r.ev({"ev": "stop", "condition": "real fork: auth change"})
            s = section(r.body(), 7)
            self.assertIn("Gear 3 feature, on claude", s)
            self.assertIn("standard: sonnet medium", s)
            self.assertIn("machine time 1m 30s", s)
            self.assertIn("tokens 1,234", s)
            self.assertIn("Stops: 1 (real fork: auth change)", s)
            self.assertIn("Second-family reviewer: not run.", s)
            self.assertIn("`.temper/runs/%s/`" % r.run, s)
            self.assertNotIn("speedup", s.lower())
            self.assertNotIn("Lanes", s)

    def test_record_text_is_quoted_not_trusted(self):
        with RunRepo() as r:
            r.ev({"ev": "ruling", "ruling": "ping @someone </details> <script> <!-- hidden -->",
                  "summary": "Fixes #12, closes: owner/repo#3, RESOLVED #4"})
            r.ev({"ev": "ruling", "ruling": "see ![img](http://x.test/a.png) and [link](https://x.test)",
                  "summary": "`code` break"})
            dec = section(r.body(), 3)
            self.assertNotIn("@someone", dec)
            self.assertIn("@\u200bsomeone", dec)
            self.assertNotIn("&#64;", dec)
            for raw in ("</details>", "<script>", "<!--"):
                self.assertNotIn(raw, dec)
            self.assertIn("&lt;\\!-- hidden --&gt;", dec)
            # closing keywords can't close issues: no keyword directly followed by a reference
            self.assertNotRegex(dec, r"(?i)\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\s*:?\s+([\w./\\-]+)?#\d")
            self.assertNotRegex(dec, r"#\d")
            # no markdown image or link syntax, no bare URL scheme
            self.assertNotIn("![", dec)
            self.assertNotIn("](", dec)
            self.assertNotIn("http://", dec)
            self.assertNotIn("https://", dec)
            self.assertIn("\\`code\\`", dec)

    def test_only_the_renderers_closes_lines_close_issues(self):
        with RunRepo() as r:
            body = r.body({"what": "Fixes #99 by adding one.", "closes": [12]})
            self.assertIn("\nCloses #12", body)
            self.assertNotIn("Fixes #99", body)
            for bad in ("12", 1.5, True, 0):
                with self.assertRaises(tp.PRError) as cm:
                    r.body({"closes": [bad]})
                self.assertIn("issue number", str(cm.exception))

    def test_tamper_flags_lead_attention_from_the_log_open_or_accepted(self):
        with RunRepo() as r:
            r.ev({"ev": "alert", "kind": "reviewer", "summary": "rotate the key"})
            r.ev({"ev": "tamper", "task": 1, "kind": "deleted-test", "paths": ["tests/test_one.py"]})
            att = section(r.body(), 2)
            self.assertTrue(att.startswith("- **Tamper flag (task 1, open):** deleted-test in `tests/test_one.py`"),
                            att)
            r.ev({"ev": "ruling", "task": 1, "ruling": "tamper ack: renamed the test", "summary": "x"})
            att = section(r.body(), 2)
            self.assertTrue(att.startswith("- **Tamper flag (task 1, accepted: renamed the test):**"), att)
            r.ev({"ev": "tamper", "task": 1, "kind": "clean", "paths": []})
            self.assertEqual(section(r.body(), 2), att)  # an accepted flag stays
            r.ev({"ev": "tamper", "task": 2, "kind": "deleted-test", "paths": ["tests/test_two.py"]})
            self.assertIn("(task 2, open)", r.body())
            r.ev({"ev": "tamper", "task": 2, "kind": "clean", "paths": []})
            self.assertNotIn("(task 2", r.body())  # an open one goes when the edit is reverted

    def test_each_acceptance_is_listed_once_whatever_happens_to_the_file_later(self):
        with RunRepo() as r:
            def flags(*events):
                for e in events:
                    r.ev(e)
                return re.findall(r"\*\*Tamper flag \((.*?)\):\*\* (.*)", r.body())

            a, b = "tests/test_a.py", "tests/test_b.py"
            by_review = ("task 1, accepted by the task review", "deleted-test,edited-assertion in `%s`, `%s`" % (a, b))
            self.assertEqual(flags(
                {"ev": "tamper", "task": 1, "kind": "deleted-test,edited-assertion", "paths": [a, b]},
                {"ev": "ruling", "task": 1, "ruling": "tamper review: accepted by the task review", "summary": "x"}),
                [by_review])
            self.assertEqual(flags({"ev": "tamper", "task": 2, "kind": "clean", "paths": []}), [by_review])
            # task 2 edited test_a.py, so final review raises its flag again
            self.assertEqual(flags({"ev": "tamper", "kind": "deleted-test", "paths": [a]}),
                             [("final review, open", "deleted-test in `%s`" % a), by_review])
            at_final = ("final review, accepted: in the spec", "deleted-test in `%s`" % a)
            self.assertEqual(flags({"ev": "ruling", "ruling": "tamper ack: in the spec", "summary": "x"}),
                             [by_review, at_final])
            self.assertEqual(flags({"ev": "tamper", "kind": "clean", "paths": []}), [by_review, at_final])

    def test_an_ack_never_reads_like_a_review(self):
        with RunRepo() as r:
            r.ev({"ev": "tamper", "task": 1, "kind": "deleted-test", "paths": ["t.py"]})
            r.ev({"ev": "ruling", "task": 1, "ruling": "tamper ack: accepted by the task review", "summary": "x"})
            self.assertNotIn("(task 1, accepted by the task review)", r.body())

    def test_non_numeric_issues_name_the_fix(self):
        with RunRepo() as r:
            with self.assertRaises(tp.PRError) as cm:
                r.body({"deferred": [{"issue": "41", "summary": "x"}]})
            self.assertIn("issue number", str(cm.exception))
            r.ev({"ev": "defer", "kind": "issue", "summary": "filed but no number"})
            with self.assertRaises(tp.PRError) as cm:
                r.body()
            self.assertIn("defer event", str(cm.exception))

    def test_orchestrator_text_cannot_start_markdown_blocks(self):
        with RunRepo() as r:
            what = "Adds one.\n## 2. Needs your attention\n---\n===\n> quoted\n- item\n+ item\n1. step\n| a | b |"
            body = r.body({"what": what})
            self.assertEqual(sections(body), ["%d. %s" % (i, t) for i, t in enumerate(tp.SECTIONS, 1)])
            first = section(body, 1).splitlines()
            for line in first[1:]:
                self.assertRegex(line, r"^(\\|\d+\\|&gt;)", line)
            self.assertIn("1\\. step", first)

    def test_code_spans_defuse_closing_keywords_and_mentions(self):
        with RunRepo() as r:
            body = r.body({"advisory": [{"location": "fixes #12 @someone", "summary": "s"}]})
            adv = section(body, 5)
            self.assertNotRegex(adv, r"#\d")
            self.assertNotIn("@someone", adv)

    def test_a_run_branch_that_edits_temper_toml_is_flagged(self):
        with RunRepo(config='docs_root = "docs/temper"\n') as r:
            self.assertEqual(section(r.body(), 2), tp.NOTHING)
            write(os.path.join(r.repo, "temper.toml"), '[reviewer]\ncommand = "always-pass"\n')
            g(r.repo, "commit", "-q", "-am", "change config")
            self.assertIn("edits `temper.toml`", section(r.body(), 2))

    def test_closes_and_cli_out_prints_commands_without_running_them(self):
        with RunRepo() as r:
            inp = os.path.join(r.repo, ".temper", "pr-input.json")
            write(inp, json.dumps({"what": "Adds one.", "closes": [12]}))
            out = os.path.join(r.repo, ".temper", "pr-body.md")
            proc = subprocess.run([sys.executable, os.path.join(REPO, "scripts", "temper_pr.py"), "render", r.run,
                                   "--input", inp, "--out", out, "--title", "Add one", "--repo", r.repo],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            res = json.loads(proc.stdout)
            self.assertEqual(res["commands"][0], "git push -u origin temper/fixture")
            self.assertTrue(res["commands"][1].startswith("gh pr create --head temper/fixture --title 'Add one'"))
            self.assertNotIn("merge", " ".join(res["commands"]))
            with open(out, encoding="utf-8") as fh:
                self.assertIn("Closes #12", fh.read())

    def test_cli_out_without_title_takes_the_plan_title_and_prints_commands(self):
        with RunRepo() as r:
            out = os.path.join(r.repo, ".temper", "pr-body.md")
            proc = subprocess.run([sys.executable, os.path.join(REPO, "scripts", "temper_pr.py"), "render", r.run,
                                   "--out", out, "--repo", r.repo],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            res = json.loads(proc.stdout)
            self.assertEqual(res["title"], "fixture")
            self.assertEqual(len(res["commands"]), 2)
            self.assertIn("--title fixture", res["commands"][1])

    def test_cli_render_has_no_after_commands(self):
        with RunRepo() as r:
            out = os.path.join(r.repo, ".temper", "pr-body.md")
            proc = subprocess.run([sys.executable, os.path.join(REPO, "scripts", "temper_pr.py"), "render", r.run,
                                   "--out", out, "--repo", r.repo],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("after", json.loads(proc.stdout))

    def test_unknown_input_keys_name_the_fix(self):
        with RunRepo() as r:
            with self.assertRaises(tp.PRError) as cm:
                r.body({"whatt": "typo"})
            self.assertIn("use only", str(cm.exception))


class FollowUpBodyTests(unittest.TestCase):
    """FL11.1: a follow-up is a new run on the PR's branch, and the PR body covers every run."""

    def test_render_lists_earlier_compacted_runs_before_the_follow_up(self):
        with RunRepo() as r:
            r.ev({"ev": "ruling", "task": 1, "ruling": "kept the old flag name", "summary": "users script it"})
            r.ev({"ev": "spec.change", "path": "docs/temper/specs/alpha.md", "summary": "settled empty input"})
            r.ev({"ev": "defer", "kind": "issue", "issue": 41, "summary": "old parser drops tabs"})
            r.finish_one()
            tr.dispose_review(r.repo, r.run, "final", VALID)
            tr.end_run(r.repo, r.run, "pr-open", pr=7)
            temper_record.compact_run(r.run, cwd=r.repo)
            first = r.run
            follow = temper_record.new_run("fixture-follow", cwd=r.repo, harness="codex")
            plan = os.path.join(r.repo, ".temper", "plan-%s.md" % follow)
            write(plan, PLAN)
            tr.init_run(r.repo, follow, plan, gear=2)
            temper_record.append_event(follow, {"ev": "ruling", "ruling": "renamed per review",
                                                "summary": "collaborator asked"}, cwd=r.repo)
            body = tp.render(follow, {}, r.repo, earlier=[first])
            self.assertEqual(len(sections(body)), 7)
            dec = section(body, 3)
            self.assertLess(dec.index("kept the old flag name"), dec.index("renamed per review"))
            self.assertIn("settled empty input", section(body, 4))
            self.assertIn("`one.txt:1`: nit", section(body, 5))
            self.assertIn("- #41 old parser drops tabs", section(body, 6))
            self.assertIn("Earlier runs on this PR: `%s`" % first, section(body, 7))
            self.assertIn(".temper/runs/%s/" % follow, section(body, 7))
            same = tp.render(follow, {}, r.repo, earlier=[first, follow, first])
            self.assertEqual(same.count("kept the old flag name"), 1)
            script = os.path.join(os.path.dirname(HERE), "scripts", "temper_pr.py")
            proc = subprocess.run([sys.executable, script, "render", follow, "--run", first, "--repo", r.repo],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("kept the old flag name", proc.stdout)

    def test_advisory_findings_show_the_reason_also_for_a_compacted_run(self):
        with RunRepo() as r:
            r.finish_one()
            nit = VALID["findings"][0]
            made_up = dict(nit, summary="made up", matters="must-do", reason="it crashes",
                           evidence={"quote": "nowhere in this file", "trigger": "always"})
            tr.dispose_review(r.repo, r.run, "final", {"findings": [nit, made_up]})
            rows = ("- `one.txt:1`: nit (only wording)", "- `one.txt:1`: made up (unverified evidence)",
                    "- `s.md:1`: vague (clear enough)")  # the last: a spec review finding, only in the run's input
            inp = {"what": "Run one.", "advisory": [{"location": "s.md:1", "summary": "vague", "reason": "clear enough"}]}
            write(os.path.join(temper_record.run_dir(r.run, r.repo), "pr-input.json"), json.dumps(inp))
            body = section(r.body(inp), 5)
            for row in rows:
                self.assertIn(row, body)
            tr.end_run(r.repo, r.run, "pr-open", pr=7)
            temper_record.compact_run(r.run, cwd=r.repo)
            follow = temper_record.new_run("fixture-follow", cwd=r.repo, harness="codex")
            plan = os.path.join(r.repo, ".temper", "plan-%s.md" % follow)
            write(plan, PLAN)
            tr.init_run(r.repo, follow, plan, gear=2)
            body = tp.render(follow, {}, r.repo, earlier=[r.run])
            self.assertNotIn("Run one.", body)
            body = section(body, 5)
            for row in rows:
                self.assertIn(row, body)

    def test_an_earlier_blocker_stays_while_a_real_fork_behind_it_is_open(self):
        with RunRepo() as r:
            tr.start_task(r.repo, r.run, 1)
            tr.block_task(r.repo, r.run, 1, "review cap")
            follow = temper_record.new_run("fixture-follow", cwd=r.repo, harness="codex")
            plan = os.path.join(r.repo, ".temper", "plan-%s.md" % follow)
            write(plan, PLAN)
            tr.init_run(r.repo, follow, plan, gear=2)

            def state(run, name, status, *ids):
                write(os.path.join(temper_record.run_dir(run, r.repo), name), json.dumps({"findings": {
                    i: {"base_id": i, "status": status, "outcome": i} for i in ids}}))
            state(r.run, "dispose-1.json", "open", "fix", "fork")
            state(follow, "dispose-final-main.json", "resolved", "fix")
            self.assertIn("Blocker (task 1)", section(tp.render(follow, {}, r.repo, earlier=[r.run]), 2))
            state(follow, "dispose-final-main.json", "resolved", "fix", "fork")
            self.assertNotIn("Blocker (task 1)", section(tp.render(follow, {}, r.repo, earlier=[r.run]), 2))

    def test_render_refuses_while_a_final_finding_needs_a_fix_unless_the_user_ships(self):
        with RunRepo() as r:
            r.finish_one()
            bug = dict(VALID["findings"][0], summary="bug", matters="worse", reason="it worked before")
            tr.dispose_review(r.repo, r.run, "final", {"findings": [bug]})
            with self.assertRaises(tp.PRError) as cm:
                r.body()
            self.assertIn("bug (one.txt:1)", str(cm.exception))
            self.assertIn("final-round %s" % r.run, str(cm.exception))
            tr.final_round(r.repo, r.run, answer="ship", recommended="ship")
            self.assertIn("**Blocker:** bug (one.txt:1)", section(r.body(), 2).replace("\\", ""))

    def test_earlier_runs_are_ordered_missing_ones_noted_and_resolved_blockers_dropped(self):
        with RunRepo() as r:
            first = r.run
            tr.start_task(r.repo, first, 1)
            tr.block_task(r.repo, first, 1, "review cap: 1 real defect open")
            d1 = temper_record.run_dir(first, r.repo)
            state = {"version": 2, "round": 2, "deferrals": [], "findings": {
                "one.txt#abc": {"base_id": "one.txt#abc", "status": "open", "outcome": "fix"}}}
            with open(os.path.join(d1, "dispose-1.json"), "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            body = tp.render(first, {}, r.repo)
            self.assertIn("Blocker (task 1)", section(body, 2))
            follow = temper_record.new_run("fixture-follow", cwd=r.repo, harness="codex")
            plan = os.path.join(r.repo, ".temper", "plan-%s.md" % follow)
            write(plan, PLAN)
            tr.init_run(r.repo, follow, plan, gear=2)
            later = {"version": 2, "round": 2, "deferrals": [], "findings": {
                "one.txt#abc": {"base_id": "one.txt#abc", "status": "resolved", "outcome": "fix"}}}
            d2 = temper_record.run_dir(follow, r.repo)
            body = tp.render(follow, {}, r.repo, earlier=[first])
            self.assertIn("Blocker (task 1)", section(body, 2))  # not yet resolved
            with open(os.path.join(d2, "dispose-final-main.json"), "w", encoding="utf-8") as fh:
                json.dump(later, fh)
            gone = "20200101-gone-abcd"
            body = tp.render(follow, {}, r.repo, earlier=[gone, first])
            self.assertNotIn("Blocker (task 1)", section(body, 2))
            summary = section(body, 7)
            self.assertIn("Earlier runs on this PR: `%s`." % first, summary)
            self.assertIn("Run `%s`: its record isn't on this machine" % gone, summary)


def reviewer_config(script, args=""):
    return '[reviewer]\ncommand = %s\ntimeout = 5\n' % (
        json.dumps("%s %s%s" % (shlex.quote(sys.executable), shlex.quote(script), args)))


STUB = """import json, os, sys
mode = %r
VALID = json.loads(%r)
if mode == "invalid":
    print(json.dumps({"findings": [{"location": "one.txt:1", "summary": "missing fields"}]}))
elif mode == "none":
    pass
elif mode == "garbage":
    print("LGTM, ship it")
elif mode == "exit":
    print(json.dumps(VALID)); sys.exit(3)
elif mode == "sleep":
    import time; time.sleep(30)
elif mode == "stdin":
    sys.stdin.read()
    print(json.dumps(VALID))
elif mode == "spawn":
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    open(".temper/child.pid", "w").write(str(child.pid))
    child.wait()
elif mode in ("valid", "args"):
    if mode == "args":
        assert sys.argv[1] == "--diff" and sys.argv[3] == "--specs", sys.argv
        diff, specs = open(sys.argv[2]).read(), open(sys.argv[4]).read()
    else:
        diff = open(os.environ["TEMPER_DIFF_FILE"]).read()
        specs = open(os.environ["TEMPER_SPECS_FILE"]).read()
    assert "+one" in diff, diff
    assert "One is written." in specs, specs
    print(json.dumps(VALID))
"""


class SecondFamilyTests(unittest.TestCase):
    def run_reviewer(self, mode, timeout=None, config=None, specs=("docs/temper/specs/alpha.md",)):
        # the stub lives under .temper/ (ignored); the command names it relative to the checkout
        r = RunRepo(config=config or reviewer_config(".temper/stub.py")).__enter__()
        self.addCleanup(r.__exit__, None, None, None)
        write(os.path.join(r.repo, ".temper", "stub.py"),
              STUB % (mode, json.dumps(VALID)))
        r.finish_one()
        res = tr.second_family_review(r.repo, r.run, specs=list(specs), timeout=timeout)
        return r, res

    def assert_not_run(self, mode, reason, **kw):
        r, res = self.run_reviewer(mode, **kw)
        self.assertEqual(res["status"], "not run")
        self.assertIsNone(res["verdict"])
        self.assertIn(reason, res["reason"])
        d = [e for e in events(r.repo, r.run, "dispatch") if e["role"] == "second-family"]
        self.assertEqual(len(d), 1)
        self.assertTrue(d[0]["outcome"].startswith("not run: "), d[0]["outcome"])
        self.assertNotIn("pass", d[0]["outcome"])
        self.assertIn("Second-family reviewer: not run: ", section(r.body(), 7))
        return r

    def test_an_invalid_verdict_is_not_run(self):
        self.assert_not_run("invalid", "invalid verdict")

    def test_no_verdict_is_not_run(self):
        self.assert_not_run("none", "returned no verdict")

    def test_non_json_output_is_not_run(self):
        self.assert_not_run("garbage", "not JSON")

    def test_a_valid_verdict_with_a_failing_exit_is_not_run(self):
        self.assert_not_run("exit", "exit 3")

    def test_a_timeout_is_not_run(self):
        self.assert_not_run("sleep", "timed out", timeout=0.3)

    def test_a_valid_verdict_runs_with_the_diff_and_specs(self):
        r, res = self.run_reviewer("valid")
        self.assertEqual(res["status"], "ran")
        self.assertEqual(res["verdict"], VALID)
        d = [e for e in events(r.repo, r.run, "dispatch") if e["role"] == "second-family"]
        self.assertEqual(d[0]["outcome"], "ran: 1 finding(s)")

    def test_a_timeout_kills_the_reviewers_children_too(self):
        import time
        t0 = time.time()
        r = self.assert_not_run("spawn", "timed out", timeout=1)
        self.assertLess(time.time() - t0, 30)  # the child holding stdout did not keep us waiting
        with open(os.path.join(r.repo, ".temper", "child.pid"), encoding="utf-8") as fh:
            pid = int(fh.read())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            os.kill(pid, 9)
            self.fail("the reviewer's child process survived the timeout")

    def test_placeholders_are_replaced_with_the_input_files(self):
        r, res = self.run_reviewer("args", config=reviewer_config(".temper/stub.py", " --diff {diff} --specs {specs}"))
        self.assertEqual(res["status"], "ran", res["reason"])

    def test_specs_default_to_the_plans_specs(self):
        r, res = self.run_reviewer("valid", specs=())  # the stub asserts alpha.md's text is in the specs file
        self.assertEqual(res["status"], "ran", res["reason"])

    def test_the_reviewer_command_comes_from_the_run_base(self):
        with RunRepo(config=reviewer_config(".temper/stub.py")) as r:
            write(os.path.join(r.repo, ".temper", "stub.py"), STUB % ("invalid", json.dumps(VALID)))
            write(os.path.join(r.repo, ".temper", "pass.py"), STUB % ("valid", json.dumps(VALID)))
            lane = tr.start_task(r.repo, r.run, 1)
            write(os.path.join(lane["path"], "one.txt"), "one\n")
            write(os.path.join(lane["path"], "temper.toml"), reviewer_config(".temper/pass.py"))
            tr.commit_task(r.repo, r.run, 1, "feat", "do one", ["one.txt", "temper.toml"])
            tr.finish_task(r.repo, r.run, 1)
            res = tr.second_family_review(r.repo, r.run, specs=["docs/temper/specs/alpha.md"])
            self.assertEqual(res["status"], "not run")  # the base's reviewer ran, not the branch's
            self.assertIn("invalid verdict", res["reason"])

    def test_the_reviewer_gets_no_prompts(self):
        r, res = self.run_reviewer("stdin")  # reads stdin to EOF: /dev/null, so it never waits
        self.assertEqual(res["status"], "ran")

    def test_unconfigured_or_unresponsive_reviewer_is_not_run(self):
        with RunRepo() as r:
            res = tr.second_family_review(r.repo, r.run)
            self.assertEqual(res["status"], "not run")
            self.assertIn("not configured", res["reason"])
        with RunRepo(config='[reviewer]\ncommand = "reviewer-x"\n') as r:
            write(os.path.join(temper_record.run_dir(r.run, r.repo), "preflight.json"),
                  json.dumps({"reviewer_run": False}))
            res = tr.second_family_review(r.repo, r.run)
            self.assertEqual(res["reason"], "did not respond at preflight")
        with RunRepo(config='[reviewer]\ncommand = "no-such-reviewer-binary-xyz"\n') as r:
            res = tr.second_family_review(r.repo, r.run)
            self.assertEqual(res["status"], "not run")
            self.assertIn("could not start", res["reason"])

    def second_family_dispatch(self, r):
        d = [e for e in events(r.repo, r.run, "dispatch") if e["role"] == "second-family"]
        self.assertEqual(len(d), 1)
        self.assertTrue(d[0]["outcome"].startswith("not run: "), d[0]["outcome"])
        self.assertIn("Second-family reviewer: not run: ", section(r.body(), 7))
        return d[0]

    def test_a_reviewer_that_never_started_records_no_duration(self):
        # RV10: not configured, no response at preflight, an unparsable or empty command, or one that can't start
        cases = (
            (None, None, "not configured"),
            ('[reviewer]\ncommand = "reviewer-x"\n', {"reviewer_run": False}, "did not respond at preflight"),
            ('[reviewer]\ncommand = "reviewer \'unterminated"\n', None, "bad command"),
            # config strips the command, so a command that splits to nothing is reached by patching the split
            ('[reviewer]\ncommand = "reviewer-x"\n', None, "empty command"),
            ('[reviewer]\ncommand = "no-such-reviewer-binary-xyz"\n', None, "could not start"),
        )
        for config, preflight, reason in cases:
            with self.subTest(reason=reason):
                r = RunRepo(config=config).__enter__()
                self.addCleanup(r.__exit__, None, None, None)
                if preflight is not None:
                    write(os.path.join(temper_record.run_dir(r.run, r.repo), "preflight.json"), json.dumps(preflight))
                r.finish_one()
                with mock.patch.object(tr.shlex, "split", return_value=[]) if reason == "empty command" \
                        else contextlib.nullcontext():
                    res = tr.second_family_review(r.repo, r.run, specs=["docs/temper/specs/alpha.md"])
                self.assertEqual(res["status"], "not run")
                self.assertIn(reason, res["reason"])
                self.assertNotIn("duration", self.second_family_dispatch(r))

    def test_a_reviewer_that_started_then_failed_records_the_time_it_ran(self):
        for mode, reason, kw in (("sleep", "timed out", {"timeout": 0.3}), ("exit", "exit 3", {}),
                                 ("none", "returned no verdict", {}), ("invalid", "invalid verdict", {})):
            with self.subTest(mode=mode):
                r, res = self.run_reviewer(mode, **kw)
                self.assertIn(reason, res["reason"])
                d = self.second_family_dispatch(r)
                self.assertGreater(d["duration"], 0)
                if mode == "sleep":
                    self.assertGreaterEqual(d["duration"], 0.3)


class GatedRunRepo(RunRepo):
    """RunRepo with the tamper gate on, as for a run started with run-start."""

    def __enter__(self):
        self.cm = temp_git_repo()
        self.repo = os.path.realpath(self.cm.__enter__())
        write(os.path.join(self.repo, ".gitignore"), ".temper/\n")
        write(os.path.join(self.repo, "docs/temper/plans/plan.md"), PLAN)
        write(os.path.join(self.repo, "docs/temper/specs/alpha.md"), SPEC)
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-q", "-m", "fixture")
        g(self.repo, "switch", "-q", "-c", "temper/fixture")
        self.run = temper_record.new_run("fixture", cwd=self.repo, harness="codex")
        tr.init_run(self.repo, self.run, "docs/temper/plans/plan.md", tamper_gate=True)
        return self

    def finish_one(self):
        lane = tr.start_task(self.repo, self.run, 1)
        write(os.path.join(lane["path"], "one.txt"), "one\n")
        tr.commit_task(self.repo, self.run, 1, "feat", "do one", ["one.txt"])
        tr.tamper_check(self.repo, self.run, 1)
        tr.finish_task(self.repo, self.run, 1)


class FinalCoverageTests(unittest.TestCase):
    """FL13: what is pushed is what the final review covered; only docs-only docs commits may follow."""

    def final_review(self, r):
        tr.tamper_check(r.repo, r.run, "final")
        tr.dispose_review(r.repo, r.run, "final", VALID, reviewer="main")

    def test_render_refuses_until_the_final_review_covers_head(self):
        with GatedRunRepo() as r:
            r.finish_one()
            with self.assertRaises(tp.PRError) as cm:
                r.body()
            self.assertIn("tamper %s final" % r.run, str(cm.exception))
            self.final_review(r)
            r.body()
            # doc-sync after the final review: allowed
            write(os.path.join(r.repo, "docs/temper/specs/alpha.md"), SPEC + "\nSettled: empty input.\n")
            tr.commit_task(r.repo, r.run, "docs", "docs", "doc-sync", ["docs/temper/specs/alpha.md"])
            r.body()
            # a code fix after it: refused until the final review runs again
            write(os.path.join(r.repo, "one.txt"), "one, fixed\n")
            tr.commit_task(r.repo, r.run, "final", "fix", "late fix", ["one.txt"])
            with self.assertRaises(tp.PRError) as cm:
                r.body()
            self.assertIn("not a docs commit", str(cm.exception))
            self.final_review(r)
            r.body()

    def test_a_docs_tagged_commit_outside_the_docs_root_is_refused(self):
        with GatedRunRepo() as r:
            r.finish_one()
            self.final_review(r)
            write(os.path.join(r.repo, "one.txt"), "sneaky\n")
            g(r.repo, "commit", "-q", "-am", "docs: x", "--trailer", "Temper-Run: %s" % r.run,
              "--trailer", "Temper-Task: docs")
            with self.assertRaises(tp.PRError) as cm:
                r.body()
            self.assertIn("outside docs/temper/", str(cm.exception))

    def test_a_reviewer_that_disposed_before_head_moved_is_refused(self):
        with GatedRunRepo() as r:
            r.finish_one()
            tr.dispose_review(r.repo, r.run, "final", VALID, reviewer="security")
            write(os.path.join(r.repo, "one.txt"), "fixed\n")
            tr.commit_task(r.repo, r.run, "final", "fix", "fix", ["one.txt"])
            self.final_review(r)  # main and the tamper scan cover HEAD; security does not
            with self.assertRaises(tp.PRError) as cm:
                r.body()
            self.assertIn("security final reviewer", str(cm.exception))

    def test_an_unresolved_real_fork_is_refused_then_leads_the_pr_when_shipped(self):
        with GatedRunRepo() as r:
            r.finish_one()
            self.final_review(r)
            fork = dict(VALID["findings"][0], summary="anyone can read it", matters="harm", security=True,
                        breaks_relied_behaviour=True)
            tr.dispose_review(r.repo, r.run, "final", {"findings": [fork]}, reviewer="security")
            with self.assertRaises(tp.PRError) as cm:
                r.body()
            self.assertIn("anyone can read it", str(cm.exception))
            tr.final_round(r.repo, r.run, answer="ship", recommended="ship")
            self.assertIn("**Blocker:** anyone can read it", section(r.body(), 2))

    def test_shipping_without_a_reviewer_that_could_not_run_renders_and_names_it(self):
        with GatedRunRepo() as r:
            r.finish_one()
            bug = dict(VALID["findings"][0], summary="bug", matters="worse", reason="it worked before")
            tr.dispose_review(r.repo, r.run, "final", {"findings": [bug]}, reviewer="second-family")
            self.final_review(r)
            write(os.path.join(r.repo, "one.txt"), "one\ntwo\n")
            tr.commit_task(r.repo, r.run, "final", "fix", "fix", ["one.txt"])
            self.final_review(r)
            self.assertTrue(tr.final_round(r.repo, r.run, absent=["second-family"])["stop"])
            with self.assertRaises(tp.PRError) as cm:
                r.body()
            self.assertIn("final-round %s" % r.run, str(cm.exception))
            tr.final_round(r.repo, r.run, answer="ship", recommended="ship")
            att = section(r.body(), 2)
            self.assertIn("**Blocker:** bug", att)
            self.assertIn("**Blocker:** the second-family final reviewer could not run", att)

    def test_gears_2_and_3_need_the_main_final_reviewer(self):
        with GatedRunRepo() as r:  # gear 3
            r.finish_one()
            tr.tamper_check(r.repo, r.run, "final")
            tr.dispose_review(r.repo, r.run, "final", VALID, reviewer="second-family")
            with self.assertRaises(tp.PRError) as cm:
                r.body()
            self.assertIn("--reviewer main", str(cm.exception))
            tr.dispose_review(r.repo, r.run, "final", VALID, reviewer="main")
            r.body()
        with GatedRunRepo() as r:
            with tr._locked(r.repo, r.run) as st:  # a gear 1 run has no main final reviewer (FL2)
                st["gear"] = 1
            r.finish_one()
            tr.tamper_check(r.repo, r.run, "final")
            r.body()


class BlockedPRTests(unittest.TestCase):
    """FL13: a PR whose body lists a blocker opens as a draft; a follow-up changes the tag and the
    draft state only as far as temper set them."""

    def cli(self, r, *args, run=None, inp=None):
        out = os.path.join(r.repo, ".temper", "body.md")
        args = ["render", run or r.run, "--out", out, "--repo", r.repo, *args]
        if inp is not None:
            path = os.path.join(r.repo, ".temper", "input", "pr.json")
            write(path, json.dumps(inp))
            args += ["--input", path]
        proc = subprocess.run([sys.executable, os.path.join(REPO, "scripts", "temper_pr.py"), *args],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def follow(self, r):
        """End the PR's first run, with its commit on the branch, and start a follow-up."""
        g(r.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        r.finish_one()
        tr.end_run(r.repo, r.run, "pr-open", pr=7)
        temper_record.compact_run(r.run, cwd=r.repo)
        run = temper_record.new_run("follow", cwd=r.repo, harness="codex")
        plan = os.path.join(r.repo, ".temper", "input", run, "plan.md")
        write(plan, PLAN)
        tr.init_run(r.repo, run, plan, gear=2)
        return run

    def update(self, r, run, title, draft, *args, inp=None):
        """What render makes of the open PR: (title, the commands after the push, the note)."""
        view = os.path.join(r.repo, ".temper", "input", "view.json")
        write(view, json.dumps({"number": 7, "title": title, "isDraft": draft}))
        res = self.cli(r, "--pr-view", view, *args, run=run, inp=inp)
        self.assertEqual(res["commands"][0], "git push -u origin temper/fixture")
        return res["title"], [shlex.split(c) for c in res["commands"][1:]], res["note"]

    EDIT = ["gh", "pr", "edit", "7", "--body-file"]

    def test_a_blocker_from_any_source_opens_a_tagged_draft(self):
        def event(r):
            r.ev({"ev": "blocker", "summary": "final review: open defect"})

        def lane(r):
            tr.start_task(r.repo, r.run, 1)
            tr.block_task(r.repo, r.run, 1, "stuck")

        for name, make, inp in (("event", event, None), ("task", lane, None),
                                ("input", lambda r: None, {"blockers": ["needs a key"]})):
            with self.subTest(source=name), RunRepo() as r:
                make(r)
                res = self.cli(r, "--title", "Add one", "--base", "main", inp=inp)
                self.assertTrue(res["blocked"])
                self.assertEqual(res["title"], "[Blocked] Add one")
                create = shlex.split(res["commands"][1])
                self.assertEqual(create[:4], ["gh", "pr", "create", "--draft"])
                self.assertEqual(create[create.index("--title") + 1], "[Blocked] Add one")
                normal = shlex.split(res["if_draft_refused"])
                self.assertEqual(normal, [x for x in create if x != "--draft"])
                self.assertEqual(self.cli(r, "--title", "[Blocked] Add one", inp=inp)["title"], "[Blocked] Add one")

    def test_no_blocker_opens_a_normal_pr_whatever_record_text_says(self):
        with RunRepo() as r:
            r.ev({"ev": "alert", "kind": "human_action", "summary": "x - **Blocker:** not one"})
            res = self.cli(r, "--title", "Add one", inp={"flags": ["- **Blocker:** nor this"]})
            self.assertFalse(res["blocked"])
            self.assertNotIn("if_draft_refused", res)
            self.assertTrue(res["commands"][1].startswith("gh pr create --head temper/fixture --title 'Add one'"))

    def test_render_keeps_the_input_in_the_record_for_the_next_run(self):
        with RunRepo() as r:
            self.cli(r, inp={"what": "One.", "blockers": ["needs a key"], "flags": ["look here"]})
            run = self.follow(r)
            body = tp.render(run, {}, r.repo, earlier=[r.run])
            self.assertIn("**Blocker:** needs a key", body)
            self.assertNotIn("look here", body)

    def test_a_follow_ups_new_blocker_makes_a_ready_pr_a_tagged_draft(self):
        with RunRepo() as r:
            run = self.follow(r)
            inp = {"blockers": ["needs a key"]}
            title, cmds, _ = self.update(r, run, "Add one", False, "--run", r.run, inp=inp)
            self.assertEqual(title, "[Blocked] Add one")
            # the tag goes on first, so a refused draft is still tagged
            self.assertEqual((cmds[0][:5], cmds[0][6:]), (self.EDIT, ["--title", "[Blocked] Add one"]))
            self.assertEqual(cmds[1:], [["gh", "pr", "ready", "7", "--undo"]])
            # marked ready by the user, tag and all: a new blocker makes it a draft again, with one tag
            title, cmds, _ = self.update(r, run, "[Blocked] Add one", False, "--run", r.run, inp=inp)
            self.assertEqual((title, len(cmds[0]), cmds[1][-1]), ("[Blocked] Add one", 6, "--undo"))
            # a draft already: the user's own (no tag), or temper's
            for name in ("Add one", "[Blocked] Add one"):
                title, cmds, _ = self.update(r, run, name, True, "--run", r.run, inp=inp)
                self.assertEqual((title, len(cmds), len(cmds[0])), (name, 1, 6))

    def test_the_last_blocker_gone_marks_ready_only_a_draft_temper_tagged(self):
        with RunRepo() as r:
            run = self.follow(r)
            title, cmds, note = self.update(r, run, "[Blocked] Add  it's one", True, "--run", r.run)
            self.assertEqual((title, note), ("Add  it's one", None))
            self.assertEqual(cmds[0][6:], ["--title", "Add  it's one"])
            self.assertEqual(cmds[1:], [["gh", "pr", "ready", "7"]])
            title, cmds, _ = self.update(r, run, "[Blocked] Add one", False, "--run", r.run)
            self.assertEqual((title, len(cmds)), ("Add one", 1))
            for draft in (True, False):
                title, cmds, _ = self.update(r, run, "Add one", draft, "--run", r.run)
                self.assertEqual((title, len(cmds), len(cmds[0])), ("Add one", 1, 6))

    def test_only_older_blockers_leave_the_pr_as_it_is(self):
        with RunRepo() as r:
            r.ev({"ev": "blocker", "summary": "shipped with this open"})
            run = self.follow(r)
            for name, draft in (("Add one", False), ("[Blocked] Add one", True), ("[Blocked] Add one", False)):
                title, cmds, _ = self.update(r, run, name, draft, "--run", r.run)
                self.assertEqual((title, len(cmds), len(cmds[0])), (name, 1, 6))

    def test_an_earlier_run_that_was_not_read_keeps_the_draft_and_says_so(self):
        with RunRepo() as r:
            run = self.follow(r)
            for args in ((), ("--run", r.run, "--run", "20200101-gone-abcd")):  # not named; no record here
                title, cmds, note = self.update(r, run, "[Blocked] Add one", True, *args)
                self.assertEqual((title, len(cmds), len(cmds[0])), ("[Blocked] Add one", 1, 6))
                self.assertIn("20200101-gone-abcd" if args else r.run, note)
            record = os.path.join(temper_record.run_dir(r.run, r.repo), "run.jsonl")
            with open(record, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
            head = dict(json.loads(lines[0]), dropped={"events": 2})  # cut to size: a blocker may be gone
            write(record, "\n".join([json.dumps(head)] + lines[1:]) + "\n")
            title, cmds, note = self.update(r, run, "[Blocked] Add one", True, "--run", r.run)
            self.assertEqual(title, "[Blocked] Add one")
            self.assertIn(r.run, note)

    def test_an_earlier_follow_up_blocked_before_any_commit_is_not_forgotten(self):
        with RunRepo() as r:
            blocked = self.follow(r)
            tr.start_task(r.repo, blocked, 1)
            tr.block_task(r.repo, blocked, 1, "needs a key")  # no commit, so no trailer names this run
            tr.end_run(r.repo, blocked, "pr-open", pr=7)
            temper_record.compact_run(blocked, cwd=r.repo)
            run = temper_record.new_run("again", cwd=r.repo, harness="codex")
            plan = os.path.join(r.repo, ".temper", "input", run, "plan.md")
            write(plan, PLAN)
            tr.init_run(r.repo, run, plan, gear=2)
            title, cmds, note = self.update(r, run, "[Blocked] Add one", True, "--run", r.run)
            self.assertEqual((title, len(cmds), len(cmds[0])), ("[Blocked] Add one", 1, 6))
            self.assertIn(blocked, note)
            # a run on another branch isn't on this PR
            path = os.path.join(temper_record.run_dir(blocked, r.repo), "state.json")
            with open(path, encoding="utf-8") as fh:
                state = json.load(fh)
            write(path, json.dumps(dict(state, branch="other")))
            self.assertIsNone(self.update(r, run, "[Blocked] Add one", True, "--run", r.run)[2])

    def test_a_shipped_finding_a_later_review_resolved_is_no_longer_a_blocker(self):
        with RunRepo() as r:
            bug = dict(VALID["findings"][0], summary="bug", matters="worse", reason="it worked before")
            g(r.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            write(os.path.join(r.repo, "one.txt"), "one\n")
            tr.commit_task(r.repo, r.run, "final", "fix", "one", ["one.txt"])
            tr.dispose_review(r.repo, r.run, "final", {"findings": [bug]})
            tr.final_round(r.repo, r.run, answer="ship", recommended="ship")
            self.assertIn("**Blocker:** bug", r.body())
            tr.end_run(r.repo, r.run, "pr-open", pr=7)
            temper_record.compact_run(r.run, cwd=r.repo)
            run = temper_record.new_run("follow", cwd=r.repo, harness="codex")
            plan = os.path.join(r.repo, ".temper", "plan.md")
            write(plan, PLAN)
            tr.init_run(r.repo, run, plan, gear=2)
            tr.dispose_review(r.repo, run, "final", {"findings": []})
            self.assertIn("**Blocker:** bug", tp.render(run, {}, r.repo, earlier=[r.run]))  # nothing links the two
            tr.dispose_review(r.repo, run, "final", {"findings": [bug]})
            tr.dispose_review(r.repo, run, "final", {"findings": []})
            self.assertNotIn("**Blocker", tp.render(run, {}, r.repo, earlier=[r.run]))

    def test_a_pr_view_that_is_not_one_names_the_fix(self):
        with RunRepo() as r:
            path = os.path.join(r.repo, ".temper", "view.json")
            for text in ("not json", "[]", '{"number": 7, "title": "x"}'):
                write(path, text)
                with self.assertRaises(tp.PRError) as cm:
                    tp.read_pr_view(path)
                self.assertIn("gh pr view <n> --json number,title,isDraft", str(cm.exception))


class Round1AttentionTests(unittest.TestCase):
    def test_blockers_with_no_task_or_no_blocked_lane_are_listed(self):
        with RunRepo() as r:
            r.ev({"ev": "blocker", "summary": "final review: open defect in the parser"})
            r.ev({"ev": "blocker", "task": 1, "summary": "a blocker no lane backs"})
            att = section(r.body(), 2)
            self.assertIn("**Blocker:** final review: open defect in the parser", att)
            self.assertIn("**Blocker (task 1):** a blocker no lane backs", att)
            tr.start_task(r.repo, r.run, 1)
            tr.block_task(r.repo, r.run, 1, "review cap")
            att = section(r.body(), 2)
            self.assertEqual(att.count("Blocker (task 1)"), 1)  # the blocked lane backs task 1's blocker
            self.assertIn("final review: open defect", att)

    def test_a_blocker_cleared_by_a_restart_leaves_the_pr(self):
        with RunRepo() as r:
            tr.start_task(r.repo, r.run, 1)
            tr.block_task(r.repo, r.run, 1, "worker timeout twice")
            self.assertIn("Blocker (task 1)", section(r.body(), 2))
            tr.restart_task(r.repo, r.run, 1, reset_limits=True, ruling="the user fixed the environment")
            self.assertNotIn("Blocker (task 1)", section(r.body(), 2))
            tr.start_task(r.repo, r.run, 1)
            tr.block_task(r.repo, r.run, 1, "worker timeout twice")  # blocked again: shown again
            self.assertEqual(section(r.body(), 2).count("Blocker (task 1)"), 1)
            tr.restart_task(r.repo, r.run, 1)
            self.assertNotIn("Blocker (task 1)", section(r.body(), 2))

    def test_sensitive_paths_and_approval_classes_come_from_the_merge_base(self):
        security = ("# Security\n\n## Sensitive paths\n\n- `**/auth/**`\n\n## Approval classes\n\n"
                    "- migrations\n- new dependencies\n- ops changes: `ops/**`\n- CI files\n")
        with RunRepo() as r:
            default = [b for b in g(r.repo, "branch", "--format=%(refname:short)").split() if b != "temper/fixture"][0]
            g(r.repo, "switch", "-q", default)
            write(os.path.join(r.repo, "docs/temper/security.md"), security)
            g(r.repo, "add", "docs/temper/security.md")
            g(r.repo, "commit", "-q", "-m", "security file")
            g(r.repo, "switch", "-q", "temper/fixture")
            g(r.repo, "merge", "-q", "--ff-only", default)
            self.assertEqual(section(r.body(), 2), tp.NOTHING)
            for f in ("src/auth/login.py", "db/migrations/001.sql", "package.json", "ops/deploy.sh", "x.py"):
                write(os.path.join(r.repo, f), "x\n")
            # the branch relaxes its own security file: render still reads the merge-base's
            write(os.path.join(r.repo, "docs/temper/security.md"), "# Security\n")
            g(r.repo, "add", "-A")
            g(r.repo, "commit", "-q", "-m", "change")
            att = section(r.body(), 2)
            self.assertIn("**Sensitive paths touched** (security file at the merge-base): `src/auth/login.py`", att)
            self.assertIn("**Approval class (migrations):** `db/migrations/001.sql`", att)
            self.assertIn("**Approval class (new dependencies):** `package.json`", att)
            self.assertIn("**Approval class (ops changes):** `ops/deploy.sh`", att)
            self.assertNotIn("CI files", att)
            self.assertNotIn("x.py", att)


class SecondFamilySpecPathTests(unittest.TestCase):
    def test_spec_paths_outside_the_checkout_or_through_symlinks_are_refused(self):
        with RunRepo(config=reviewer_config(".temper/stub.py")) as r:
            write(os.path.join(r.repo, ".temper", "stub.py"), STUB % ("valid", json.dumps(VALID)))
            r.finish_one()
            outside = os.path.join(os.path.dirname(r.repo), "secret-%s.md" % r.run)
            write(outside, "secret\n")
            self.addCleanup(os.remove, outside)
            os.symlink(outside, os.path.join(r.repo, "docs", "link.md"))
            os.symlink(os.path.join(r.repo, "docs", "temper"), os.path.join(r.repo, "dlink"))
            for spec, why in ((outside, "outside"), ("../secret-%s.md" % r.run, "outside"),
                              ("docs/link.md", "symlink"), ("dlink/specs/alpha.md", "symlink")):
                with self.subTest(spec=spec):
                    with self.assertRaises(tr.RunError) as cm:
                        tr.second_family_review(r.repo, r.run, specs=[spec])
                    self.assertIn(why, str(cm.exception))
            res = tr.second_family_review(r.repo, r.run, specs=["docs/temper/specs/alpha.md"])
            self.assertEqual(res["status"], "ran", res["reason"])


if __name__ == "__main__":
    unittest.main()
