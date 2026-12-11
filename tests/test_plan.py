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


if __name__ == "__main__":
    unittest.main()
