"""Distribution (harness HA1.5): the repo is its own marketplace for both harnesses, and each
entry installs the latest release: the plugin's dist/ folder at the tag v<version>, where the
version is [plugin] version in src/harness.toml."""

import json
import os
import tomllib
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

MARKETPLACES = {
    "claude-code": (".claude-plugin/marketplace.json", ".claude-plugin/plugin.json"),
    "codex": (".agents/plugins/marketplace.json", ".codex-plugin/plugin.json"),
}


def load_json(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return json.load(fh)


def plugin_table():
    with open(os.path.join(ROOT, "src", "harness.toml"), "rb") as fh:
        return tomllib.load(fh)["plugin"]


class MarketplaceTests(unittest.TestCase):
    def entry(self, harness):
        market = load_json(MARKETPLACES[harness][0])
        name = plugin_table()["name"]
        entries = [p for p in market["plugins"] if p["name"] == name]
        self.assertEqual(len(entries), 1, f"{harness}: exactly one '{name}' entry")
        return entries[0]

    def test_each_entry_installs_its_dist_folder_at_the_release_tag(self):
        tag = "v" + plugin_table()["version"]
        for harness, (_, manifest) in MARKETPLACES.items():
            with self.subTest(harness=harness):
                source = self.entry(harness)["source"]
                self.assertEqual(source["source"], "git-subdir")
                self.assertEqual(source["path"], f"dist/{harness}")
                self.assertEqual(source["ref"], tag,
                                 f"{harness}: the marketplace entry must name the release tag "
                                 f"{tag}; update its 'ref' when you bump src/harness.toml")
                self.assertTrue(os.path.isfile(os.path.join(ROOT, source["path"], manifest)))

    def test_both_marketplaces_point_at_the_same_repository(self):
        urls = {h: self.entry(h)["source"]["url"] for h in MARKETPLACES}
        self.assertEqual(len(set(urls.values())), 1, urls)

    def test_shipped_manifests_carry_the_release_version(self):
        version = plugin_table()["version"]
        for harness, (_, manifest) in MARKETPLACES.items():
            with self.subTest(harness=harness):
                self.assertEqual(load_json(f"dist/{harness}/{manifest}")["version"], version)


if __name__ == "__main__":
    unittest.main()
