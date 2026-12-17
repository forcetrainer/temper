# harness

**Owns:** packaging, model routing, setup, preflight, per-harness differences. **Paths:** `src/**`, `!src/skills/**`, `!src/agents/**`, `src/skills/setup/**`, `build/`, `scripts/temper_models.py`, `scripts/temper_preflight.py`, `scripts/temper_setup.py`, `dist/**`, `.claude-plugin/**`, `.agents/plugins/**`.
**Links:** [build](build.md), [docs-model](docs-model.md) (adoption, security file), [records](records.md), [index](index.md) (X1–X5).

## HA1. Packaging

1. One source tree (`src/`) holds skills, agent definitions and prompts (each owned by the spec for its behaviour, see the [index](index.md)), with per-harness variables (tool names, invocation syntax). `build/generate.py` generates the Claude Code plugin (`dist/claude-code/`) and the Codex plugin (`dist/codex/`) from it. A check fails if a generated tree is edited by hand or is stale.
2. Shared scripts (`scripts/`) are identical for both harnesses. Both plugins ship temper's `scripts/*.py`, `schemas/*.json` and `models.toml`; skills reach them through per-harness command paths (Claude Code `${CLAUDE_PLUGIN_ROOT}/scripts`; Codex `"$SKILL_DIR/../../scripts"`). Codex agents install as `temper-<name>`.
3. Both harnesses are first-class: every flow step works on each, or the difference is listed in HA6.
4. **Codex agents and rules are not plugin components** (HA6): `build/generate.py` emits them as TOML agent files and `.rules` files under `dist/codex/`, and `setup` installs them into the project's `.codex/agents/` and rules location, after showing the user what it will add.
5. **Distribution.** The repo is its own marketplace for both harnesses: `.claude-plugin/marketplace.json` (Claude Code) and `.agents/plugins/marketplace.json` (Codex), each with one `temper` entry whose source is the plugin's `dist/` folder (`git-subdir`) at the latest release's tag. Adding the marketplace installs the latest release, never `main`. A release is a tag `v<version>`, where `<version>` is `[plugin] version` in `src/harness.toml` (the generator copies it into both plugin manifests), with a GitHub release; both entries name that tag. A test fails when an entry's tag, folder or plugin name disagrees with `src/harness.toml`.

## HA2. Commands

Skills: `setup`, `export`, `audit`, and the flow entry (a request in plain words, or the main skill). Namespaced by the harness on Claude Code (`/temper:setup`). Codex has no documented plugin prefix, so Codex skill names carry one themselves (`temper-setup`, `temper-export`, `temper-audit`, `temper`); the name is a per-harness variable in `src/`. Nothing is named "doctor".

## HA3. Model routing

1. Tiers (trivial, standard, complex) map to a model family and effort per harness, in a mirrored table (one file, tested on both harnesses).
2. At run start, `temper_models.py` resolves each family to the newest available model (Codex: from the local model catalog; Claude Code: from the documented aliases) and pins it for the run. Effort is always set explicitly.
3. `ultra` effort is never used; `max` only when the user asks.
4. User overrides per tier in config.

## HA4. setup

User-run, any time:
1. Scaffold the docs root (or adopt, [docs-model](docs-model.md) DM9), `.temper/` and its ignore rule, and on Claude Code an ignore rule for `.claude/worktrees/`, where run checkouts live ([flow](flow.md) FL1.5).
2. Propose the security file seed.
3. Detect the test command and CI config; record them in config.
4. Run every probe (HA5), plus `python3` and the test command.
5. For each failure, print the cause (sandbox, network or auth) and the **narrowest** fix for this harness and where it goes; never apply it (X3). "Re-run setup to confirm."
6. On Claude Code, say that the run-checkout check ([flow](flow.md) FL1.5) runs only when a run starts, and name the setting it needs: the main checkout root in the sandbox's write roots.

## HA5. Preflight (every build, the moment the user approves or says go)

The run-checkout check (Claude Code) is not a preflight probe: it runs earlier, at intake, when temper enters the run checkout ([flow](flow.md) FL1.5), and is the only worktree check.

