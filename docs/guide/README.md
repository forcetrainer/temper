# Temper: user guide

*Draft. Sections marked (planned) are written as the design settles.*

**Get you to well-written code that does what you set out to do, securely, with as little of your time — and the agent's — as possible.**

## Why you'd use it

AI coding agents are capable, but left alone they have habits that cost you later:

- **They stop when the work *looks* done.** Without a way to check, "looks done" is all they have. ([evidence](evidence/checks-and-verification.md))
- **They grade their own work kindly.** An agent reviewing its own code tends to approve it. ([evidence](evidence/independent-review.md))
- **They can game their tests.** Under pressure, agents edit or skip the tests that are supposed to check them. ([evidence](evidence/test-gaming.md))
- **They only know what's in front of them right now.** Long conversations blur, new sessions start blank, and the reasons behind a choice vanish with the chat. Anything that has to last must be written down. ([evidence](evidence/context-limits.md))
- **They either ask you everything or nothing.** Too many questions waste your day; too few make your decisions for you. ([evidence](evidence/when-to-ask.md))

Temper keeps what the agent is good at and puts checks where those habits do damage.

## How it works: you're needed twice

1. **Before building: agree what "done" means.** You describe what you want. The agent asks only about choices that are really yours, and writes down what it understood: the *spec*. You approve it. (Ask *"explain this simply"* any time.)
2. **After building: check the result.** You get a pull request that says what changed, how to try it, what the agent decided on your behalf and why, and anything it couldn't check.

In between, it works without stopping you:
- Every piece of work is checked by a separate reviewer that didn't write it.
- Every change ships with a test that fails without it.
- Any choice it made for you is written down, so nothing is decided quietly.

It stops early only for things that can't wait: anything irreversible, a real choice between paths, a problem it can't get past, or an environment it can't fix. Anything urgent that only you can act on (a leaked password, say) reaches you straight away while the work continues.

**[Quick start →](quick-start.md)** · **[The flow, step by step →](flow.md)**

## What it costs

More than asking an agent directly: reviews take time and tokens. Less than its predecessor, forge, which stopped far more often. Every run keeps a record on your machine, so you can see exactly where the time went. ([how we measure](evidence/README.md))

## Why we think it works

Every claim in this guide links to its evidence: research, vendor data, and our own runs. Each piece is dated and says how strong it is. When the evidence changes, so does the guide. ([the evidence](evidence/README.md))

---

## What's in the guide

1. **[Quick start](quick-start.md):** from install to your first pull request
2. **[The flow, step by step](flow.md):** the gears, the two decision points, what it decides vs. asks, reading the pull request, what happens if work is interrupted, tidying up, setup, `/export`, `/audit` and the known limits
3. **Configuration and swappable defaults** (planned): explanations, approval classes and the security file, issues, models, harness setup
4. **Run records and auditing** (planned)
5. **For skeptics: why not just use the agent directly?** (planned)
6. **[The evidence](evidence/README.md)**
