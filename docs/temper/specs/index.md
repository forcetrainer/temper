# temper specs: index

*Approved at gate 1, 2026-12-10. These move into the temper repo, at `docs/temper/specs/`, when it is created.*

temper is a Claude Code and Codex CLI plugin. It takes a request to a reviewed pull request, and needs the user at two points: approving the spec and approving the PR. Design record: `../../design/successor-design.md`. User guide: `../../guide/`.

| Spec | Owns (rules) | Owns (paths, in the temper repo) |
|---|---|---|
| [flow](flow.md) | Intake, gears, design stage, gates, stop list, rulings, alerts, redirects, spike, bug path, PR follow-up, issues, PR body | `src/skills/**`, `!src/skills/setup/**`, `!src/skills/export/**`, `!src/skills/audit/**`, `src/agents/gap-finder*`, `scripts/temper_pr.py` |
| [build](build.md) | Plan format, task loop, warm resume, commits and trailers | `scripts/temper_run.py`, `scripts/temper_plan.py`, `scripts/temper_brief.py`, `src/agents/worker*` |
| [review](review.md) | Reviewer contracts, evidence gate, disposition, what matters, caps, spec review, plan review, final review, security pass, second-family reviewer, tamper scan | `scripts/temper_dispose.py`, `scripts/temper_tamper.py`, `src/agents/**`, `!src/agents/worker*`, `!src/agents/gap-finder*`, `schemas/verdict.json` |
| [docs-model](docs-model.md) | Living specs, finish line, ownership headers, the index, glossary, spec lint, doc-sync, constraints, security file, approval classes, adoption | `scripts/temper_lint.py`, `scripts/temper_memory.py` |
| [records](records.md) | Live log, compact run record, event schema, export, audit | `scripts/temper_record.py`, `scripts/temper_audit.py`, `schemas/event.json`, `src/skills/export/**`, `src/skills/audit/**` |
| [harness](harness.md) | Packaging, model routing, setup, preflight, per-harness differences | `src/**`, `!src/skills/**`, `!src/agents/**`, `src/skills/setup/**`, `build/`, `scripts/temper_models.py`, `scripts/temper_preflight.py`, `scripts/temper_setup.py`, `dist/**`, `.claude-plugin/**`, `.agents/plugins/**` |

Terms: [GLOSSARY](GLOSSARY.md).

## Cross-cutting rules (owned here, linked from the specs)

- **X1. Standard library only.** Scripts are Python 3 with the standard library; nothing to install beyond the plugin.
- **X2. Fail loud.** Every script error names the fix (the command, file or setting). Nothing fails silently or degrades without being recorded.
- **X3. Never merge, never touch settings.** temper never merges a PR, never edits the user's harness settings or permissions, and never disables a sandbox.
- **X4. Plain language.** Every message to the user is plain language. "Explain this simply" is honoured at any point.
- **X5. Determinism where it matters.** Disposition, lint, tamper scanning, the acceptance gate and record validation are scripts, not prompts.

## Out of scope for v1 (recorded triggers in the design doc)

Built-in visual UAT (allowed on request only); pluggable backlogs (GitHub only); unattended backlog pulling; a destructive-command guard; a cost ceiling per run; promoting recurring findings to constraints; performance checks; changes spanning several repos; user-facing docs and changelog upkeep; `/steward` integration.
