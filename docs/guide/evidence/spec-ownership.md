# Smaller specs, each owning its part

**Claim:** Agents read long documents less reliably, so a spec that keeps growing loses accuracy. Splitting helps only if each task then loads less, and only if every rule has exactly one home that the others link to.

**Strength:** Strong that length hurts; moderate on how to split. No benchmark compares one big spec with many small ones for coding agents.

**Last checked:** 2026-12-10

## Sources

| Source | What it says | Strength |
|---|---|---|
| Du et al., ["Context Length Alone Hurts LLM Performance"](https://arxiv.org/abs/2510.05381) (EMNLP Findings 2025) | Accuracy fell 13.9–85% as input grew, even when everything fit and the extra text was blank. | Strong, peer-reviewed |
| [NoLiMa](https://arxiv.org/abs/2502.05167) (ICML 2025) | When the rule and the task use different words, 11 of 13 models fell below half their short-input score at 32K tokens. | Strong, peer-reviewed |
| [IFScale](https://arxiv.org/abs/2507.11538) (2025) | Instruction-following drops as the number of instructions rises. | Medium, workshop paper |
| [Evaluating AGENTS.md](https://arxiv.org/abs/2602.11988) (ICLR 2026 workshop) | Context files barely change task success; concrete instructions are followed. | Strong, but contrary in part: restructuring may save cost more than it improves correctness |
| [Anthropic, context engineering](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents); [Claude Code memory docs](https://code.claude.com/docs/en/memory) | Load the smallest high-signal set; load the rest on demand. When two instructions contradict, the model "may pick one arbitrarily". | Vendor guidance |
| [OpenSpec](https://github.com/Fission-AI/OpenSpec), [arc42](https://faq.arc42.org/questions/J-1/), [Pocock's glossaries](https://github.com/mattpocock/skills) | Split by area of the system; keep cross-cutting rules in one owning document and link to it. | Practitioner consensus |
| Forge incident #62 | Two specs stated the same rule differently, and the agent followed the stale one. | Own data, one incident |

## What the tool does

- Each spec declares the code and rules it owns. Cross-cutting concerns (sign-in, errors, design tokens) get their own spec, which others link to and never restate.
- A spec past about 500 lines gets a split *suggestion* when most changes need only part of it. It never stops the work.
- For each change, the agent loads only the specs that own the files being changed, plus the cross-cutting specs they link to.
- A deterministic check catches broken links, specs missing from the index, overlapping ownership, code no spec owns, and rules stated in two places.

## What would change this

A benchmark showing that agents do as well with one large spec as with split ones, or our own runs showing that the agent regularly misses rules because it didn't load the right spec.
