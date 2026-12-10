# Test outcome over test-first ritual

**Claim:** Every behaviour change should ship with a test that fails without the change, its expected values taken from the spec rather than the code. Requiring tests to be written *first*, as a strict ritual, adds cost without a measured benefit.

**Strength:** Moderate. No source shows that the order improves results, but the direct comparisons are few. Bug fixes rest mainly on one preregistered eval; feature work rests on one small study.

**Last checked:** 2026-12-10

## Sources

| Source | What it says | Strength |
|---|---|---|
| gstack-evals, [B2 results](https://github.com/garrytan/gstack-evals/blob/main/wiki/board/2026-11-22-capy-b2-test-first-results/README.md) | 183 real bug fixes, 3 frontier models. Test-first steps followed in 80% of sessions; bugs fixed −1.5 points [−3.8, +0.9]. Opus took 255 → 474 s per session. | Measured, preregistered; tool's authors |
| Böckeler (Thoughtworks), [TDD inside the agent loop](https://martinfowler.com/articles/exploring-gen-ai/tdd-in-the-agent-loop.html) | New features: no discernible quality or mutation-score difference; TDD used 3–8.5× the tokens. | Independent; small sample |
| Chen et al., [arXiv 2602.07900](https://arxiv.org/html/2602.07900v2) | Encouraging or discouraging agent-written tests changed resolve rates by 0 to −2.6 points (not significant). Discouraging tests cut input tokens 33–49%. | Independent, paired |
| Konstantinou, Tambon, Papadakis, [arXiv 2607.05139](https://arxiv.org/abs/2607.05139) | Tests written after the code copy its faults: 14% fault detection vs 25% for independently written tests. | Independent; preprint |
| Charoosaei, Richter, Papadakis, [arXiv 2610.11835](https://arxiv.org/abs/2610.11835) | 8–17% of model-written regression tests lock in existing faults. | Independent |
| Mathews & Nagappan, [arXiv 2402.13521](https://arxiv.org/html/2402.13521v2) | Tests given to the model as the spec raise solve rates by 9 to 30 points. | Independent; function-level puzzles |
| Vendors: [Anthropic](https://code.claude.com/docs/en/best-practices), [OpenAI](https://learn.chatgpt.com/guides/best-practices), [Google](https://raw.githubusercontent.com/google-gemini/gemini-cli/main/packages/core/src/prompts/snippets.ts) | All recommend tests or checks. Test-first only for bug fixes (Anthropic, Google); none for features. Cursor's [blog](https://cursor.com/blog/agent-best-practices) recommends strict red-first. | Guidance; no measurements |

## What the tool does

- A reviewer confirms each new test fails without the change.
- Expected values come from the spec or issue, never from the code. That captures the independence benefit test-first is meant to give.
- Red-first remains the default for bug fixes.

## What would change this

- A feature-work eval where strict test-first order pays for its cost.
- A move to weaker implementing models.
- Our run records showing reviewers skip or game the "fails without the change" check.
