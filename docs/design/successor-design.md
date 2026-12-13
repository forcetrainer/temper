# Successor design (working draft)

Step 3 of the plan: the successor's flow. This draft builds on the controls audit (`docs/audit/forge-controls-audit.md`): the IDs below (A2, N7, …) refer to it. The name is TBD (step 4).

## Goal

> **Get you to well-written code that does what you set out to do, securely, with as little of your time — and the agent's — as possible.**

Every feature has to answer two questions:
- Which of the four does it serve: quality, outcome, security, or efficiency (human time first, then machine time)?
- Is it worth what it costs in the others?

## The flow

```
setup (once)   doctor: check git/gh per harness, print config to add; scaffold docs/forge/
   │
intake         size the work → gear 1 / 2 / 3
   │
   ├─ gear 1 (trivial)     one-line defaults → change + test → PR
   ├─ gear 2 (spec delta)  amend living spec → ▶ approve spec diff → build → PR
   └─ gear 3 (new/feature) ↓
design         questions only for real forks (ADR bar; nothing a run can settle), each with a default,
               asked in outcome terms
spec review    one cold pass that walks unconsidered situations → fix → resumed check (max 2)
               → leftovers become test cases
▶ GATE 1       user approves the spec
plan           written + linted; one contradiction-only review; tiers with a one-line reason; no gate
build loop     per task, one at a time in the run checkout: worker (tier model; anti-hard-coding brief; tests from the spec)
               → orchestrator commits → cold reviewer (evidence-gated findings)
               → script decides fix / advisory / defer → resumed re-review of new changes only (max 2)
               anything not on the stop list → a ruling, logged
final review   whole change + security line (+ triggered security pass) + test-tampering scan
               (+ second-family reviewer if available) → fix loop → doc-sync (specs, index, glossary)
▶ GATE 2       user reviews the PR
```

### Stop list (after gate 1)

The run stops for the user only when:

1. An action is irreversible or reaches outside the worktree.
2. A real fork comes up: it passes the ADR bar, no run can settle it, and the options change what the user would see at the PR.
3. A limit is hit: no independent reviewer is available, or a task at the review cap blocks the next task (see the build loop).
4. The environment is broken and the agent can't fix it. The stop gives the exact command to run.

Everything else is a ruling (`what — why — cost if wrong`), logged and shown at the PR.

**Alert, don't stop:** anything urgent that only a human can act on (e.g. rotate a leaked credential, check for past exploitation) is sent to the user immediately while the run keeps working, and it leads the PR.

### PR body (gate 2)

The PR body contains, in order:
- summary;
- how to try it;
- **decisions** (the rulings);
- **spec changes** since approval (N13);
- approval-class flags;
- advisory findings;
- deferred work, with the issues filed;
- unverified checklist;
- tier mix;
- run summary.

## Decisions so far

