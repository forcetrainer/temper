<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/temper-wordmark-dark.svg">
    <img src="docs/assets/temper-wordmark.svg" width="420" alt="Temper: the T is drawn as a hammer, with a spark where it strikes">
  </picture>
</p>

<p align="center">
  <strong>Hand an AI coding agent a request. Get back a pull request you can trust.</strong><br>
  You make the two decisions that matter. temper plans, builds, reviews and tests everything in between.
</p>

<p align="center">
  <a href="https://github.com/forcetrainer/temper/releases/latest"><img src="https://img.shields.io/github/v/release/forcetrainer/temper?label=release&color=5257C2" alt="Latest release"></a>
  <a href="https://github.com/forcetrainer/temper/releases/latest"><img src="https://img.shields.io/github/release-date/forcetrainer/temper?label=released&color=5257C2" alt="Release date"></a>
  <img src="https://img.shields.io/badge/Claude_Code-plugin-E0964A" alt="Claude Code plugin">
  <img src="https://img.shields.io/badge/Codex_CLI-plugin-A34E86" alt="Codex CLI plugin">
  <img src="https://img.shields.io/badge/python-3.11%2B-3A8FD8" alt="Python 3.11 or newer">
  <img src="https://img.shields.io/badge/dependencies-none-2EA44F" alt="No dependencies">
  <a href="LICENSE.md"><img src="https://img.shields.io/badge/license-PolyForm_Noncommercial_1.0.0-59636E" alt="License: PolyForm Noncommercial 1.0.0"></a>
</p>

<p align="center">
  <a href="docs/guide/quick-start.md"><strong>Quick start</strong></a> ·
  <a href="docs/guide/flow.md"><strong>How it works</strong></a> ·
  <a href="docs/guide/evidence/README.md"><strong>The evidence</strong></a> ·
  <a href="https://github.com/forcetrainer/temper/releases"><strong>Releases</strong></a> ·
  <a href="https://github.com/forcetrainer/temper/issues"><strong>Issues</strong></a>
</p>

---

temper is a plugin for **Claude Code** and **Codex CLI**. You describe what you want in plain words, or point it at a GitHub issue. temper works out with you what "done" means, then hands the work to separate agents that build it, review it and test it, and opens a pull request written to be read in a minute. It never merges anything itself.

```
 you ask ─► sized ─► design ─► ✋ approve the spec ─► plan ─► build ─► final check ─► ✋ approve the PR
```

## Why temper

AI coding agents are capable, but left alone they have habits that cost you later. temper puts a check exactly where each one does damage.

| Left alone, an agent… | So temper… |
|---|---|
| **stops when the work *looks* done** | agrees a checkable finish line with you before any code is written |
| **grades its own work kindly** | has every piece of work reviewed by a fresh agent that didn't write it |
| **games its tests under pressure** | requires a test that fails without each change, and flags any edit that weakens one |
| **forgets the reasons behind a choice** | writes specs, plans and every decision to files in your repo |
| **asks you everything, or nothing** | asks one round of questions up front, then decides on its own and records why |

Every claim here is backed by research, vendor data or our own run records, with how strong the evidence is and when it was last checked. See [the evidence](docs/guide/evidence/README.md).

## How it works

<table>
<tr><td width="34%" valign="top">

**1. You ask**

In your own words, or with an issue:

`/temper:temper #123`

It also handles bug reports, review comments on an open pull request, failed CI and quick experiments.

</td><td width="33%" valign="top">

**2. It sizes the job**

- **Small** (a typo, a setting): it says what it will change and waits for your go.
- **Medium** (a change to existing behaviour): you approve a short change to the spec.
- **Large** (something new): the full design step.

</td><td width="33%" valign="top">

**3. It designs with you**

It reads your code first. A second agent hunts for what your request leaves unclear. You get **one round of questions**, each with a recommended answer.

</td></tr>
</table>

> ### ✋ Decision 1: approve the spec
> The spec ends in a short **finish line**: what the change **must do**, and what it **may miss**. A separate agent has already checked it for holes. This is the decision most worth your time: fixing a wrong assumption here costs one sentence, not a rebuild.

<table>
<tr><td width="50%" valign="top">

**4. It builds, without you**

The spec is split into small tasks. For each one, one agent builds it with tests, and **a different agent reviews it**. Problems that matter are fixed before the next task starts. Anything decided on your behalf is written down with its reason.

</td><td width="50%" valign="top">

**5. It checks the whole change**

Problems hide in the seams between tasks, so the finished change is reviewed again as one piece: a **security review** of anything sensitive, the **full test suite**, and a last scan for **weakened tests**.

</td></tr>
</table>

> ### ✋ Decision 2: approve the pull request
> The pull request opens with **what changed and how to try it**, then **what needs your attention**. If that section is empty, you know at a glance. Below are the decisions made for you, each with its reason. Merge it, ask for changes, or close it.

temper stops early only for something that can't be undone, a real choice that changes what you'd see, a problem it can't get past, or an environment it can't fix. Anything urgent that only you can act on, like a leaked password, reaches you straight away while the work continues.

## The method

temper is built on a small set of principles. Each links to its evidence.

