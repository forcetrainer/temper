# temper

A lighter agent workflow for Claude Code and Codex: from request to reviewed PR, with two human gates.

You describe what you want. temper sizes the work, agrees a spec with you when one is needed (gate 1),
then plans, builds and reviews it with separate agents and opens a pull request for you to check
(gate 2). It never merges. New here? Start with the
[Quick start](docs/guide/quick-start.md). The [user guide](docs/guide/README.md) explains how it works.

## Install

The repo is its own marketplace. Adding it installs the latest release, never `main`.

**Claude Code**

```bash
claude plugin marketplace add forcetrainer/temper
claude plugin install temper@temper
```

Update later with `claude plugin marketplace update temper`, then `claude plugin update temper@temper`,
and start a new session.

**Codex CLI**

```bash
codex plugin marketplace add forcetrainer/temper
codex plugin add temper@temper
```

Update later with `codex plugin marketplace upgrade`. Then, in each project, run the `temper-setup` skill: Codex
plugins can't carry agents, so setup installs temper's agents into the project's `.codex/agents/`.

The repo is private for now: installing needs git access to it (for example `gh auth login`, then
`gh auth setup-git`).

## Developing temper

Run the plugin straight from your checkout, so you always use the code in front of you:

```bash
claude --plugin-dir ~/development/temper/dist/claude-code
```

`dist/` is generated: edit `src/`, `scripts/` or `schemas/`, then run `python3 build/generate.py`.
Tests: `python3 -m unittest discover -s tests` (or `python3 tests/parallel.py`, about four times
faster). Releasing is in [CONTRIBUTING.md](CONTRIBUTING.md).
