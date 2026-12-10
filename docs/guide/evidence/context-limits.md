# The agent forgets, so decisions live in documents

**Claim:** A coding agent only knows what is in its context right now. Long contexts degrade, new sessions start blank, and compaction drops detail. So decisions and intent are written to durable documents (specs, plans, issues, records) for the work to be picked up reliably later.

**Strength:** Moderate. Long-context decay and blank sessions are well documented. The evidence that writing things down fixes the problem comes mostly from vendors, and one independent study found repo instruction files add little.

**Last checked:** 2026-12-10

## Sources

| Source | What it says | Strength |
|---|---|---|
| Liu et al., [Lost in the Middle](https://aclanthology.org/2024.tacl-1.9/) (TACL vol. 12, 2024) | Performance "is often highest when relevant information occurs at the beginning or end of the input context, and significantly degrades when models must access relevant information in the middle of long contexts." | Independent, peer-reviewed. Older models |
| Modarressi et al., [NoLiMa](https://arxiv.org/abs/2502.05167) (ICML 2025) | When the question and the answer don't share words, 11 of 13 models fall below half their short-context score by 32K tokens. GPT-4o drops from 99.3% to 69.7%. | Independent, peer-reviewed |
| Hong, Troynikov, Huber, [Context Rot](https://www.trychroma.com/research/context-rot) (Chroma, 14 Jul 2025) | 18 models, including Claude 4, GPT-4.1, o3 and Gemini 2.5: "model performance consistently degrades with increasing input length", "even on simple tasks". | Independent lab. Not peer-reviewed; Chroma sells retrieval |
| Anthropic, [Claude Opus 4.6](https://www.anthropic.com/news/claude-opus-4-6) (5 Feb 2026) | On MRCR v2 (8 needles, 1M tokens), "Opus 4.6 scores 76%, whereas Sonnet 4.5 scores just 18.5%." Calls context rot "a common complaint". | Vendor, self-reported. Big gains, but still short of reliable |
| Anthropic, [Effective context engineering for AI agents](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents) (29 Sep 2025) | Context is "a finite resource with diminishing marginal returns". "Overly aggressive compaction can result in the loss of subtle but critical context." Recommends structured note-taking, e.g. a NOTES.md file kept outside the context window. | Vendor guidance |
| Anthropic, [Effective harnesses for long-running agents](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents) (26 Nov 2025) | "Each new session begins with no memory of what came before", and "compaction isn't sufficient". The fix is a progress file (`claude-progress.txt`), a feature list that starts out "failing", and git history. | Vendor engineering report; no rates |
| OpenAI, [AGENTS.md guide](https://developers.openai.com/codex/guides/agents-md); Google, [GEMINI.md](https://geminicli.com/docs/cli/gemini-md/) | Codex loads AGENTS.md files each time a run starts. Gemini CLI's saved memories go into a GEMINI.md file that later sessions load. All three vendors use files on disk for memory. | Vendor docs; design choice, not evidence of benefit |
| Gloaguen et al., [Evaluating AGENTS.md](https://arxiv.org/abs/2602.11988) (ICLR 2026) | **Contrary.** Context files "do not generally improve task success rates" and raise inference cost by over 20%. Instructions that ask for more than the task needs make it harder. | Independent, peer-reviewed. Tests generic repo instruction files, not per-task specs |

## What the tool does

- Each task's intent and decisions go into a spec, and the steps into a plan. Both live in the repo, so a fresh session or a new worker starts from them, not from chat history.
- Specs stay current: when a decision changes, the spec is edited in place, so a new session doesn't pick up outdated intent.
- Deferred work and follow-ups become issues; run records say what was done and checked. Like the progress file and git log above, they let the next session pick up where the last one stopped.
- Briefs give a worker only what its task needs. The AGENTS.md study found that extra requirements make tasks harder.

## What would change this

- Independent tests showing current models keep earlier decisions reliably, for whole projects at 1M tokens or across compactions. Today's best vendor score (76% on 8-needle MRCR) does not show this.
- Controlled studies showing that per-task specs and plans, not only generic instruction files, add nothing or cost more than they save.
- Vendors shipping session memory that carries decisions forward without losing them, confirmed by independent tests.
