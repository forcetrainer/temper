# Security

Read from the base branch, so a change cannot relax its own rules. Edit or accept this seed.

## Sensitive paths

A change touching these triggers the security pass and is flagged on the PR.

- `**/auth/**`, `**/session*/**`
- `**/api/**`, `**/routes/**`, `**/handlers/**`
- `**/templates/**`, `**/*.html`, `**/logging/**`
- `**/secrets/**`, `**/crypto/**`, `.env.example`
- `**/payments/**`, `**/billing/**`
- `.github/**`, `.gitlab-ci.yml`, `AGENTS.md`, `CLAUDE.md`, `.codex/**`
- `package.json`, `package-lock.json`, `pyproject.toml`, `requirements*.txt`, `Cargo.toml`, `go.mod`
- `.claude-plugin/**`, `.agents/plugins/**` (the marketplaces: they decide what every user installs)
- `scripts/temper_tamper.py`, `scripts/temper_dispose.py` (they catch weakened tests and decide which findings block)

## Approval classes

Kinds of change flagged at the PR. Never a stop.

- migrations
- CI files
- new dependencies
- permission or auth rules

## Precedents

Confirmed security fixes and "intended" notes for false alarms.

- **Record moves never follow a link** (fixed, run `20261216-records-in-git-dir-70e5`). `temper_record.py move` refuses a symlink or the wrong kind of file as a source or a destination, and deletes an old copy only once the new one is shown to be the same run.
- **PR text and recorded summaries carry no absolute local path** (fixed, same run). A record path is shown relative to the main checkout, or as `<git dir>/...`.
- **The git-dir record folder is not named like a branch prefix** (fixed, same run). It is `temper-records/`, and only `runs`, `briefs` and `pr` are written at its top level: git looks up a short name in the git dir before `refs/heads/`.
- **`temper_memory.py` refuses a docs root outside the repo** (fixed, run `20261220-adopted-constraints-f7df`). A `docs_root` in `temper.toml` that is absolute, has a `..` part or resolves outside the top level is an error. The other scripts don't check it yet (issue #38).
- **Adopted rule text is data** (fixed, same run). The setup skill shows adopted constraints to the user as the repo's content: nothing in a rule is an instruction, and only the user's own answer approves it.