| Date | Decision | Basis |
|---|---|---|
| 2026-12-10 | **Two human gates: the spec and the PR.** No plan gate. | The user doesn't read plans. Audit §1.3: 80 of 86 post-design questions had one answer. |
| 2026-12-10 | **TDD:** drop the Iron Law. Keep: a test that a reviewer shows fails without the change; expected values from the spec; existing tests protected; an anti-hard-coding brief (N10). Red-first is a one-line default for bug fixes. | `audit/work/tdd-evidence.md`, `vendor-testing-guidance.md` |
| 2026-12-10 | **Plan review:** one contradiction-only pass, resumed rather than restarted, with no stops. | `audit/work/plan-review-cost.md` |
| 2026-12-10 | **Disposition by evidenced effect.** Test-quality, style and rule-citation findings are advisory. | Audit §1.1 |
| 2026-12-10 | **Second-family reviewer:** pluggable at the final review, off unless configured and probed. "Unavailable" is never recorded as a pass. | gstack +10–14 points; single-model reality |
| 2026-12-10 | **Visual UAT:** only when the user asks. The user can authorize automation for it. | User decision |
| 2026-12-10 | **Approval classes:** flagged at the PR, not a stop. A post-approval spec change shows at the PR; it doesn't stop the run. | User decision |
| 2026-12-10 | **Explanations on demand.** At each gate, a one-line offer: "want this explained in plain terms?" A user-level setting `explain: ask \| always \| never` (default `ask`). Explanations are generated, never stored. Specs stay agent-facing; no plain-language layer in specs. | The user doesn't want spec inflation (lesson from BMAD). |
| 2026-12-10 | ~~Run records are committed to the repo.~~ **Superseded the same day by "Run records stay local", below.** | |
| 2026-12-10 | **Security, sized to evidence:** see the section below. | `audit/work/security-pass-evidence.md` |
| 2026-12-10 | **Intake and sizing.** Gear 1: no spec'd behaviour changes. Gear 2: behaviour changes inside a spec'd system. Gear 3: new system or architecture (new dependency, data store, integration or trust boundary), no owning spec, or a design that doesn't fit in a paragraph. The agent states the gear in one line and proceeds unless redirected. Work only escalates. The gear and any escalation are recorded. | Forge's architecture test, made concrete. Forge never recorded gears, so mis-sizing couldn't be measured. |
| 2026-12-10 | **Gear 2 amends the spec before the build**; the user approves the amendment. (Forge amended after.) | The spec drives the coding loop; the user approves what the work is built and reviewed against. |
| 2026-12-10 | **Gears 1 and 2 get an independent reviewer.** Gear 1 skips it for docs, copy and config changes. (Forge's gear 2 had none.) | Independent review is the best-evidenced control. |
| 2026-12-10 | **Injected context stays minimal.** Anything loaded into every session must justify its tokens. Documents earn their place by being specific to the work. | Generic AGENTS.md files didn't raise success and cost 20%+ more (Gloaguen et al., ICLR 2026). See `guide/evidence/context-limits.md`. |
| 2026-12-10 | **Design stage (gear 3):** explore (with a files-read list) → scope check → design questions (real forks only, with defaults, in outcome terms) → a **playback** that lists decisions and assumptions separately and doesn't wait → write spec → spec review → **one gate**. Forge's separate design-digest approval is dropped. | The user approves the actual reviewed spec, not a summary of a spec not yet written. A misread costs one review round (about 4 min), not an hours-long stop. |
| 2026-12-10 | **Spec review:** one cold discovery pass with the situation walk; findings become fix now, test case downstream, or user's call; a resumed verification lap of the fixes only, at most 2; "user's call" findings wait for the gate, with no mid-review stop. No round counting, stake labels, scoped re-reviews or separate authoring checker. | #160's model plus C20 (spec silence was the largest defect source). |
| 2026-12-10 | **Specs own things.** Each spec declares the code paths and rules it owns. Cross-cutting concerns (auth, errors, design tokens) get their own spec, which others link to and never restate. Split past about 500 lines when a typical change needs only part of the spec, along ownership lines; any axis is allowed. Specs for a change are found by mapping its files to owners, plus one hop to linked cross-cutting specs. Reviewers load only those. The index lists ownership. Lint checks broken links, unindexed specs, overlapping ownership, unowned code and restated rules. Split suggestions are lint warnings, never stops. The four-system cap is dropped. | `audit/work/spec-splitting.md`: long documents degrade agents (strong evidence); splitting helps only if each task loads less; contradictions between files were a real forge incident (#62). |
| 2026-12-10 | **Clarification.** Gear 3 design starts with a **separate gap-finder agent**: it reads the request plus the relevant specs and code and lists what is missing or ambiguous. The main agent resolves what it can by looking it up, and asks the user only real forks, in one round, each with a recommended answer. The playback lists assumptions separately from decisions. "Grill me" is opt-in. Questions asked and assumptions corrected are recorded. Gear 2 has no gap-finder. | Agents mostly guess rather than ask. A dedicated gap-finder brought Claude Sonnet 4.5 from 54.8% to 69.4% on vague issues (vs 70.8% with full information), at about twice the cost per task; a plain "you may ask" asked on 99% of tasks. `guide/evidence/clarifying-questions.md` |
| 2026-12-10 | **Planning.** One plan per shippable change. Each task has: goal, spec sections delivered, Files (informational), Tests (expected values from the spec; guidance, not contract items), fenced acceptance commands, tier with a one-line reason, and Depends. Then lint and one contradiction-only review; a spec defect amends the spec with no stop. Models are resolved and pinned at run start. No gate. Gear 2 has no plan. **The plan is intent; the run record is what happened** (resolved models, attempts, findings, rulings, stops, timings). Plan amendments mid-run are committed and recorded as rulings. The plan (committed) and the local run record together are the execution history. | User agreed. The audit had to reconstruct intent vs outcome; keeping them apart makes that comparison direct. |
| 2026-12-10 | **Security problems in older code are fixed, not stopped on.** A contained fix happens in the run as a ruling and leads the PR ("Security fixes outside the plan"). A fix that changes behaviour users rely on is a real fork. Human-only actions become an immediate **alert** while work continues. The stop list drops from five conditions to four; security no longer has its own entry. | User challenge: why stop? The two older-code privacy leaks in work repo 2 were real, yet each went to a separate repair run. Only human-only actions need the user, and they need an alert, not a stop. |
| 2026-12-10 | **Build loop:** brief (task spec sections plus linked cross-cutting specs, behaviours with expected values, acceptance commands, anti-hard-coding, don't edit existing tests, report rather than invent a workaround) → worker (native subagent; never commits or touches git) → orchestrator (acceptance on the uncommitted tree; commit only on a pass; tamper scan on the committed task, which landing waits for) → cold reviewer (diff, spec sections, results; evidence-backed findings; confirms new tests fail without the change) → disposition script → resumed worker fix → resumed reviewer on new changes only, max 2 rounds. Stalled worker: one fresh retry. Warm resume from the run record; committed tasks are never redone. | Audit B, E, N2, N5, N7, N10. |
| 2026-12-10 | **Review cap with an open real defect:** mark the task "open blocker", keep building tasks that don't depend on it, and stop only before a dependent task. The blocker leads the PR. | Cap hit in about 4% of tasks (9 of 239); independent work shouldn't wait. User chose (b). |
| 2026-12-10 | **Trivial-tier tasks in a plan** get acceptance checks only, with no per-task reviewer; the final review covers them. | B16; user agreed. |
| 2026-12-10 | **Speed: parallel tasks in v1.** The planner declares only real dependencies; lint flags an unexplained pure chain. Up to 3 tasks at once, each in its own worktree from the current tip, started only when its dependencies have landed, its declared files don't overlap a running task's, and it touches no shared hotspot (lockfiles, migrations, generated files). Only the orchestrator lands tasks, one at a time in plan order (linear history); the review base is the task's start commit; a patch-id check confirms the landed change matches what was reviewed, with acceptance re-run and a re-review of changed lines on drift. **Read-only work runs in parallel freely** (final reviewers, security pass, gap-finder, scouts). Speedup is recorded per run; parallel tasks turn off if they stay below 1.15×. Parallel runs (several features at once) are supported by per-run worktrees but not pushed. | The user's goal is faster delivery of one feature. Local plans: 1.24× median end to end, ~1.4× at 8+ tasks; declared Files predicted 20 of 21 real overlaps; work repos were 30 of 35 pure chains. The bigger levers are fewer stops and less repeated work. `audit/work/parallel-execution.md` |
| 2026-12-10 | **Final review, doc-sync, PR.** Final review runs read-only checks in parallel: the main reviewer at the plan's highest tier (seams between tasks, plus the security line); the triggered security pass; the second-family reviewer if available; dependency audit; whole-change tamper scan (including spec or acceptance edits since approval); the full suite. Same fix loop and cap; open defects become PR blockers. Doc-sync may record what was settled where the spec was silent, plus index, glossary and security precedents, but never rewrites an approved rule to match the build; every change shows in "Spec changes". The orchestrator writes the compact run record (local), files issues, pushes and opens the PR with `Closes #N`, and never merges. **PR order:** what changed and how to try it; needs your attention (blockers, alerts, security fixes outside the plan, sensitive-path flags, unverified checklist); decisions; spec changes; advisory (collapsed); deferred (issues); run summary. | User agreed the ordering. #113: final review found contract breaks in 9 of 9 runs. |
| 2026-12-10 | **Nothing written on this branch is ever deferred.** The disposition script refuses to defer any finding located in a file created or changed on the branch: real defects are fixed, advisory items are listed in the PR, and anything open at the cap is a PR blocker. The only deferral is a real defect in older code outside the plan's area, filed as an issue. New scope is proposed at gate 1 as "discovered" and filed only if accepted. Deferrals per run are recorded. | User's main pain: deferrals in brand-new code. Causes: the in-run defer rule (all code in a new project is in-run), label-driven disposition (37 of 43 real in-diff defects labelled "improvement"; 8 of 14 dismissals in work repo 1 were real), and agent-filed ideas (about 35 closed on 12-04). |
| 2026-12-10 | **Issues.** GitHub only for now. Issues as input are first-class (`#123` becomes the request; the gap-finder runs on it; the PR closes it). Auto-filed issues: only real defects in older code outside the plan, and human-only actions. Every filed issue gets `needs-human` or `agent-ready`. Unattended backlog pulling is a trigger, not built. Issues are staged if `gh` fails. | User decisions. |
| 2026-12-10 | **`setup` and preflight.** `setup` (user-run; first use or any time) scaffolds `docs/forge/`, proposes the starter security file, runs all probes (scratch commit object and ref, worktree add/remove, `git ls-remote`, `gh auth status` and `gh api user`, `python3`, the declared test command) and prints the narrowest per-harness config fix. **Preflight** (automatic) runs the git, worktree and `gh` probes at the start of every build run, right after the user approves, while they are present. For a failure it first tries to resolve: a per-command elevation request through the harness's own approval, never bypassing it, never disabling the sandbox wholesale, never editing settings; it also prints the config to make it permanent. Unresolved: an unwritable `.git` stops before any work; no worktrees means serial tasks; no `gh` or push means an alert, then local commits, staged issues, and the exact push and PR command at the end; a failed fetch is noted as a stale base. Probe results are recorded. The name avoids "doctor" (overused); the skill is `setup`, namespaced by the product name. | 6 Codex runs died at `git add -A`; 184 sandbox-off calls in one repo; 3 Playwright permission stops (one waited 4.3 h). The environment was discovered broken only at the step that needed it. |
| 2026-12-10 | **Run records stay local; `export` makes them sendable.** Two tiers, both in `.forge/runs/` (gitignored, never committed): a **live log** (full per-event detail, used for warm resume and crash recovery, deleted after the run ends) and a **compact record** (about 5–15 KB per typical run: a header; one line per task with every attempt's role, duration, tokens, resumed and outcome; one line per finding with a summary capped at about 100 characters; one line per question, playback correction, gate, stop, alert, ruling, plan amendment, spec change, deferral and blocker; relative times, defaults omitted, short codes). The compact record is kept permanently on the machine. Every line is written through one schema-validated script; it never holds command output, environment values, file contents, briefs or transcripts. **`export`** bundles the chosen compact records into one file, shows the user exactly what is in it, offers to strip finding summaries and paths, and never uploads anything: the user sends it however they like. The audit tool reads exported bundles. | User decision: committing records adds weight to every clone and publishes reviewer findings in public repos. A sendable export keeps the auditability that made this audit possible. Forge's local run folders measured 1.4 MB median per run (9 runs). |
| 2026-12-10 | **Bug fixes start from a failing reproduction,** at any gear; it becomes the task's acceptance check. If the bug can't be reproduced, the agent says why and uses the best substitute (log check, manual step on the PR checklist). A "bug" that is really a spec gap becomes a gear 2 amendment. | The strongest test-first evidence is for regression tests. User agreed. |
| 2026-12-10 | **Unspecified code.** Gear 2 on code with no spec first writes an **"as built"** section for just the touched area, from the code and tests. It is marked descriptive, not approved: reviewers treat it as context, not rules. The user approves only the change; "as built" parts become rules when a later change approves them. `setup` on an existing repo can draw a light area map with ownership. This also covers migrating older per-change specs. | Most target users (people moving off vibe coding) have no specs. OpenSpec's brownfield-first approach. User agreed. |
| 2026-12-10 | **After the PR opens.** PR comments and CI failures are input, like issues: gear 1 or 2 on the same branch, same review loop, PR body updated; a behaviour-changing comment is a spec amendment. Merge conflicts: the orchestrator rebases and the resolved hunks are re-reviewed. If `setup` finds CI config, the final review runs CI's commands locally. No `/steward` integration, so both harnesses get the same rules. | User keeps branches open for review iteration. User agreed. |
| 2026-12-10 | **Mid-run redirects** are classified, and the classification is stated aloud: (1) a clarification that fits the spec is a ruling, and work continues; (2) a spec change stops new tasks from starting, lets running tasks finish without landing, amends the spec for the user's approval, re-plans the affected tasks, and fixes conflicting committed work with new tasks (no history rewrite); (3) stop leaves the branch and records why, so the run can resume. | User agreed. |
| 2026-12-10 | **Spike mode.** "Try whether X works": no spec, no gates, a branch marked not-for-merge, ending in a short write-up of what was learned that can seed a spec. Use is recorded. | The user rarely experiments because the structured flow discourages it, so the need is suppressed rather than absent. It is cheap, because it is mostly the absence of process. User agreed. |
| 2026-12-10 | **Name: `temper`.** In metalworking, tempering is the step after forging: it removes brittleness and keeps strength. Same ideas as forge, synthesised from several sources, minus the brittle controls. Commands read `/temper:setup`. A name-clash check is pending. | User decision. Distinct from forge, so both can be installed during a trial. |
| 2026-12-10 | **Packaging.** A new repo, not a forge major version. One source tree generates both the Claude Code and Codex plugins. | User decision. Replaces the "skills generator" trigger. |
| 2026-12-10 | **Reversible adoption.** Adopting a repo is one commit that only adds (spec index, glossary, ownership headers, security file) and never moves or rewrites. It reads `docs/forge/` in place (the docs location is a setting). Splits and "as built" sections come later as normal changes. Forge's in-flight plans finish under forge first. Backing out: revert the adoption commit and reinstall forge. Trial order: temper's own repo, then one low-stakes repo. Verify at build time that forge's lint tolerates the added headers. | User concern: "if I migrate and hate it, what then?" |
| 2026-12-10 | **temper's spec approved (gate 1)** at `docs/temper/specs/` (index plus 7 specs), after a cold spec review (16 findings, 13 fixed). User's calls, all taking the recommendation: PR conflicts are merged, never rebased or force-pushed; PR comments act only from the user or collaborators, and behaviour changes go through gear 2 approval; parallel lanes switch off automatically below 1.15× over 10 runs (a ruling, reversible); adopted forge specs are marked legacy and adoption lands as its own PR. Assumptions confirmed: stdlib Python; `docs/temper/` (or `docs/forge/` when adopted); 30-min dispatch timeout plus one retry; forge's constraints rules unchanged; dependency bumps without API change are gear 1; finding identity is location plus summary hash. | User approval. |
| 2026-12-10 | **User guide** for everyone: plain language first, a developer layer, and dated evidence pages. Written alongside the design. | User requirement |
| 2026-12-10 | **Tasks run serially; parallel workers are optional.** This supersedes the "Speed: parallel tasks in v1" decision above. Tasks run one at a time in the run checkout. `finish` replaces landing. The orchestrator may run up to 3 side-by-side workers only when it judges them clearly independent (no dependency, no overlapping Files, no shared file), recorded as a ruling. There is no speedup measurement and no lanes-off setting; success target S9 is dropped. | Lanes removed to keep the flow simpler; the speed gain was an estimate, never measured in a real run. Serial runs keep one checkout and one landing order. |
| 2026-12-12 | **One writer at a time; side-by-side building removed.** This supersedes the 2026-12-10 "Tasks run serially; parallel workers are optional" row. A run has one worker writing at a time. A worker that timed out or stalled is stopped first, and its edits are saved as a patch and cleared. Read-only work still runs in parallel. | Issue #23: the sandbox usually blocks side-by-side worktrees on Claude Code; the gains are small at a higher cost; and temper makes reviewed changes where every commit should work. |

## Security

- **Always:** one line in the final reviewer's prompt:
  > *"Before this change merges, review our code for ways it could be abused or fail unsafely: who could do something they shouldn't, what could leak, and what happens when it errors, races or is overloaded. For each issue, say why it matters and how to fix it."*
- **Triggered pass:** a separate fresh-context pass with the same prompt, plus the project's precedents and "compare against this codebase's existing security patterns; report only issues introduced by this change". It runs when the change matches the project's sensitive paths.
  - Default sensitive paths: auth and sessions, external input handlers, HTML and log output, secrets and crypto, payments, CI and agent-rules files, new dependencies.
  - Nothing is built around Claude Code's `/security-review`. A user who prefers it can run it themselves; the guide notes that it's precision-tuned and excludes rate limiting, DoS and theoretical races.
- **Dependency audit:** on package-file changes, run the ecosystem's own audit (`npm audit`, `pip-audit`, …).
- **Not built:**
  - a generic checklist skill (no better than a plain prompt);
  - a dedicated tool on every PR (about 100× the cost, no better recall);
  - build-time security reminders (+1.6 points of security, −8 points of correctness).
- **Project security file:** one file holds the sensitive paths (which trigger the pass and flag the PR) and precedents (which steer the pass).
  - **What updates it:** events only. A confirmed security fix becomes a precedent. A new trust boundary prompts the triggered pass to propose an amendment. A false alarm becomes an "intended" note.
  - **Constraints:** never updated on every PR; amended in place; linted; size-budgeted. Changes show in the PR's spec-changes section.
- **Triggers:**
  - Make the pass always-on if later scans find security bugs in changes the trigger didn't select.
  - Drop the triggered pass if 20–30 triggered runs find nothing the final reviewer missed.
  - Adjust the wording if refusals recur.

## Verify at build time

Done in task 2; the verified facts, with sources and dates, are in [harness#HA6](../temper/specs/harness.md). Items still marked "Unverified" there remain open.

## Supersedes in the audit

Decisions above that override an audit verdict or its reasoning:

- **B21 (serial by design)** and the parallel-tasks trigger: superseded by the parallel-tasks decision. The trigger fired because the user's stated goal is faster delivery of a single feature.
- **A6 and §3 condition 5 (security stops):** superseded by "security problems in older code are fixed, not stopped on".
- **A2 and §3 condition 4 (cap hit stops):** a cap hit now stops only before a task that depends on the blocked task.
- **N13's approval-class exception:** approval classes never stop. They are flagged at the PR.
- **H3 (design-digest approval):** superseded by the single gate.
- **§3, F6, J12 (rulings appended to the plan's log):** rulings live in the local run record and the PR's Decisions section. The PR body is now the only durable, shared record of rulings.

## Carried over from forge unchanged

These are kept from the audit with no design change and are placed at build time: A5 (the same acceptance command failing twice ends the task's loop; it becomes an open blocker), A16 (per-dispatch timeout), A19 and D1 (fail loud, with errors that name the fix), B4, B9, B15, B11 and B12 (verdict contract, one resumed validation retry, reviewer write discipline, `resolved` guard, finding identity owned by the script), B18 (in-run findings seeded to the final review), B20 (review diff includes untracked files), C5, C10, C12, C13 and C17 (spec-review mechanics), D6 (every changed spec section claimed by a task), D10, D11, D13, D15 and D16 (spec and plan hygiene), F1 (clean tree, checked in preflight), F4 and F8 (separate final-fix and doc-sync commits; the orchestrator never edits implementation files), G2, G4 and G5 (mirrored model tables, effort always explicit, `ultra` banned), H8 (optional visual companion), I3 to I7 (test-harness question, touched tests each cycle, lowest-level coverage, anti-patterns file, word budget), J1 to J8 (constraints memory: CLI-only edits, guard, format check, budgets, authoring tests, cap of 12, user approval, marker directory), J10 (kind and origin labels, issue audit), J11 (programs and phases as epics), N11 (approval classes read from the base branch, so a change can't edit its own approval classes).

## Recorded triggers (not built)

- Destructive-command guard: an irreversible action slips past stop item 1.
- One skills tree generated for both harnesses: the two copies drift.
- Per-control triggers from the audit: A3, A8, A9, B8, E3, G6, J6, and the TDD revisit triggers from decision 1.
- From the gap pass: cost ceiling per run; promoting recurring findings to constraints; performance checks; changes spanning several repos; user-facing docs and changelog.

## Open for step 3

- Success targets (preregistered, measured from run records against forge's audit figures).
- Rulings: PR body only, or also a short list in the committed plan.
- The guide's flow section, plus evidence pages for deferrals, parallel execution and spec ownership.
