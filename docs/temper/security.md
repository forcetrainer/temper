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

Confirmed security fixes and "intended" notes for false alarms. Empty for now.
