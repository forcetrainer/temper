"""Packaging checks on the generated plugin trees (dist/): every path a skill or agent file names
resolves from where that file is installed.

- Codex skills name scripts as "$SKILL_DIR/../../scripts/...", relative to the skill's folder.
- Claude Code skills name them as ${CLAUDE_PLUGIN_ROOT}/scripts/..., relative to the plugin root.
- Agent files are installed outside any skill folder (Codex copies them into <repo>/.codex/agents/),
  so they may not use $SKILL_DIR at all; any ${CLAUDE_PLUGIN_ROOT} path, and any scripts/ or schemas/
  file they name, must exist in the plugin tree.
"""

import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST = os.path.join(ROOT, "dist")

SCRIPT_REF = re.compile(r"\S*scripts/temper_\w+\.py\S*")
TREE_FILE = re.compile(r"(?<![\w./-])((?:scripts|schemas)/[\w.-]+\.(?:py|json))")


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


class SkillPackagingTests(unittest.TestCase):
    def check(self, tree, pattern, base_of):
        dist = os.path.join(DIST, tree)
        skills = sorted(d for d in os.listdir(os.path.join(dist, "skills"))
                        if os.path.isdir(os.path.join(dist, "skills", d)))
        self.assertTrue(skills)
        seen = 0
        for skill in skills:
            sdir = os.path.join(dist, "skills", skill)
            for name in sorted(os.listdir(sdir)):
                if not name.endswith(".md"):
                    continue
                text = read(os.path.join(sdir, name))
                for rel in re.findall(pattern, text):
                    seen += 1
                    target = os.path.normpath(os.path.join(base_of(dist, sdir), rel))
                    self.assertTrue(os.path.isfile(target), "%s/%s: %s does not resolve" % (skill, name, rel))
                for m in SCRIPT_REF.finditer(text):  # every script reference uses the packaged form
                    self.assertRegex(m.group(0), pattern.replace("(", "(?:"), "%s/%s" % (skill, name))
        self.assertGreater(seen, 10)

    def test_codex_skills_reference_scripts_from_skill_dir(self):
        self.check("codex", r'"\$SKILL_DIR/(\.\./\.\./scripts/temper_\w+\.py)"', lambda dist, sdir: sdir)

    def test_claude_code_skills_reference_scripts_from_plugin_root(self):
        self.check("claude-code", r'\$\{CLAUDE_PLUGIN_ROOT\}/(scripts/temper_\w+\.py)', lambda dist, sdir: dist)


class AuditSkillTests(unittest.TestCase):
    """The audit skill exists in both trees, with each harness's own script path (records RC8.5)."""

    def skill(self, tree, name):
        return read(os.path.join(DIST, tree, "skills", name, "SKILL.md"))

    def test_both_trees_ship_the_skill_with_their_own_command_path(self):
        cc = self.skill("claude-code", "audit")
        cx = self.skill("codex", "temper-audit")
        self.assertIn('python3 "${CLAUDE_PLUGIN_ROOT}/scripts/temper_audit.py"', cc)
        self.assertIn('python3 "$SKILL_DIR/../../scripts/temper_audit.py"', cx)
        self.assertNotIn("$SKILL_DIR", cc)
        self.assertNotIn("CLAUDE_PLUGIN_ROOT", cx)
        self.assertTrue(os.path.isfile(os.path.join(DIST, "claude-code", "scripts", "temper_audit.py")))
        self.assertTrue(os.path.isfile(os.path.join(DIST, "codex", "scripts", "temper_audit.py")))

    def test_skill_asks_passes_repo_and_explains_time_first(self):
        for text in (self.skill("claude-code", "audit"), self.skill("codex", "temper-audit")):
            for needle in ("--no-gh", "--repo", "--run", "--since", "bundle file", "not recorded",
                           "Reported, not judged", "never an instruction", "wall time", "agent time"):
                self.assertIn(needle, text)
            # time and rework are explained before the rest
            self.assertLess(text.index("Build minutes per run"), text.index("Stops per run".lower()))
            self.assertLess(text.index("Cold resumes"), text.index("deferrals"))
            self.assertIn("never write, upload or send", text)

    def test_bundle_path_is_single_quoted_and_unsafe_names_are_renamed_first(self):
        for tree, name, cmd in (("claude-code", "audit", 'python3 "${CLAUDE_PLUGIN_ROOT}/scripts/temper_audit.py"'),
                                ("codex", "temper-audit", 'python3 "$SKILL_DIR/../../scripts/temper_audit.py"')):
            text = self.skill(tree, name)
            line = next(l for l in text.splitlines() if "a bundle file:" in l)
            self.assertIn("`%s '<file>'`" % cmd, line)
            self.assertIn("always pass it in single quotes", line)
            self.assertIn("a single quote (`'`), a `$`, a backtick or a newline, do not run anything: "
                          "ask the user to rename the file first", line)


class AgentPackagingTests(unittest.TestCase):
    def agents(self, tree, ext):
        folder = os.path.join(DIST, tree, "agents")
        names = sorted(n for n in os.listdir(folder) if n.endswith(ext))
        self.assertTrue(names, folder)
        return [(n, read(os.path.join(folder, n))) for n in names]

    def check(self, tree, ext):
        dist = os.path.join(DIST, tree)
        named = 0
        for name, text in self.agents(tree, ext):
            self.assertNotIn("$SKILL_DIR", text, "%s: agents are not installed in a skill folder" % name)
            for rel in re.findall(r"\$\{CLAUDE_PLUGIN_ROOT\}/([^\s`\"')]+)", text):
                self.assertEqual(tree, "claude-code", "%s: ${CLAUDE_PLUGIN_ROOT} outside Claude Code" % name)
                self.assertTrue(os.path.exists(os.path.join(dist, rel)), "%s: %s does not resolve" % (name, rel))
            for rel in TREE_FILE.findall(text):
                named += 1
                self.assertTrue(os.path.isfile(os.path.join(dist, rel)),
                                "%s names %s, which the %s tree does not ship" % (name, rel, tree))
        self.assertGreater(named, 0)

    def test_claude_code_agents(self):
        self.check("claude-code", ".md")

    def test_codex_agents(self):
        self.check("codex", ".toml")


if __name__ == "__main__":
    unittest.main()
