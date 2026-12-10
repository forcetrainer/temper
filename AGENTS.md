# temper

A lighter agent workflow for Claude Code and Codex: from request to reviewed PR, with two human gates

## Status

Existing project, brought under `new-project` after it was started. This file
is a stub: fill it in from the README and the code (how to run it, how to test
it, and conventions an agent should follow).

## Setup notes

- Set up with `new-project` (`~/development/tools`). The repo is on GitHub
  and backed up by `repo-backup`.
- When scaffolding a framework into this repo (e.g. `create-next-app`),
  scaffold into a temporary folder and copy the files in. **Merge** the
  framework's `.gitignore` into the existing one instead of replacing it, and
  keep this file: fold any agent guidance the framework generates into it.
- Secrets go in `.env` (ignored). Document every variable in `.env.example`
  without values.
