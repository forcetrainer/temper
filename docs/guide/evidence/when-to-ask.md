# Ask during design; decide and log after

**Claim:** Questions to the human belong in design, where the choices are real. After the spec is approved, almost every question has one sensible answer. The agent should take it, log it, and show it at the PR, stopping only for a short list of things that can't wait.

**Strength:** Moderate. It rests mainly on our own run data, with consistent practitioner practice and a known failure mode to guard against.

**Last checked:** 2026-12-10

## Sources

| Source | What it says | Strength |
|---|---|---|
| Our runs: forge questions on the Claude path (private audit) | Design phase: 81 of 87 questions were real choices. After design: 80 of 86 had one clear answer or were mechanical. Mid-build questions took the recommended answer 33 of 34 times, yet waited about 67 hours in total. | Our data; classification is judgment |
| Our runs: Codex time (`run-evidence.md`) | Runs sat idle 104 h waiting on a person, against 90 h of machine time. Cold restarts after stops were the largest single waste item (12.9% of machine time). | Our data |
| superpowers, [subagent-driven development](https://github.com/obra/superpowers/blob/main/skills/subagent-driven-development/SKILL.md) | "Rulings, not stalls": log `Ruling: what — why — cost if wrong`; only four conditions stop a run. | Practitioner practice |
| pstack, [poteto-mode](https://github.com/cursor/plugins/blob/main/pstack/skills/poteto-mode/SKILL.md) | Ask only for choices no run can settle; prototype the rest. | Practitioner practice |
| gstack-evals, [autoplan record audit](https://github.com/garrytan/gstack-evals/blob/main/wiki/board/2026-11-10-geva-513-autoplan-record-audit-results.md) (summarised in [all-results](https://github.com/garrytan/gstack-evals/blob/main/docs/all-results.md)) | Audited 40 of autoplan's own run records: its gate let an agent's own words settle three items only the owner should decide. | Single source; a project auditing its own tool. A failure mode to guard against, not a rate. |

## What the tool does about the failure mode

- The stop conditions are mostly deterministic.
- Changes touching the project's sensitive paths are always flagged at the PR.
- Every ruling is visible in the PR's "Decisions" section.

## What would change this

Run records showing rulings that the user reverses at the PR often enough to cost more than the stops they replaced.
