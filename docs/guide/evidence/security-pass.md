# A plain security pass on risky changes, not a checklist

**Claim:** Security effort pays off in review, not in build-time reminders. A plain-language security review does as well as a checklist. A short line in every final review, plus a separate pass when a change touches risky areas, is the right size.

**Strength:** Thin to moderate. The direction is consistent across sources, but most 2026 numbers are vendor self-reports, and no independent study measures specific review prompts.

**Last checked:** 2026-12-10

## Sources

| Source | What it says | Strength |
|---|---|---|
| Veracode, [Oct 2026 update](https://veracode.com/press-release/veracode-finds-first-meaningful-gain-in-ai-code-security-since-2025-as-average-pass-rate-hits-62) | Best models now produce secure code about 73% of the time, up from a flat 45–55% until spring 2026. | Vendor; its own scanner |
| BaxBench, [arXiv 2502.11844](https://arxiv.org/html/2502.11844v3) | A generic security reminder while building: +1.6 points of security, −8.1 points of correctness (Claude 3.5 Sonnet). | Independent, peer-reviewed; older models |
| gstack, [cut-skills](https://github.com/garrytan/gstack/blob/main/docs/cut-skills.md) and [evals](https://github.com/garrytan/gstack-evals/blob/main/docs/all-results.md) | A plain "audit for security problems" prompt found more than an OWASP/STRIDE checklist skill (12/51 vs 8/51 on Opus). The confidence interval doesn't prove the checklist is worse. | Preregistered; small; tool's authors |
| Figma, [blog](https://figma.com/blog/how-figma-stays-ahead-of-vulnerabilities-with-agents) | Project-specific precedents raised recall from 44% to 64%, and precision from 15% to about 80%. | One company's self-report |
| Semgrep, [2026 benchmark](https://semgrep.dev/blog/2026/3-5x-more-true-positives-how-we-benchmark-ai-powered-detection/) | A dedicated security product matched a tuned prompt's recall at about 100× the cost per real finding. | Vendor comparing competitors |
| Anthropic, [claude-code-security-review](https://github.com/anthropics/claude-code-security-review) | Deliberately precision-tuned; excludes rate limiting, DoS and theoretical races. | Open-source prompt |
| Our runs | The general final reviewer caught real auth and session defects (a sign-out that didn't end the session; a rate limit bypassable by a forged header). Projects built this way scanned clean with dedicated tools. | Our data; anecdotal for the scans |

## What the tool does

- One security line in every final review, covering abuse and failing unsafely.
- A separate plain pass when a change touches the project's sensitive paths.
- The ecosystem's dependency audit when package files change.
- A short project security file that grows only from real findings.
- If you prefer Claude Code's `/security-review`, you can run it yourself. It's tuned for fewer, near-certain findings and skips rate-limit, DoS and race issues.

## What would change this

- Later scans finding security bugs in changes the trigger didn't select → make the pass always-on.
- 20–30 triggered passes finding nothing the final reviewer missed → drop the separate pass.
