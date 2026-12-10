# harness

**Owns:** packaging, model routing, setup, preflight, per-harness differences. **Paths:** `src/**`, `!src/skills/**`, `!src/agents/**`, `src/skills/setup/**`, `build/`, `scripts/temper_models.py`, `scripts/temper_preflight.py`, `scripts/temper_setup.py`, `dist/**`.
**Links:** [build](build.md), [docs-model](docs-model.md) (adoption, security file), [records](records.md), [index](index.md) (X1–X5).

## HA1. Packaging

1. One source tree (`src/`) holds skills, agent definitions and prompts (each owned by the spec for its behaviour, see the [index](index.md)), with per-harness variables (tool names, invocation syntax). `build/generate.py` generates the Claude Code plugin (`dist/claude-code/`) and the Codex plugin (`dist/codex/`) from it; `dist/` is a scheduling hotspot. A check fails if a generated tree is edited by hand or is stale.
2. Shared scripts (`scripts/`) are identical for both harnesses.
3. Both harnesses are first-class: every flow step works on each, or the difference is listed in HA6.

## HA2. Commands

Skills: `setup`, `export`, and the flow entry (a request in plain words, or the main skill). Namespaced by the harness (`/temper:setup` on Claude Code). Nothing is named "doctor".

## HA3. Model routing

1. Tiers (trivial, standard, complex) map to a model family and effort per harness, in a mirrored table (one file, tested on both harnesses).
2. At run start, `temper_models.py` resolves each family to the newest available model (Codex: from the local model catalog; Claude Code: from the documented aliases) and pins it for the run. Effort is always set explicitly.
3. `ultra` effort is never used; `max` only when the user asks.
4. User overrides per tier in config.

## HA4. setup

User-run, any time:
1. Scaffold the docs root (or adopt, [docs-model](docs-model.md) DM9), `.temper/` and its ignore rule.
2. Propose the security file seed.
3. Detect the test command and CI config; record them in config.
4. Run every probe (HA5), plus `python3` and the test command.
5. For each failure, print the cause (sandbox, network or auth) and the **narrowest** fix for this harness and where it goes; never apply it (X3). "Re-run setup to confirm."

## HA5. Preflight (every build, the moment the user approves or says go)

Probes, each a few seconds, none touching real branches:
- `.git` writable: write and delete a scratch object and ref;
- worktrees: add and remove a scratch worktree;
- network to the remote: `git ls-remote origin`;
- push: `git push --dry-run` of the run branch;
- the `.temper/` ignore rule exists;
- `gh`: `gh auth status` and `gh api user`;
- clean working tree;
- second-family reviewer, if configured.

On a failure, first try to resolve it: request elevation **for that specific command** through the harness's own approval mechanism, never by bypassing it. Then:

| Still failing | Behaviour |
|---|---|
| `.git` not writable or tree not clean | stop before any work (FL7.4) with the exact fix |
| worktrees | serial lanes; noted in the run summary |
| `gh` or push | alert; work continues locally; issues staged; at the end, the exact push and PR commands |
| fetch | noted as "possibly stale base" |
| second-family reviewer | recorded "not run" |

Results are recorded in `run.start`.

## HA6. Per-harness differences (to verify at build time)

- Codex: subagents inherit the parent sandbox (`.git` read-only, no network under workspace-write). Workers don't need either; the orchestrator's git and `gh` calls need the user's rules or an elevation.
- Claude Code: `gh` may need to be excluded from the sandbox; `git worktree` needs to run outside it; plugins can't ship permission rules.
- Plugin skill namespacing and collisions on Codex.
- Token usage reporting per subagent (Claude Code reports it; Codex via session id).
