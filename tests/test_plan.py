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


def mk(i, files, depends=()):
    return {"id": i, "files": files, "depends": list(depends)}


class ScheduleTests(unittest.TestCase):
    def test_lanes_3(self):
        tasks = [mk(1, ["a.py"]), mk(2, ["b.py"], [1]), mk(3, ["src/x.py"]),
                 mk(4, ["src/**"]), mk(5, ["package-lock.json"]), mk(6, ["c.py"]),
                 mk(7, ["d.py"]), mk(8, ["e.py"])]
        # 1 landed, 3 running: 2 ok; 4 overlaps 3; 5 hotspot; 6 ok; lanes cap = 3
        self.assertEqual(tp.schedule(tasks, [1], [3], 3), [2, 6])
        self.assertEqual(tp.schedule(tasks, [], [], 3), [1, 3, 6])  # 2 unmet, 4 overlaps 3
        self.assertEqual(tp.schedule(tasks, [1], [3, 6, 7], 3), [])

    def test_extra_hotspot_and_glob(self):
        tasks = [mk(1, ["docs/gen/a.md"]), mk(2, ["dist/x"]), mk(3, ["dist/**"])]
        # extra hotspot: task 1 waits for an idle run, then starts alone
        self.assertEqual(tp.schedule(tasks, [], [], 3, ["docs/gen/**"]), [1])
        self.assertEqual(tp.schedule(tasks, [], [2], 3, ["docs/gen/**"]), [])
        self.assertTrue(tp.paths_overlap("dist/**", "dist/x"))
        self.assertFalse(tp.paths_overlap("src/a.py", "src/b.py"))
        self.assertTrue(tp.paths_overlap("src/", "src/b.py"))

    def test_hotspot_runs_alone(self):
        tasks = [mk(1, ["a"]), mk(2, ["package-lock.json"]), mk(3, ["c"])]
        # nothing running: the ready hotspot task starts, alone
        self.assertEqual(tp.schedule(tasks, [1], [], 3), [2])
        # while anything runs it waits; others may start
        self.assertEqual(tp.schedule(tasks, [1], [3], 3), [])
        self.assertEqual(tp.schedule(tasks, [], [], 3), [1, 3])
        # while it runs, nothing else starts
        self.assertEqual(tp.schedule(tasks, [1], [2], 3), [])
        # lanes = 1: it simply runs in its turn
        self.assertEqual(tp.schedule(tasks, [1], [], 1), [2])

    def test_overlap_with_running_blocks(self):
        tasks = [mk(1, ["src/a.py"]), mk(2, ["src/**"]), mk(3, ["docs/x.md"])]
        self.assertEqual(tp.schedule(tasks, [], [1], 3), [3])

    def test_overlap_segment_aware(self):
        o = tp.paths_overlap
        self.assertFalse(o("src/**", "package-lock.json"))
        self.assertFalse(o("**/package-lock.json", "src/a.py"))
        self.assertFalse(o("*.lock", "src/**"))
        self.assertTrue(o("src/**", "**/package-lock.json"))  # src/package-lock.json
        self.assertTrue(o("**/package-lock.json", "web/package-lock.json"))
        self.assertTrue(o("dist", "dist/**"))
        self.assertTrue(o("src", "src/**"))
        self.assertTrue(o("dist/**", "dist/x"))
        self.assertFalse(o("dist/**", "distant/x"))
        self.assertTrue(o("a/*/c.py", "a/b/*.py"))
        self.assertFalse(o("a/*/c.py", "a/b/d.py"))

    def test_hotspot_rule_is_stricter_than_overlap(self):
        hs = tp.DEFAULT_HOTSPOTS
        def hot(*files):
            return tp.touches_hotspot(mk(1, list(files)), hs)
        self.assertFalse(hot("src/**"))
        self.assertFalse(hot("tests/fixtures/specs/"))
        self.assertFalse(hot("src/"))
        self.assertTrue(hot("dist/"))
        self.assertTrue(hot("dist/**"))
        self.assertTrue(hot("dist"))
        self.assertTrue(hot("web/package-lock.json"))
        self.assertTrue(hot("package-lock.json"))
        self.assertTrue(hot("db/migrations"))
        self.assertTrue(hot("src/generated/x.py"))
        self.assertTrue(hot("src/generated/"))
        self.assertTrue(tp.touches_hotspot(mk(1, ["docs/gen/a.md"]), ["docs/gen/**"]))
        # parallel plans stay parallel: broad globs do not serialise
        tasks = [mk(1, ["src/**"]), mk(2, ["tests/fixtures/"])]
        self.assertEqual(tp.schedule(tasks, [], [], 3), [1, 2])

    def test_lanes_1_unready_first_blocks_free_later(self):
        tasks = [mk(1, ["a"], [2]), mk(2, ["b"])]
        self.assertEqual(tp.schedule(tasks, [], [], 1), [])

    def test_trailing_slash_dir_vs_glob(self):
        o = tp.paths_overlap
        self.assertTrue(o("src/", "src/**/x.py"))
        self.assertTrue(o("src/", "**/x.py"))
        self.assertFalse(o("src/", "tests/**"))
        self.assertTrue(o("src/", "src/*.py"))

    def test_glob_vs_glob_segments(self):
        self.assertFalse(tp.paths_overlap("a/*/c.py", "a/*/d.py"))
        self.assertTrue(tp.paths_overlap("a/*/c.py", "a/*/*.py"))

    def test_plain_src_task_is_not_hotspot(self):
        t = mk(1, ["scripts/x.py", "tests/test_x.py", "build/y"])
        self.assertFalse(tp.touches_hotspot(t, tp.DEFAULT_HOTSPOTS))

    def test_lanes_1_strict_order(self):
        tasks = [mk(1, ["a"]), mk(2, ["b"], [1]), mk(3, ["c"])]
        self.assertEqual(tp.schedule(tasks, [], [], 1), [1])
        self.assertEqual(tp.schedule(tasks, [1], [], 1), [2])
        self.assertEqual(tp.schedule(tasks, [], [1], 1), [])
        # task 3 is free, but task 2 comes first and is not landed
        self.assertEqual(tp.schedule(tasks, [1], [2], 1), [])

    def test_unordered_numbers_use_plan_order(self):
        tasks = [mk(5, ["a"]), mk(2, ["b"])]
        self.assertEqual(tp.schedule(tasks, [], [], 3), [5, 2])
        self.assertEqual(tp.schedule(tasks, [], [], 1), [5])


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

    def test_next(self):
        path = self.fixture()
        r = self.run_cli("next", path, "--lanes", "3")
        self.assertEqual((r.returncode, r.stdout.split()), (0, ["1", "3"]))
        r = self.run_cli("next", path, "--landed", "1", "--running", "3", "--lanes", "3")
        self.assertEqual(r.stdout.split(), ["2"])
        r = self.run_cli("next", path, "--lanes", "1")
        self.assertEqual(r.stdout.split(), ["1"])
        r = self.run_cli("next", path, "--lanes", "3", "--hotspot", "a.py")
        self.assertEqual(r.stdout.split(), ["1"])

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