Probes, each a few seconds, none touching real branches:
- `.git` writable: write and delete a scratch object and ref;
- network to the remote: `git ls-remote origin`;
- push: `git push --dry-run` of the run branch;
- the `.temper/` ignore rule exists, and on Claude Code the `.claude/worktrees/` one;
- `gh`: `gh api user`, not `gh auth status`, which fails when any secondary account's token is stale even though the active account works;
- clean working tree;
- second-family reviewer, if configured: its binary is found, and its health command, if one is configured, succeeds. With no health command it is reported as "found, not checked", never as "responding".

On a failure, first try to resolve it: request elevation **for that specific command** through the harness's own approval mechanism, never by bypassing it. Then:

| Still failing | Behaviour |
|---|---|
| `.git` not writable or tree not clean | stop before any work (FL7.4) with the exact fix |
| `gh` or push | alert; work continues locally; issues staged; at the end, the exact push and PR commands |
| fetch | noted as "possibly stale base" |
| `.claude/worktrees/` ignore rule missing (projects set up before it) | noted, with the fix (re-run setup, or add `.claude/worktrees/` to `.gitignore`); work continues, since temper stages explicit paths only |
| second-family reviewer | recorded "not run" |

Results are recorded in `run.start`.

## HA6. Per-harness differences (verified)

Each bullet ends with its source. Doc pages for Codex moved from developers.openai.com to learn.chatgpt.com; both are cited as fetched. Local versions checked: Claude Code 2.1.341, codex-cli 0.175.0. "Unverified" means the docs or local output did not settle it.

