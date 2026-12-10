import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, "scripts"))
import temper_models as tm  # noqa: E402

LEVELS = ["low", "medium", "high", "xhigh", "max", "ultra"]


def entry(slug, levels=LEVELS, vis="list"):
    return {"slug": slug, "visibility": vis,
            "supported_reasoning_levels": [{"effort": e} for e in levels]}


CATALOG = {"models": [
    entry("gpt-6-sol"), entry("gpt-6.2-sol"), entry("gpt-6.1-sol"),
    entry("gpt-5.6-luna"), entry("gpt-6-luna", ["low", "medium", "high", "xhigh", "max"]),
    entry("gpt-6.3-luna", vis="hide"), entry("codex-auto-review", vis="hide"),
]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Guard: nothing may reach a real home, Codex catalog or user config.
        patcher = mock.patch.dict(os.environ, {"HOME": self.tmp.name, "CODEX_HOME": os.path.join(self.tmp.name, "nocodex")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name, content):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content if isinstance(content, str) else json.dumps(content))
        return path


class TestCodex(Base):
    def test_each_tier_resolves_to_newest_of_family(self):
        out = tm.resolve("codex", catalog=self.write("c.json", CATALOG))
        self.assertEqual(out["standard"]["model"], "gpt-6.2-sol")
        self.assertEqual(out["complex"]["model"], "gpt-6.2-sol")
        self.assertEqual(out["trivial"]["model"], "gpt-6-luna")  # hidden 6.3 ignored

    def test_newer_catalog_entry_wins(self):
        cat = {"models": CATALOG["models"] + [entry("gpt-6.10-sol")]}
        out = tm.resolve("codex", catalog=self.write("c.json", cat))
        self.assertEqual(out["standard"]["model"], "gpt-6.10-sol")

    def test_effort_always_present_and_valid(self):
        out = tm.resolve("codex", catalog=self.write("c.json", CATALOG))
        self.assertEqual(set(out), set(tm.TIERS))
        for row in out.values():
            self.assertIn(row["effort"], tm.TABLE_EFFORTS)

    def test_missing_family_names_fix(self):
        cat = {"models": [entry("gpt-6-sol")]}
        with self.assertRaises(tm.ModelError) as cm:
            tm.resolve("codex", catalog=self.write("c.json", cat))
        self.assertIn("luna", str(cm.exception))
        self.assertIn("src/models.toml", str(cm.exception))

    def test_unreadable_catalog_names_fix(self):
        for path in (os.path.join(self.tmp.name, "absent.json"), self.write("bad.json", "{nope")):
            with self.assertRaises(tm.ModelError) as cm:
                tm.resolve("codex", catalog=path)
            self.assertIn("--catalog", str(cm.exception))

    def test_unsupported_effort_rejected(self):
        cat = {"models": [entry("gpt-6-sol", ["low"]), entry("gpt-6-luna")]}
        with self.assertRaises(tm.ModelError) as cm:
            tm.resolve("codex", catalog=self.write("c.json", cat))
        self.assertIn("does not support effort", str(cm.exception))

    def test_default_catalog_path_uses_injected_home_not_real(self):
        self.assertTrue(tm.default_catalog_path().startswith(self.tmp.name))
        with self.assertRaises(tm.ModelError):  # missing in the temp home
            tm.resolve("codex")


class TestClaude(Base):
    def test_aliases_without_catalog(self):
        out = tm.resolve("claude-code")
        self.assertEqual({t: r["model"] for t, r in out.items()},
                         {"trivial": "haiku", "standard": "sonnet", "complex": "opus"})
        for row in out.values():
            self.assertIn(row["effort"], tm.TABLE_EFFORTS)

    def test_unknown_harness(self):
        with self.assertRaises(tm.ModelError):
            tm.resolve("vim")


class TestEffortRules(Base):
    def table(self, effort, harness_family=("haiku", "sonnet", "opus")):
        rows = ""
        for h, fams in (("claude-code", harness_family), ("codex", ("luna", "sol", "sol"))):
            for t, f in zip(tm.TIERS, fams):
                rows += f'[{h}.{t}]\nfamily = "{f}"\neffort = "{effort}"\n'
        return self.write("t.toml", rows)

    def test_ultra_rejected_in_table(self):
        with self.assertRaises(tm.ModelError) as cm:
            tm.resolve("claude-code", table=self.table("ultra"))
        self.assertIn("ultra", str(cm.exception))

    def test_max_rejected_in_table(self):
        with self.assertRaises(tm.ModelError) as cm:
            tm.resolve("claude-code", table=self.table("max"))
        self.assertIn("override", str(cm.exception))

    def test_ultra_rejected_in_override(self):
        cfg = self.write("cfg.toml", '[models.claude-code.complex]\neffort = "ultra"\n')
        with self.assertRaises(tm.ModelError):
            tm.resolve("claude-code", config=cfg)

    def test_max_with_explicit_override(self):
        cfg = self.write("cfg.toml", '[models.claude-code.complex]\neffort = "max"\n')
        out = tm.resolve("claude-code", config=cfg)
        self.assertEqual(out["complex"], {"model": "opus", "effort": "max"})
        self.assertNotEqual(out["standard"]["effort"], "max")

    def test_max_override_on_codex_checked_against_model(self):
        cfg = self.write("cfg.toml", '[models.codex.trivial]\neffort = "max"\n')
        out = tm.resolve("codex", catalog=self.write("c.json", CATALOG), config=cfg)
        self.assertEqual(out["trivial"]["effort"], "max")


class TestOverridesAndTable(Base):
    def test_family_override(self):
        cfg = self.write("cfg.toml", '[models.codex.complex]\nfamily = "luna"\n')
        out = tm.resolve("codex", catalog=self.write("c.json", CATALOG), config=cfg)
        self.assertEqual(out["complex"]["model"], "gpt-6-luna")
        self.assertEqual(out["standard"]["model"], "gpt-6.2-sol")

    def test_override_family_missing_names_config(self):
        cfg = self.write("cfg.toml", '[models.codex.complex]\nfamily = "zeta"\n')
        with self.assertRaises(tm.ModelError) as cm:
            tm.resolve("codex", catalog=self.write("c.json", CATALOG), config=cfg)
        self.assertIn(cfg, str(cm.exception))

    def test_bad_alias_override(self):
        cfg = self.write("cfg.toml", '[models.claude-code.complex]\nfamily = "gpt"\n')
        with self.assertRaises(tm.ModelError):
            tm.resolve("claude-code", config=cfg)

    def test_unknown_tier_and_key_in_config(self):
        for body in ('[models.codex.huge]\neffort = "low"\n', '[models.codex.complex]\nspeed = 1\n'):
            with self.assertRaises(tm.ModelError):
                tm.resolve("codex", catalog=self.write("c.json", CATALOG), config=self.write("cfg.toml", body))

    def test_invalid_table_names_file(self):
        bad = self.write("t.toml", '[claude-code.trivial]\nfamily = "haiku"\n')
        with self.assertRaises(tm.ModelError) as cm:
            tm.resolve("claude-code", table=bad)
        self.assertIn(bad, str(cm.exception))
        junk = self.write("j.toml", "not = [toml")
        with self.assertRaises(tm.ModelError):
            tm.resolve("claude-code", table=junk)

    def test_shipped_table_valid_for_both_harnesses(self):
        table = tm.load_table()
        self.assertEqual(set(table), set(tm.HARNESSES))
        for rows in table.values():
            self.assertEqual(set(rows), set(tm.TIERS))

    def test_no_tomllib_names_fix(self):
        with mock.patch.object(tm, "tomllib", None):
            with self.assertRaises(tm.ModelError) as cm:
                tm.load_table()
        self.assertIn("Python 3.11", str(cm.exception))


class TestRound1(Base):
    def test_config_shape_errors(self):
        for body in ('models = 3\n', '[models]\ncodex = 1\n', '[models.codex]\ncomplex = 1\n'):
            cfg = self.write("cfg.toml", body)
            with self.assertRaises(tm.ModelError) as cm:
                tm.resolve("codex", catalog=self.write("c.json", CATALOG), config=cfg)
            self.assertIn("models", str(cm.exception))

    def test_ultra_message_table_and_override(self):
        rows = "".join(f'[{h}.{t}]\nfamily = "{f}"\neffort = "ultra"\n'
                       for h in ("claude-code", "codex")
                       for t, f in zip(tm.TIERS, ("haiku", "sonnet", "opus")))
        with self.assertRaises(tm.ModelError) as cm:
            tm.resolve("claude-code", table=self.write("t.toml", rows))
        self.assertIn("never used", str(cm.exception))
        cfg = self.write("cfg.toml", '[models.claude-code.complex]\neffort = "ultra"\n')
        with self.assertRaises(tm.ModelError) as cm:
            tm.resolve("claude-code", config=cfg)
        msg = str(cm.exception)
        self.assertIn("never used", msg)
        self.assertIn("max", msg)  # override may name max as allowed

    def test_unsupported_effort_never_suggests_ultra_or_unrequested_max(self):
        cat = {"models": [entry("gpt-6-sol", ["low", "max", "ultra"]), entry("gpt-6-luna")]}
        with self.assertRaises(tm.ModelError) as cm:
            tm.resolve("codex", catalog=self.write("c.json", cat))
        msg = str(cm.exception)
        self.assertNotIn("ultra", msg)
        self.assertNotIn("max", msg)
        self.assertIn("table src/models.toml", msg)

    def test_max_unsupported_by_model_with_override(self):
        cat = {"models": [entry("gpt-6-sol", ["low", "medium", "high", "ultra"]), entry("gpt-6-luna")]}
        cfg = self.write("cfg.toml", '[models.codex.complex]\neffort = "max"\n')
        with self.assertRaises(tm.ModelError) as cm:
            tm.resolve("codex", catalog=self.write("c.json", cat), config=cfg)
        msg = str(cm.exception)
        self.assertNotIn("ultra", msg)
        self.assertIn(f"effort from override in {cfg}", msg)
        self.assertIn("family from table", msg)

    def test_version_padding_and_determinism(self):
        cat = {"models": [entry("gpt-6.0-sol"), entry("gpt-6-sol"), entry("gpt-5.9-sol"), entry("gpt-6-luna")]}
        outs = {tm.resolve("codex", catalog=self.write("c.json", {"models": m}))["standard"]["model"]
                for m in (cat["models"], list(reversed(cat["models"])))}
        self.assertEqual(len(outs), 1)
        self.assertEqual(outs.pop(), "gpt-6.0-sol")  # tie: lexicographically greatest slug
        self.assertEqual(tm.version_key("6"), tm.version_key("6.0"))

    def test_variant_slugs_skipped(self):
        cat = {"models": CATALOG["models"] + [entry("gpt-7-sol-preview"), entry("gpt-7-sol-20260101")]}
        out = tm.resolve("codex", catalog=self.write("c.json", cat))
        self.assertEqual(out["standard"]["model"], "gpt-6.2-sol")

    def test_malformed_entry_skipped_with_warning(self):
        cat = {"models": CATALOG["models"] + [42, {"visibility": "list"},
                                              {"slug": "gpt-9-zeta", "supported_reasoning_levels": "x"}]}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out = tm.resolve("codex", catalog=self.write("c.json", cat))
        self.assertEqual(out["standard"]["model"], "gpt-6.2-sol")
        self.assertEqual(err.getvalue().count("warning"), 3)

    def test_requested_family_with_only_malformed_entries_errors(self):
        cat = {"models": [entry("gpt-6-luna"), {"slug": "gpt-6-sol", "supported_reasoning_levels": 1}]}
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(tm.ModelError) as cm:
                tm.resolve("codex", catalog=self.write("c.json", cat))
        self.assertIn("sol", str(cm.exception))

    def test_malformed_newer_entry_of_requested_family_errors(self):
        cat = {"models": CATALOG["models"] + [{"slug": "gpt-7-sol", "supported_reasoning_levels": 1}]}
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(tm.ModelError) as cm:
                tm.resolve("codex", catalog=self.write("c.json", cat))
        self.assertIn("gpt-7-sol", str(cm.exception))
        self.assertIn("malformed", str(cm.exception))

    def test_no_allowed_effort_names_fix(self):
        cat = {"models": [entry("gpt-6-sol", ["ultra"]), entry("gpt-6-luna")]}
        with self.assertRaises(tm.ModelError) as cm:
            tm.resolve("codex", catalog=self.write("c.json", cat))
        self.assertIn("offers no allowed effort", str(cm.exception))
        self.assertIn("another family", str(cm.exception))

    def test_catalog_top_level_malformed(self):
        with self.assertRaises(tm.ModelError):
            tm.resolve("codex", catalog=self.write("c.json", {"models": "x"}))

    def test_table_branches(self):
        cases = {
            "missing harness": '[claude-code.trivial]\nfamily="haiku"\neffort="low"\n',
            "extra tier": "".join(f'[{h}.{t}]\nfamily="{f}"\neffort="low"\n' for h in tm.HARNESSES
                                   for t, f in zip(tm.TIERS, ("haiku", "sonnet", "opus"))) + '[claude-code.huge]\nfamily="opus"\neffort="low"\n',
        }
        for name, body in cases.items():
            with self.subTest(name), self.assertRaises(tm.ModelError):
                tm.resolve("claude-code", table=self.write("t.toml", body))


class TestCli(Base):
    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = tm.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_resolve_prints_json(self):
        code, out, _ = self.run_cli("resolve", "--harness", "codex",
                                    "--catalog", self.write("c.json", CATALOG))
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["standard"], {"model": "gpt-6.2-sol", "effort": "medium"})

    def test_error_exit_nonzero_with_message(self):
        code, out, err = self.run_cli("resolve", "--harness", "codex",
                                      "--catalog", os.path.join(self.tmp.name, "none.json"))
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("--catalog", err)


if __name__ == "__main__":
    unittest.main()
