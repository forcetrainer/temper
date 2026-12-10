# A separate reviewer beats self-review

**Claim:** Work should be checked by a reviewer that didn't write it. Agents grading their own work approve it too readily, and an independent reviewer finds real defects, especially in a final review of the whole change.

**Strength:** Strong. Vendor experience, an independent measured eval, and our own run data agree.

**Last checked:** 2026-12-10

## Sources

| Source | What it says | Strength |
|---|---|---|
| Anthropic, [Harness design for long-running apps](https://www.anthropic.com/engineering/harness-design-long-running-apps) | Agents "reliably skew positive when grading their own work"; "tuning a standalone evaluator to be skeptical turns out to be far more tractable". | Vendor experience |
| gstack-evals, [results](https://github.com/garrytan/gstack-evals/blob/main/docs/all-results.md) | Diff review with an enforced reviewer: +22.6 points of blocking-bug recall. Adding a reviewer from a second model family: +14.4 points on Opus, +10.0 on GPT Sol. | Measured, preregistered; run by the tool's authors |
| Our runs: re-trace of 330 review findings, 4 repos (private audit) | 60% were real defects. In one repo, all three high-severity defects were found by the final review after every task review had passed. Final review needed a fix in 67% of Codex runs. | Our data; medium confidence |
| pstack, [shipping playbook](https://github.com/cursor/plugins/blob/main/pstack/skills/poteto-mode/playbooks/shipping.md) | "Only a non-author verdict counts; green CI is not a verdict." | Practitioner rule |

## Caveat from our own data

About 40% of what reviewers made the builder fix changed nothing a user could see. Most of it was forge's own test-quality and rule-citation findings. That's why the successor makes those findings advisory instead of required.

## What would change this

Evidence that same-model self-review matches an independent reviewer on real defects found. Or our run records showing the final review stops finding defects that task review missed.