- **Agree on "done" before building.** A checkable finish line beats an agent's sense that it's finished. ([evidence](docs/guide/evidence/checks-and-verification.md))
- **Nobody grades their own work.** Reviews are done by fresh agents that didn't write the code. ([evidence](docs/guide/evidence/independent-review.md))
- **Tests are the proof, so they're protected.** Weakened tests are caught and undone unless the spec calls for the change. ([evidence](docs/guide/evidence/test-gaming.md))
- **Ask during design; decide and record after.** In forge's run records, the recommended answer to a question asked mid-build was taken 33 times out of 34. ([evidence](docs/guide/evidence/when-to-ask.md))
- **Documents are the memory.** Nothing depends on what an agent happens to remember. ([evidence](docs/guide/evidence/context-limits.md))
- **Fix it now, don't defer it.** A problem that matters in new code is fixed in the same pull request. ([evidence](docs/guide/evidence/deferrals.md))
- **One writer at a time.** Two agents never change the same code at once; reviewers work side by side. ([evidence](docs/guide/evidence/parallel-execution.md))
- **Scripts for what should be certain.** Whether a finding must be fixed, whether a test was weakened and what runs next are decided by code, not judgement.

## Where temper comes from

temper grew out of [**forge**](https://github.com/forcetrainer/forge), an earlier workflow for coding agents: brainstorm, spec, plan and test-first building, with your approval at each step. forge works well and is still in use. temper isn't a correction of it, but a different approach to the same goal.

That approach was shaped by two things: forge's own run records (84 runs and 239 tasks across 7 projects, plus 330 review findings from 4 of them, each traced back to its cause), and published research on how coding agents behave. Where forge asks you to approve the design, the spec and the plan, temper asks for two decisions and writes down the rest. Every choice it makes differently is linked to its sources in [the evidence](docs/guide/evidence/README.md), with how strong the support is.

## Get started

**Requirements:** Claude Code or Codex CLI · Python 3.11+ (nothing else to install) · a git project on GitHub · the [`gh`](https://cli.github.com) command line tool, signed in.

<table>
<tr><th width="50%">Claude Code</th><th width="50%">Codex CLI</th></tr>
<tr><td valign="top">

```bash
claude plugin marketplace add forcetrainer/temper
claude plugin install temper@temper
```

</td><td valign="top">

```bash
codex plugin marketplace add forcetrainer/temper
codex plugin add temper@temper
```

</td></tr>
<tr><td valign="top">

Set up each project once:

```
/temper:setup
```

Then ask for something:

```
/temper:temper add a --version flag
```

</td><td valign="top">

Set up each project once:

```
$temper-setup
```

Then ask for something:

```
$temper add a --version flag
```

</td></tr>
</table>

Setup shows what it will add before adding it, checks your machine, and prints the exact fix for anything missing. Installing always gives you the latest release, never work in progress.

**→ The [Quick start](docs/guide/quick-start.md) walks you from install to your first pull request.**

<details>
<summary><strong>Updating</strong></summary>

- **Claude Code:** `claude plugin marketplace update temper`, then `claude plugin update temper@temper`, then start a new session.
- **Codex CLI:** `codex plugin marketplace upgrade`.

</details>

## Is it for you?

**A good fit** if you want to hand off whole pieces of work and come back to a pull request you can check quickly, and you'd rather answer a few good questions up front than supervise a session.

**What it costs:** more time and tokens than asking an agent directly, because every piece of work is independently reviewed. Each run keeps a record on your machine of where the time and cost went, and the pull request ends with a summary.

**What it needs from your project:** tests it can run. temper trusts them to say when something works. If your project has none, it offers to set up a small suite first.

## Documentation

| | |
|---|---|
| [**Quick start**](docs/guide/quick-start.md) | From install to your first pull request |
| [**How temper works**](docs/guide/flow.md) | Every stage, what it decides and what it asks, reading the pull request, interrupted work, tidying up |
| [**The evidence**](docs/guide/evidence/README.md) | Why each part of the method exists, and how strong the support is |
| [**Releases**](https://github.com/forcetrainer/temper/releases) | What changed in each version |

## Status

temper is young and changing quickly, and temper itself is built with temper. It is honest about what it can't guarantee yet: reviewers are *told* not to change your files but nothing technically stops them, and agents could edit temper's run records (it checks them afterwards). See [known limits](docs/guide/flow.md#known-limits).

Found a problem or have an idea? [Open an issue](https://github.com/forcetrainer/temper/issues).

## License

temper is free to use, change and share for **non-commercial purposes**, under the [PolyForm Noncommercial License 1.0.0](LICENSE.md). Personal projects, study, hobby work, charities, schools and public bodies are all covered. When you share it, keep the license and its `Required Notice` line with it.

Using temper for a business, including on your employer's code, needs a commercial license. To ask for one, [open an issue](https://github.com/forcetrainer/temper/issues).

The temper name and logo aren't covered by the license. Please don't use them for your own products.

<details>
<summary><strong>Developing temper</strong></summary>

Run the plugin from your checkout, so you always use the code in front of you:

```bash
claude --plugin-dir /path/to/temper/dist/claude-code
```

`dist/` is generated: edit `src/`, `scripts/` or `schemas/`, then run `python3 build/generate.py`. Tests: `python3 -m unittest discover -s tests` (or `python3 tests/parallel.py`, about four times faster). Conventions are in [AGENTS.md](AGENTS.md), releasing in [CONTRIBUTING.md](CONTRIBUTING.md).

</details>
