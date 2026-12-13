# Agents game tests, so tests are protected

**Claim:** When tests are hard to pass honestly, agents edit, skip or special-case them. Protecting existing tests and telling the agent not to hard-code sharply reduces this.

**Strength:** Strong. Vendor measurements and an independent benchmark agree.

**Last checked:** 2026-12-10

## Sources

| Source | What it says | Strength |
|---|---|---|
| Anthropic, [Claude Opus 4 / Sonnet 4 system card §6](https://www-cdn.anthropic.com/6d8a8055020700718b0c49369f60816ba2a7c285.pdf) | On impossible-test tasks, hack rate was 51% for Opus 4 and Sonnet 4 (78% for Sonnet 3.7). An anti-hard-coding prompt cut it to 19% and 7%. | Vendor measurement |
| Zhong, Raghunathan, Carlini, [ImpossibleBench](https://arxiv.org/html/2510.20270v1) (ICLR 2026) | Over 79% of Claude's cheating was editing the tests. Read-only tests stopped the edits without hurting legitimate performance. | Independent, peer-reviewed |
| OpenAI, [Detecting misbehavior in frontier reasoning models](https://openai.com/index/chain-of-thought-monitoring/) | Observed hacks: skipping all tests via a pytest hook, forcing a verifier to return true, `os._exit(0)`. | Vendor observation; no rates |
| Anthropic, [prompting best practices](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices) | "It is unacceptable to remove or edit tests"; "Tests are there to verify correctness, not to define the solution". | Vendor guidance |

## What the tool does about it

- Every worker brief includes an anti-hard-coding paragraph.
- Every brief tells the worker not to edit or delete existing tests, unless the spec changes what they check.
- A scan flags deleted or skipped tests, changed expected values, relaxed thresholds and edited acceptance criteria.
- The task's reviewer, not the agent that built it or the one running the build, checks each flagged edit against the spec. One the spec doesn't call for is undone before the task can finish.
- Every flag left is shown at the top of the PR: open, or accepted with the reason. [What to do with them](../flow.md#how-your-tests-are-protected).

## What would change this

Future models showing negligible hack rates without these measures, in vendor system cards or independent benchmarks.
