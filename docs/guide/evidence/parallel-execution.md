# One worker writes at a time; read-only work runs in parallel

**Claim:** One worker writing at a time is the safer rule. Read-only work (reviews, scouting) can run in parallel. Letting several workers write at once gains little for the extra cost and risk.

**Strength:** Moderate. Independent benchmarks agree on the risks; the reported gains from parallel agents are small and cost more.

**Last checked:** 2026-12-12

## Sources

| Source | What it says | Strength |
|---|---|---|
| Our own plans: 183 plans, 1,314 tasks, 13 repos | Median speed-up about 1.24× end to end (about 24 minutes per plan). Plans of 8 or more tasks gain about 1.4×; 28% of plans gain nothing. The plan's file lists predicted 20 of 21 real overlaps. | Own data; estimated, not measured |
| [CooperBench](https://arxiv.org/abs/2601.13295) (ICLR 2026) | Two agents working on the same code without a shared plan were about 30% less successful than one doing both tasks. | Independent benchmark |
| [Claim Plane](https://arxiv.org/abs/2608.00947) (2026) | Unconstrained parallel pairs passed 23%; with declared scopes, 50%. | Independent, small sample |
| [NP-Bench](https://arxiv.org/abs/2610.07261) (2026) | Disjoint scopes plus ordered merging took conflicts from 13 to 0. | Small, author's own planner |
| [Cognition, "Don't build multi-agents"](https://cognition.com/blog/dont-build-multi-agents) | Parallel agents make conflicting hidden decisions. | Vendor argument, no numbers |
| [gstack parallel crews](https://github.com/garrytan/gstack/blob/main/docs/unattended.md) | File ownership, a single controller that merges, pinned landings, and re-review when a merge touches reviewed code. | Vendor mechanism; outcomes self-reported |
| [Claude Code](https://code.claude.com/docs/en/agent-teams) and [Codex](https://learn.chatgpt.com/docs/agent-configuration/subagents) docs | Both advise against parallel agents editing the same files. | Vendor guidance |
| [When Are Parallel Subagents Effective for Coding?](https://arxiv.org/abs/2611.33893) (2026) | On randomly drawn repository-construction tasks, parallel subagents raised hidden-test pass rates by about 1 to 5 percentage points, at up to 3.8 times the cost of a single agent; gains were larger on hard tasks. | Independent benchmark; full text not read |

No source measures a speed-up for parallel tasks *within one plan*. The gains people report are more changes shipped, not one change finished faster.

## What the tool does

- One worker writes at a time, in the run checkout, whether it builds or fixes. A worker that hasn't reported is stopped first, and its uncommitted edits are saved as a patch and cleared.
- Read-only work (gap-finder, scouts, final reviewers, security pass) runs in parallel.
- Every task is committed and reviewed in plan order, so each commit works on its own.

## What would change this

Measured results from real runs showing that parallel writers finish a change faster at a similar cost, without more defects found at final review.
