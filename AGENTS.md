# temper

A lighter agent workflow for Claude Code and Codex: from request to reviewed PR, with two human gates

## What temper is

temper is a Claude Code and Codex CLI plugin. It takes a request to a reviewed
pull request, and needs the user at two points: approving the spec and approving
the PR. Everything between those gates (planning, building, reviewing, recording)
is done by temper's skills, agents and scripts.

## Where things live

- Specs (the source of truth for behaviour): `docs/temper/specs/`, starting with
  `docs/temper/specs/index.md`.
- Plans: `docs/temper/plans/`.
- Design record: `docs/design/successor-design.md`.
- User guide: `docs/guide/`.
- Source: `src/` (skills and agent prompts); `scripts/` (shared Python scripts);
  `schemas/` (JSON schemas); `build/` (the generator, `build/generate.py`); `dist/` (generated plugin trees, never hand-edited; run `python3 build/generate.py`);
  `tests/`.

## How to test

```
python3 -m unittest discover -s tests
```

Run this from the repo root. It must exit 0 before any change is considered done.
`python3 tests/parallel.py` runs the same tests with one process per file,
several at once, in about a quarter of the time.

## Conventions

- Python 3 standard library only. Nothing to install beyond the plugin.
- Every script error names its fix: the command, file or setting to change.
  Nothing fails silently.
- Scripts never merge PRs and never edit harness settings or permissions.
- Tests never read the real Codex catalog or the user's config. Use the helpers
  in `tests/helpers.py` (for example `temp_git_repo()`) for throwaway git repos.
- Never edit or delete a test to make it pass. Tests for behaviour that an
  approved spec removes are deleted along with that behaviour. If a spec or
  plan looks wrong, stop and report it.

## Setup notes

- Set up with `new-project` (`~/development/tools`). The repo is on GitHub
  and backed up by `repo-backup`.
- When scaffolding a framework into this repo (e.g. `create-next-app`),
  scaffold into a temporary folder and copy the files in. **Merge** the
  framework's `.gitignore` into the existing one instead of replacing it, and
  keep this file: fold any agent guidance the framework generates into it.
- Secrets go in `.env` (ignored). Document every variable in `.env.example`
  without values.
