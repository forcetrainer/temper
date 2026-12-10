# Agents need a runnable check

**Claim:** Without something it can run that says pass or fail, an agent stops when the work *looks* done.

**Strength:** Moderate. All three major providers give this guidance; only one vendor has measured it, and only for cost and time.

**Last checked:** 2026-12-10

## Sources

| Source | What it says | Strength |
|---|---|---|
| Anthropic, [Claude Code best practices](https://code.claude.com/docs/en/best-practices) | "Claude stops when the work looks done. If it has nothing to run that tells it whether the work actually *is* done, 'looks done' is all it has to go on." | Vendor guidance |
| Anthropic, [Effective harnesses for long-running agents](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents) | Without end-to-end checks, the agent "would fail [to] recognize that the feature didn't work end-to-end"; testing tools "dramatically improved performance". | Vendor experience; no numbers |
| Anthropic, [Harness design for long-running apps](https://www.anthropic.com/engineering/harness-design-long-running-apps) | Solo agent: 20 min, $9, core feature broken. With a separate checking harness: 6 h, $200, working game. | One case study |
| OpenAI, [Codex best practices](https://learn.chatgpt.com/guides/best-practices) | Define "done when", e.g. "tests passing… or a bug no longer reproducing". | Vendor guidance |
| Google, [Gemini CLI system prompt](https://raw.githubusercontent.com/google-gemini/gemini-cli/main/packages/core/src/prompts/snippets.ts) | "a change is incomplete without verification logic." | Vendor guidance |

## What would change this

A measured comparison showing agents reach the same correctness without a runnable check, on the kind of work this tool is used for.
