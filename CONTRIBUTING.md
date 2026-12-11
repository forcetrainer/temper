# Contributing to temper

How to build and test temper is in [AGENTS.md](AGENTS.md) and the [README](README.md). This file covers
releases.

## Releasing

A release is a tag `v<version>` and a GitHub release. The marketplace entries name that tag, so
users who add the marketplace get exactly that release, and `main` moving never changes what they
have installed (harness spec, HA1.5).

1. On a branch, set the new version in `src/harness.toml` (`[plugin] version`). Use semantic
   versions: bump the minor version for new behaviour, the patch version for fixes.
2. Run `python3 build/generate.py`. It copies the version into both plugin manifests in `dist/`.
3. In `.claude-plugin/marketplace.json` and `.agents/plugins/marketplace.json`, set the entry's
   `ref` to `v<version>`. `tests/test_release.py` fails until both match.
4. Run the full suite and `claude plugin validate .`, then open the PR and merge it.
5. Tag the merge commit and publish the release:

   ```bash
   git fetch origin
   git tag -a v<version> origin/main -m "temper <version>"
   git push origin v<version>
   gh release create v<version> --verify-tag --title "temper <version>" --notes-file <notes>
   ```

   The notes say what changed for users. Say so when a release changes the Codex agents: users must
   run `temper-setup` again in each project.

Between merging step 4 and pushing the tag, the marketplace names a tag that doesn't exist yet, so
installs fail. Push the tag straight after the merge.
