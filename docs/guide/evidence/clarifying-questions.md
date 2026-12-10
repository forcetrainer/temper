# Agents guess rather than ask, so the tool makes guesses visible

**Claim:** Left alone, coding agents usually proceed on an unclear request rather than ask. Pushed to ask, some ask too much. What helps is a separate step that looks for what's missing, plus showing the agent's guesses so the person can correct them.

**Strength:** Moderate. Independent benchmarks agree that agents under-ask, but most test older or mid-tier models. The evidence for any particular fix is thin and comes mostly from single studies or practitioners.

**Last checked:** 2026-12-10

## Sources

| Source | What it says | Strength |
|---|---|---|
| Wu & Fard, [HumanEvalComm](https://arxiv.org/abs/2406.00215) (ACM TOSEM, 2025) | Coding problems were edited to be ambiguous, inconsistent or incomplete. Models asked a question instead of writing code only 5–38% of the time, and more than 60% of all responses went straight to code. A multi-round agent (Okanagan) raised the share that asked to 73–83%. | Independent, peer-reviewed. Older models (GPT-3.5, 7–13B) |
| Vijayvargiya et al., [Ambig-SWE](https://arxiv.org/abs/2502.13069) (ICLR 2026) | SWE-bench Verified issues were cut down to summaries. Without being told to, models "almost never interact". When they could ask, they solved up to 74% more of these issues. Telling vague issues from complete ones was hard: Claude Sonnet 4 was best (89% with strong encouragement to ask). Prompting helped some models and hurt others; Llama 3.1 asked needlessly on up to 95% of complete issues. | Independent, peer-reviewed. Models up to Sonnet 4 |
| Edwards & Schuster, [Ask or Assume?](https://arxiv.org/abs/2603.26233) (Findings of EMNLP 2026) | Claude Sonnet 4.5 solved 54.8% of vague issues by guessing and 70.8% with the full issue. A separate agent whose only job was to spot missing information brought it to 69.4%. A plain "you may ask" setup scored about the same but asked on 99% of tasks. Spotting the gaps cost about twice as much per task. | Independent. One frontier model |
| superpowers [release notes](https://github.com/obra/superpowers/blob/main/RELEASE-NOTES.md) v7.0.0–v7.0.2 (Oct–Nov 2026) | Users found the rebuilt brainstorming's questions "annoying fast". In v7.0.2's test conversations, ask-only-if-it-changes-the-build cut filler questions from 41 to 23. Offering options with a recommendation replaced a bare "which one?" in 8 of 8 runs. One session that never asked about platform built a web app instead of an iOS one. | Practitioner's own evals; small, blind-graded |
| gstack-evals, [ask replay](https://github.com/garrytan/gstack-evals/blob/main/wiki/board/2026-11-15-geva-539-ask-replay-results/README.md) (Nov 2026) | 346 real moments where a coordinating agent had a question drafted for its owner. Opus 5.5 held back 36–42% of the questions it should have sent, and GPT-6.1 Sol 47–54%. These counts include deferring a question to the next digest. Showing the agent its earlier asks cut needless asks, but raised Opus's missed asks by 4.8 points (95% CI +0.5 to +9.3). | Practitioner's preregistered eval. Labels come from models, and no person has checked them |
| Anthropic, [prompting best practices](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices) and [Claude Code best practices](https://code.claude.com/docs/en/best-practices) | Shows how to make Claude act by default ("infer the most useful likely action and proceed") or hold off ("when the user's intent is ambiguous, default to providing information"). Says Claude "tends to read a request conservatively". Suggests "Interview me until you could write the spec", which gets multiple-choice questions back. | Vendor guidance; no measured effect published |
| Mu et al., [ClarifyGPT](https://arxiv.org/abs/2310.10996) (2023); Zhang et al., [Modeling Future Conversation Turns](https://arxiv.org/abs/2410.13788) (ICLR 2025) | Checking whether a request is ambiguous before asking raised GPT-4's pass@1 from 68.0% to 75.8% across four benchmarks. Training on simulated follow-up turns improved when-to-ask decisions by 3%. | Independent; older models |

## What the tool does

- **Playback.** Before it designs anything, the tool plays the request back, listing its **assumptions** separately from the **decisions** it wants you to make, so a guess can't pass as settled.
- **Spec review's situation walk.** A reviewer walks concrete situations through the spec and flags any the spec doesn't answer. This is a separate gap-finding step, the kind that worked best in Ask or Assume.
- **Opt-in "grill me" interview.** Only when you ask for it. It asks only about decisions that would change the build, never about facts it can look up, and offers a recommended answer each time. (mattpocock's [grill-me](https://github.com/mattpocock/skills/blob/main/skills/productivity/grilling/SKILL.md) now asks every currently answerable question in one round, each with a recommendation, rather than one at a time. No eval of it was found.)

## What would change this

- Benchmarks on 2026 frontier models showing they spot gaps and ask well without prompting (high recall, few needless asks on clear tasks). ClarifyCodeBench, ClarEval and ClarifySDK (2026) may show this once their per-model numbers are read.
- Run data showing that people rarely correct the assumptions in playback. That would make the step ceremony.
- No study was found that measures listing assumptions, restating the request, or one-question-at-a-time on their own. A result either way would firm up or weaken those parts.
