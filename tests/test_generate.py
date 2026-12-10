import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "build"))
import generate  # noqa: E402

FIXTURE_SRC = os.path.join(ROOT, "tests", "fixtures", "generate", "src")
SCRIPT = os.path.join(ROOT, "build", "generate.py")


def run(*args):
    return subprocess.run([sys.executable, SCRIPT, *args], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True)


class GenerateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="temper-gen-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.dist = os.path.join(self.tmp, "dist")

    def read(self, *parts):
        with open(os.path.join(self.dist, *parts), encoding="utf-8") as fh:
            return fh.read()

    def gen(self, src=FIXTURE_SRC):
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_skill_renders_per_harness(self):
        self.gen()
        cc = self.read("claude-code", "skills", "setup", "SKILL.md")
        cx = self.read("codex", "skills", "demo-setup", "SKILL.md")
        self.assertIn("name: setup\n", cc)
        self.assertIn("Run /demo:setup on claude-code. Use AskUserQuestion to ask.", cc)
        self.assertIn("name: demo-setup\n", cx)
        self.assertIn("Run $demo-setup on codex. Use ask the user in chat to ask.", cx)
        self.assertFalse(os.path.exists(os.path.join(self.dist, "codex", "skills", "setup")))
        self.assertEqual(self.read("codex", "skills", "demo-setup", "reference.md"), "Reference for codex.\n")

    def test_manifests(self):
        self.gen()
        cc = json.loads(self.read("claude-code", ".claude-plugin", "plugin.json"))
        cx = json.loads(self.read("codex", ".codex-plugin", "plugin.json"))
        self.assertEqual(self.read("codex", "plugin.json"), self.read("codex", ".codex-plugin", "plugin.json"))
        self.assertEqual(cx, json.loads(self.read("codex", "plugin.json")))
        for m in (cc, cx):
            self.assertEqual((m["name"], m["version"], m["description"]), ("demo", "1.2.3", "Demo plugin."))

    def test_agents_per_harness(self):
        self.gen()
        md = self.read("claude-code", "agents", "worker.md")
        self.assertTrue(md.startswith("---\nname: worker\n"))
        self.assertIn("model: sonnet\n", md)
        self.assertIn("effort: medium\n", md)
        self.assertIn("tools: Read, Bash\n", md)
        self.assertIn("Use AskUserQuestion sparingly.", md)
        with open(os.path.join(self.dist, "codex", "agents", "worker.toml"), "rb") as fh:
            t = tomllib.load(fh)
        self.assertEqual(t["name"], "worker")
        self.assertNotIn("model", t)
        self.assertNotIn("model_reasoning_effort", t)
        self.assertIn('Say "quoted" things.', t["developer_instructions"])
        self.assertIn("ask the user in chat", t["developer_instructions"])
        self.assertNotIn("tools", t)
        self.assertFalse(os.path.exists(os.path.join(self.dist, "codex", "agents", "worker.md")))

    def test_agent_prefix_per_harness(self):
        src = os.path.join(self.tmp, "src")
        shutil.copytree(FIXTURE_SRC, src)
        with open(os.path.join(src, "harness.toml"), "a", encoding="utf-8") as fh:
            fh.write('\n[codex.agents]\nprefix = "temper-"\n')
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.dist, "codex", "agents", "temper-worker.toml"), "rb") as fh:
            self.assertEqual(tomllib.load(fh)["name"], "temper-worker")
        self.assertFalse(os.path.exists(os.path.join(self.dist, "codex", "agents", "worker.toml")))
        self.assertTrue(self.read("claude-code", "agents", "worker.md").startswith("---\nname: worker\n"))
        with open(os.path.join(src, "harness.toml"), "a", encoding="utf-8") as fh:
            fh.write('suffix = "x"\n')
        r = run("--src", src, "--dist", self.dist)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("only `prefix`", r.stdout + r.stderr)

    def test_rules_only_for_codex(self):
        self.gen()
        self.assertIn("# codex", self.read("codex", "rules", "default.rules"))
        self.assertFalse(os.path.exists(os.path.join(self.dist, "claude-code", "rules")))

    def test_scripts_schemas_and_models_ship_in_both_trees(self):
        self.gen()
        for h in ("claude-code", "codex"):
            for rel in (("scripts", "demo.py"), ("schemas", "demo.json")):
                with open(os.path.join(FIXTURE_SRC, "..", *rel), "rb") as fh:
                    src = fh.read()
                with open(os.path.join(self.dist, h, *rel), "rb") as fh:
                    self.assertEqual(fh.read(), src)
            with open(os.path.join(FIXTURE_SRC, "models.toml"), "rb") as fh:
                with open(os.path.join(self.dist, h, "models.toml"), "rb") as out:
                    self.assertEqual(out.read(), fh.read())
        self.assertTrue(os.access(os.path.join(self.dist, "codex", "scripts", "demo.py"), os.X_OK))
        # a hand edit of a shipped script fails --check
        with open(os.path.join(self.dist, "codex", "scripts", "demo.py"), "a") as fh:
            fh.write("# edit\n")
        r = run("--check", "--src", FIXTURE_SRC, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("differs: codex/scripts/demo.py", r.stderr)

    def test_check_ignores_pycache_and_pyc_in_dist(self):
        self.gen()
        cache = os.path.join(self.dist, "codex", "scripts", "__pycache__")
        os.makedirs(cache)
        with open(os.path.join(cache, "demo.cpython-312.pyc"), "wb") as fh:
            fh.write(b"x")
        with open(os.path.join(self.dist, "codex", "scripts", "stray.pyc"), "wb") as fh:
            fh.write(b"x")
        r = run("--check", "--src", FIXTURE_SRC, "--dist", self.dist)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.gen()  # regenerate wipes them without complaint
        self.assertFalse(os.path.exists(cache))

    def test_generating_twice_is_identical(self):
        self.gen()
        first = generate.read_tree(self.dist)
        self.gen()
        self.assertEqual(first, generate.read_tree(self.dist))
        self.assertEqual(first, generate.with_marker(generate.generate(FIXTURE_SRC)))

    def test_check_passes_when_current(self):
        self.gen()
        r = run("--check", "--src", FIXTURE_SRC, "--dist", self.dist)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_check_fails_on_hand_edit_and_names_fix(self):
        self.gen()
        path = os.path.join(self.dist, "codex", "skills", "demo-setup", "SKILL.md")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("hand edit\n")
        r = run("--check", "--src", FIXTURE_SRC, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("python3 build/generate.py", r.stderr)
        self.assertIn("differs: codex/skills/demo-setup/SKILL.md", r.stderr)

    def test_check_fails_on_missing_and_extra_files(self):
        self.gen()
        os.remove(os.path.join(self.dist, "claude-code", "agents", "worker.md"))
        with open(os.path.join(self.dist, "codex", "stray.txt"), "w") as fh:
            fh.write("x")
        r = run("--check", "--src", FIXTURE_SRC, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("missing: claude-code/agents/worker.md", r.stderr)
        self.assertIn("unexpected: codex/stray.txt", r.stderr)

    def test_check_fails_when_source_changed(self):
        self.gen()
        src = os.path.join(self.tmp, "src")
        shutil.copytree(FIXTURE_SRC, src)
        with open(os.path.join(src, "skills", "setup", "reference.md"), "w") as fh:
            fh.write("changed\n")
        r = run("--check", "--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("python3 build/generate.py", r.stderr)

    def test_unknown_variable_is_an_error_naming_the_fix(self):
        src = os.path.join(self.tmp, "src")
        shutil.copytree(FIXTURE_SRC, src)
        with open(os.path.join(src, "skills", "setup", "reference.md"), "w") as fh:
            fh.write("{{nope}}\n")
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("nope", r.stderr)
        self.assertIn("harness.toml", r.stderr)

    def test_unmapped_tool_is_an_error(self):
        src = os.path.join(self.tmp, "src")
        shutil.copytree(FIXTURE_SRC, src)
        p = os.path.join(src, "agents", "worker.md")
        with open(p, encoding="utf-8") as fh:
            text = fh.read().replace("tools: read, shell", "tools: read, teleport")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text)
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("teleport", r.stderr)

    def test_missing_front_matter_is_an_error(self):
        src = os.path.join(self.tmp, "src")
        shutil.copytree(FIXTURE_SRC, src)
        with open(os.path.join(src, "skills", "setup", "SKILL.md"), "w") as fh:
            fh.write("# no front matter\n")
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("front matter", r.stderr)

    def copy_src(self):
        src = tempfile.mkdtemp(prefix="src-", dir=self.tmp)
        shutil.rmtree(src)
        shutil.copytree(FIXTURE_SRC, src)
        return src

    def test_front_matter_well_formed_everywhere(self):
        self.gen()
        for h, name in (("claude-code", "setup"), ("codex", "demo-setup")):
            text = self.read(h, "skills", name, "SKILL.md")
            meta, body = generate.parse_front_matter(text, "gen")
            self.assertEqual(meta["name"], name)
            self.assertEqual(meta["description"], "Set up demo: both # not a comment")
            self.assertTrue(body.startswith("# Setup"), body[:20])
            self.assertTrue(text.startswith("---\nname: "))
            self.assertIn("\n---\n# Setup", text)
        text = self.read("claude-code", "agents", "worker.md")
        meta, body = generate.parse_front_matter(text, "gen")
        self.assertEqual(meta["model"], "sonnet")
        self.assertEqual(meta["description"], "Builds a task on claude-code")
        self.assertTrue(body.startswith("You are the worker"))

    def test_yaml_unsafe_values_are_quoted(self):
        for v in ("a: b", "x # y", "[list]", "{map}", 'say "hi"', "true", "123", "- item", "it's: ok"):
            line = generate.front_matter([("k", v)])
            meta, _ = generate.parse_front_matter(line + "body", "t")
            self.assertEqual(meta["k"], v)
        self.assertEqual(generate.front_matter([("k", "plain words")]), "---\nk: plain words\n---\n")

    def test_escape_and_code_fences(self):
        self.gen()
        for h, name in (("claude-code", "setup"), ("codex", "demo-setup")):
            text = self.read(h, "skills", name, "SKILL.md")
            self.assertIn("Literal: {{harness}}", text)
            self.assertIn("token: ${{ secrets.X }}", text)
            self.assertIn("name: {{harness}}\n```", text)
            self.assertIn(f"After fence {h}.", text)

    def test_only_text_suffixes_substituted_exec_bit_and_junk(self):
        src = self.copy_src()
        base = os.path.join(src, "skills", "setup")
        with open(os.path.join(base, "run.sh"), "w") as fh:
            fh.write("echo {{harness}} ${{ x }}\n")
        os.chmod(os.path.join(base, "run.sh"), 0o755)
        with open(os.path.join(base, "blob.bin"), "wb") as fh:
            fh.write(b"\xff\xfe{{harness}}")
        with open(os.path.join(base, ".DS_Store"), "wb") as fh:
            fh.write(b"junk")
        os.makedirs(os.path.join(base, "__pycache__"))
        with open(os.path.join(base, "__pycache__", "x.pyc"), "wb") as fh:
            fh.write(b"junk")
        with open(os.path.join(base, "y.pyc"), "wb") as fh:
            fh.write(b"junk")
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 0, r.stderr)
        d = os.path.join(self.dist, "codex", "skills", "demo-setup")
        self.assertEqual(self.read("codex", "skills", "demo-setup", "run.sh"), "echo {{harness}} ${{ x }}\n")
        with open(os.path.join(d, "blob.bin"), "rb") as fh:
            self.assertEqual(fh.read(), b"\xff\xfe{{harness}}")
        self.assertTrue(os.access(os.path.join(d, "run.sh"), os.X_OK))
        self.assertFalse(os.access(os.path.join(d, "blob.bin"), os.X_OK))
        for junk in (".DS_Store", "__pycache__", "y.pyc"):
            self.assertFalse(os.path.exists(os.path.join(d, junk)), junk)
        os.chmod(os.path.join(d, "run.sh"), 0o644)
        r = run("--check", "--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("exec bit", r.stderr)

    def test_regeneration_removes_stale_files(self):
        self.gen()
        stray = os.path.join(self.dist, "codex", "stray.txt")
        with open(stray, "w") as fh:
            fh.write("x")
        top = os.path.join(self.dist, "README.txt")
        with open(top, "w") as fh:
            fh.write("x")
        self.gen()
        self.assertFalse(os.path.exists(stray))
        self.assertFalse(os.path.exists(top))
        r = run("--check", "--src", FIXTURE_SRC, "--dist", self.dist)
        self.assertEqual(r.returncode, 0, r.stderr)

    def edit(self, src, rel, old, new):
        p = os.path.join(src, *rel.split("/"))
        with open(p, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn(old, text)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text.replace(old, new))

    def test_unknown_front_matter_key_errors(self):
        src = self.copy_src()
        self.edit(src, "agents/worker.md", "tier: standard", "tier: standard\nmodle: x")
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("modle", r.stderr)
        self.assertIn("allowed keys", r.stderr)

    def test_non_utf8_names_file(self):
        src = self.copy_src()
        with open(os.path.join(src, "skills", "setup", "reference.md"), "wb") as fh:
            fh.write(b"\xff\xfe")
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("reference.md", r.stderr)
        self.assertIn("UTF-8", r.stderr)

    def test_unknown_or_missing_tier_errors(self):
        src = self.copy_src()
        self.edit(src, "agents/worker.md", "tier: standard", "tier: bogus")
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("bogus", r.stderr)
        self.assertIn("models.toml", r.stderr)
        self.edit(src, "agents/worker.md", "tier: bogus\n", "")
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("tier", r.stderr)

    def test_skills_mapping_errors(self):
        src = self.copy_src()
        self.edit(src, "harness.toml", '[codex.skills]\nsetup = "demo-setup"',
                  '[codex.skills]\nsetup = "demo-setup"\nghost = "demo-ghost"')
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("ghost", r.stderr)
        src = self.copy_src()
        other = os.path.join(src, "skills", "other")
        os.makedirs(other)
        with open(os.path.join(other, "SKILL.md"), "w") as fh:
            fh.write("---\ndescription: x\n---\nbody\n")
        self.edit(src, "harness.toml", '[codex.skills]\nsetup = "demo-setup"',
                  '[codex.skills]\nsetup = "demo-setup"\nother = "demo-setup"')
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("demo-setup", r.stderr)
        self.assertIn("both become", r.stderr)

    def test_marker_written_and_listed(self):
        self.gen()
        text = self.read(".generated")
        self.assertTrue(text.startswith("generated by build/generate.py; do not edit\n"))
        self.assertIn("codex/plugin.json\n", text)
        os.remove(os.path.join(self.dist, ".generated"))
        r = run("--check", "--src", FIXTURE_SRC, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("missing: .generated", r.stderr)

    def refused(self, dist, src=FIXTURE_SRC, expect="refusing to clear"):
        r = run("--src", src, "--dist", dist)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn(expect, r.stderr)

    def test_refuses_nonempty_dir_without_marker(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        keep = os.path.join(other, "keep.py")
        with open(keep, "w") as fh:
            fh.write("x")
        self.refused(other, expect="no .generated marker")
        self.assertTrue(os.path.exists(keep))

    def test_refuses_symlink_dist(self):
        real = os.path.join(self.tmp, "real")
        os.makedirs(real)
        link = os.path.join(self.tmp, "link")
        os.symlink(real, link)
        self.refused(link, expect="symlink")

    def test_refuses_root_home_and_dirs_containing_src_or_repo(self):
        self.refused("/", expect="root")
        self.refused(os.path.expanduser("~"), expect="home")
        self.refused(self.tmp, src=self.copy_src(), expect="source tree")
        self.refused(ROOT, src=self.copy_src(), expect="repo root")

    def test_empty_existing_dir_is_accepted(self):
        os.makedirs(self.dist)
        self.gen()

    def test_codex_agent_carries_tier_comment(self):
        self.gen()
        path = os.path.join(self.dist, "codex", "agents", "worker.toml")
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.readline(), "# temper-tier: standard\n")
        self.assertNotIn("temper-tier", self.read("claude-code", "agents", "worker.md"))

    def test_tier_must_exist_for_both_harnesses(self):
        src = self.copy_src()
        self.edit(src, "models.toml", "[codex.standard]", "[codex.other]")
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("[codex.*]", r.stderr)
        self.assertIn("models.toml", r.stderr)

    def test_fence_length_and_char(self):
        src = self.copy_src()
        with open(os.path.join(src, "skills", "setup", "reference.md"), "w") as fh:
            fh.write("````md\n```\n{{harness}}\n```\n{{harness}}\n````\n{{harness}}\n"
                     "~~~\n{{harness}}\n```\n{{harness}}\n~~~ \n{{harness}}\n")
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = self.read("codex", "skills", "demo-setup", "reference.md").split("\n")
        self.assertEqual(got.count("{{harness}}"), 4)
        self.assertEqual(got[-2], "codex")

    def test_unclosed_fence_names_file(self):
        src = self.copy_src()
        with open(os.path.join(src, "skills", "setup", "reference.md"), "w") as fh:
            fh.write("```\ncode\n")
        r = run("--src", src, "--dist", self.dist)
        self.assertEqual(r.returncode, 1)
        self.assertIn("reference.md", r.stderr)
        self.assertIn("unclosed", r.stderr)

    def test_numeric_looking_values_are_quoted(self):
        for v in ("1e3", "0x1F", "1_000", "1.5", "null", "Yes", "NO", "off", "007"):
            out = generate.front_matter([("k", v)])
            self.assertEqual(out, f'---\nk: "{v}"\n---\n')
            meta, _ = generate.parse_front_matter(out, "t")
            self.assertEqual(meta["k"], v)

    def test_committed_dist_is_current(self):
        r = run("--check")
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
