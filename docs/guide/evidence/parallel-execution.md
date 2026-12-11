# Parallel tasks: a modest speed-up, done carefully

**Claim:** Running independent tasks at the same time makes a typical feature about 1.2–1.4 times faster, not 2–3 times. It is safe only with declared file ownership, a single controller that lands one change at a time, and a check on the combined result.

**Strength:** Moderate. Independent benchmarks agree on the risks and on what makes it safe. The speed estimate comes from our own plans and has not yet been measured in real runs.

**Last checked:** 2026-12-10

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

No source measures a speed-up for parallel tasks *within one plan*. The gains people report are more changes shipped, not one change finished faster.

## What the tool does

- The planner declares only real dependencies between tasks.
- Up to 3 tasks run at once, each in its own copy of the code (a git worktree). A task starts only when its dependencies are done and its files don't overlap a running task's or a shared file (lockfiles, migrations, generated files).
- Only the controller lands tasks, one at a time, in plan order. If landing changed anything the reviewer saw, checks re-run and the changed lines are reviewed again.
- Every run records its real speed-up. If it stays below 1.15×, parallel tasks switch off.

**2026-12-10 note:** the rule above is replaced. Tasks now run one at a time in the run checkout. Side-by-side workers are an optional judgement by the orchestrator, used only when tasks are clearly independent and their files don't overlap. The sources and the research above still stand; the 3-at-once rule, the automatic 1.15× switch-off and the speed-up measurement were removed.

## What would change this

Measured speed-ups from real runs, either well above or below the estimate, or a rise in defects found at final review in runs that used parallel tasks.