**Codex**
- Plugin layout: a plugin bundles skills (`skills/<name>/SKILL.md`), MCP servers, assets and hooks; the manifest is `plugin.json` at the root, with `.codex-plugin/plugin.json` as an optional compatibility fallback. forge 0.16.0 ships a `.codex-plugin/plugin.json` (name, version, description) and a `.agents/plugins` directory. Source: developers.openai.com/codex/plugins/build; learn.chatgpt.com/docs/plugins; `~/.codex/plugins/cache/forge/forge/0.16.0`. Verified 2026-12-10.
- Plugins do not carry agents or rules: the docs list skills, MCP servers, assets and hooks (hooks only for manually installed plugins in the desktop app) as plugin components. Agent definitions and rules must therefore be installed separately (HA4's setup). Source: developers.openai.com/codex/plugins/build. Verified 2026-12-10.
- Skill names and collisions: `SKILL.md` needs `name` and `description`; a skill is invoked with `$name` or `/skills`; "If two skills share the same `name`, Codex doesn't merge them; both can appear in skill selectors." No plugin-name prefix or collision rule is documented; the plugin `name` is called "the plugin identifier and component namespace" but no invocation syntax is given. Unverified: whether `$temper:setup`-style invocation exists. Source: learn.chatgpt.com/docs/build-skills.md; developers.openai.com/codex/plugins/build. Verified 2026-12-10.
- Custom subagents: one TOML file per agent in `~/.codex/agents/` (personal) or `.codex/agents/` (project); required `name`, `description`, `developer_instructions`; optional `model`, `model_reasoning_effort`, `model_reasoning_summary`, `model_verbosity`; the file's `model` and effort take precedence. Source: learn.chatgpt.com/docs/agent-configuration/subagents. Verified 2026-12-10.
- Sandbox: subagents inherit the parent turn's sandbox and approval settings; an agent file cannot replace `sandbox_mode` or `approval_policy`. Unverified: that workspace-write makes `.git` read-only and blocks network (not stated on the pages read). Source: learn.chatgpt.com/docs/agent-configuration/subagents. Verified 2026-12-10.
- Rules: `.rules` files in a `rules/` folder next to an active config layer (`~/.codex/rules/default.rules`; `<repo>/.codex/rules/` only when the project is trusted); Starlark `prefix_rule(pattern=["gh","pr","view"], decision="allow"|"prompt"|"forbidden", justification=..., match=..., not_match=...)`; the most restrictive matching rule wins; restart Codex after editing; test with `codex execpolicy check --pretty --rules <file> -- <command>`. The user's existing `~/.codex/rules/default.rules` uses exactly this form. Source: learn.chatgpt.com/docs/agent-configuration/rules; local file. Verified 2026-12-10.
- Unattended runs: `codex exec` defaults to a read-only sandbox; `--sandbox workspace-write` allows edits; `--approve-for-me` routes approvals through automatic review; `--full-auto` is no longer supported; `--ephemeral`, `--ignore-rules`, `--ignore-user-config`, `--profile` exist. Unverified: the permission-profile syntax in `config.toml` (the permissions docs page was not found). Source: learn.chatgpt.com/docs/non-interactive-mode; `codex exec --help` (0.175.0). Verified 2026-12-10.
- Token usage: with `codex exec --json`, each `turn.completed` event carries a `usage` object (input, cached input, output, reasoning output tokens); `thread.started` carries `thread_id`. Unverified: per-subagent token figures inside a turn (the subagents page only says subagent runs use more tokens). Source: learn.chatgpt.com/docs/non-interactive-mode; learn.chatgpt.com/docs/agent-configuration/subagents. Verified 2026-12-10.
- Model catalog: the local catalog is `~/.codex/models_cache.json` (entries have `slug`, `default_reasoning_level`, `supported_reasoning_levels`). Source: local file header. Verified 2026-12-10.

**Claude Code**
- Plugin layout: manifest `.claude-plugin/plugin.json` (only `name` required; optional), everything else at the plugin root: `skills/<name>/SKILL.md`, `agents/*.md`, `hooks/hooks.json`, `.mcp.json`, `bin/`. A root `CLAUDE.md` is not loaded. `claude plugin validate` checks it. Source: code.claude.com/docs/en/plugins-reference; /plugins/components. Verified 2026-12-10.
- Naming: components are namespaced by plugin name: a skill is `/<plugin>:<dir>` (`/temper:setup`); an agent is `<plugin>:<name>`. A reserved-name check rejects names starting `claude-`, `anthropic-` and the like; `temper` passes. Source: code.claude.com/docs/en/plugins-reference. Verified 2026-12-10.
- Agent frontmatter (plugin agents): supported `name`, `description`, `model`, `effort`, `maxTurns`, `tools`, `disallowedTools`, `skills`, `memory`, `background`, `isolation` (only `worktree`), `color`; ignored `permissionMode`, `hooks`, `mcpServers`. `model` takes `sonnet|opus|haiku|fable`, a full model ID or `inherit`; `effort` takes `low|medium|high|xhigh|max`. A family alias runs the parent's exact version when the parent is in that family; a full ID pins a version. Source: code.claude.com/docs/en/plugins/components; /sub-agents. Verified 2026-12-10.
- Plugins cannot ship permission rules: permission rules and sandbox settings are not among the documented plugin components, and plugin agents ignore `permissionMode`. (A plugin `network.hosts` field only lists hosts for `claude plugin validate`; it allows nothing.) Source: code.claude.com/docs/en/plugins-reference. Verified 2026-12-10.
- `sandbox.excludedCommands`: entries use `Bash(...)` rule syntax; no `*` means exact match, `gh *` matches `gh` with or without arguments; every command in a compound call must match; a redirect, `cd` or `$(...)` keeps the call sandboxed; excluded commands still go through permissions and run with full access. Example: `"sandbox": {"excludedCommands": ["gh *"]}`. Source: code.claude.com/docs/en/sandboxing. Verified 2026-12-10.
- `sandbox.network.allowedDomains`: `["github.com", "*.npmjs.org", "127.0.0.1:8080"]`; exact host, leading `*.` wildcard only, optional `:port`, `deniedDomains` wins, loopback and link-local need an explicit entry. Source: code.claude.com/docs/en/sandboxing. Verified 2026-12-10.
- `gh` under the sandbox: Go CLIs such as `gh` can fail TLS verification under macOS Seatbelt; documented fix is `"excludedCommands": ["gh *"]`. Source: code.claude.com/docs/en/sandboxing. Verified 2026-12-10.
- `git worktree` under the sandbox: when the session's working directory is a linked worktree, the sandbox allows writes to the main repo's shared `.git` (not `hooks/` or `config`), so `git commit` works from the worktree root (not from a subdirectory: `index.lock` error). Creating a worktree is separate: this session's own sandbox note says `.git/worktrees` is read-only, so `git worktree add`/`remove` must run outside the sandbox. The docs do not state this for `add` explicitly. Source: code.claude.com/docs/en/sandboxing; code.claude.com/docs/en/worktrees; this session's sandbox notice. Verified 2026-12-10.
- Agent tool `isolation: "worktree"` and `worktree.baseRef`: subagent worktrees go under `.claude/worktrees/` and branch from the repository's default branch on the remote (`"fresh"`, the default) unless `worktree.baseRef` is `"head"` (current local HEAD, which carries unpushed commits); it cannot name a branch; a clean worktree is removed on finish. Unverified: a per-call `baseRef` (a feature request, issue 74091, found no evidence it exists). Source: code.claude.com/docs/en/worktrees; /sub-agents. Verified 2026-12-10.
- `EnterWorktree` and `ExitWorktree` (built-in tools): `EnterWorktree` with `name` makes a git worktree under `.claude/worktrees/` on a new branch, based on `worktree.baseRef` (`fresh`, the default: the remote default branch; `head`: local HEAD), and moves the session's working directory into it; it refuses a new `name` while the session is already in a worktree. With `path` it enters an existing worktree that `git worktree list` shows; from inside a worktree, only one under `.claude/worktrees/`. `ExitWorktree` returns the session to where it was: `keep` leaves the worktree and branch on disk; `remove` deletes the worktree and its branch, and refuses uncommitted or unmerged work unless `discard_changes` is set. It acts only on a worktree this session made with `EnterWorktree`; one entered with `path`, or made in an earlier session, is never removed by it. The branch it makes is named `worktree-<name>`. After entering, the file tool refuses to write outside the worktree, and shell commands that run git in the main checkout or another worktree are refused; a sandboxed script can still write to the main checkout, but not to `.git/config` or other worktrees' entries in `.git/worktrees/`. Source: the tools' own descriptions; runs `20261212-good-enough-8c40` and `20261212-gate-record-gaps-609d`. Verified 2026-12-12.
- Token usage: the Agent SDK / `claude -p --output-format json` result carries `usage` (main loop only, excludes subagents), `total_cost_usd` and `modelUsage` (both include subagents, per model). stream-json messages from subagents carry `parent_tool_use_id`, with per-step `usage` on assistant messages (per-step `output_tokens` is a placeholder; read output from the result). Source: code.claude.com/docs/en/agent-sdk/cost-tracking; /headless. Verified 2026-12-10. Per subagent: the Agent result, when the agent finishes, ends with a usage block carrying `subagent_tokens` (one figure, no input/output split), `tool_uses` and `duration_ms`. `subagent_tokens` behaves as the agent's context size at the end, not tokens billed: a reviewer reported 107,266 after 20 tool uses, and 114,566 after a resumed lap of 1 tool use and 23 s, so it carries over across resumes while `tool_uses` and `duration_ms` count the lap alone. Source: a temper session transcript (`~/.claude/projects/`), run `20261215-audit-command-0feb`. Verified 2026-12-15.

**Other checks**
- forge spec lint: `scripts/forge_lint.py` (`lint_living_spec`) checks, for each `.md` in `docs/forge/specs/` (archive skipped): no `YYYY-MM-DD-` filename prefix; a frontmatter block starting on line 1 with only `system:` (must equal the filename stem) and `supersedes:` keys, malformed frontmatter raising; each `supersedes` path resolving; and no legacy `## Changelog` heading. It never reads an `**Owns:**` line, so an added header line in the body (after the frontmatter) is tolerated. Two cautions: the header must not precede the frontmatter, and a file such as an `index.md` added to `docs/forge/specs/` without `system: index` frontmatter would be flagged. Source: `~/development/forge/scripts/forge_lint.py` (read, not run). Verified 2026-12-10.
- The name `temper`: not in Anthropic's official marketplace (`anthropics/claude-plugins-official`, 45 plugins listed, none named temper). Taken in third-party marketplaces: `galando/temper` (Claude Code plugin, `/plugin install temper`, with `/temper:build`, `/temper:plan`, `/temper:review`), `miki-przygoda/temper` (Claude Code plugin, idea to PR), `Wet-Ink-Corporation/temper`, `krzemienski/anneal` (contains `anneal-temper`). `forcetrainer/temper` is this repo. No Codex plugin listing named temper was found, but Codex listings could not be searched directly (unverified). Source: GitHub search via `gh search`; github.com/anthropics/claude-plugins-official/tree/main/plugins; claudemarketplaces.com. Verified 2026-12-10.
