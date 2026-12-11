# flow

**Owns:** intake, gears, design stage, gates, stop list, rulings, alerts, redirects, spike, bug path, PR follow-up, issues, PR body. **Paths:** `src/skills/**`, `!src/skills/setup/**`, `!src/skills/export/**`, `src/agents/gap-finder*`, `scripts/temper_pr.py`.
**Links:** [build](build.md), [review](review.md), [docs-model](docs-model.md), [records](records.md), [harness](harness.md), [index](index.md) (X1–X5).

## FL1. Intake

1. Input is free text, an issue reference (`#123`), or a PR reference with "address comments" / "CI failed". An issue's body and comments become the request; the PR closes it with `Closes #N`.
2. temper classifies the request as **feature**, **bug**, **follow-up** (on an open PR) or **spike**, and states the class in one line.
3. **Gears** (feature and bug):
   - Gear 1: no specified behaviour changes (typo, setting, rename, docs, copy, dependency bump without API change).
   - Gear 2: behaviour changes inside a system that has an owning spec, or code with no spec (FL3).
   - Gear 3: a new system or architecture (new dependency, data store, integration or trust boundary), no plausible owning area, or a design that doesn't fit in a paragraph.
4. temper states the gear and a one-line reason and proceeds unless the user redirects. Gears only escalate during a run. Gear and escalations are recorded.
5. Every run gets its own branch and worktree from the current default-branch tip, except PR follow-ups (FL11), which are new runs on the PR's branch.

## FL2. Gear 1

1. One task: build, then an independent reviewer ([review](review.md) RV2). Docs, copy and config changes skip the reviewer, unless they touch a sensitive path or a dependency manifest ([docs-model](docs-model.md) DM8).
   - Acceptance: the touched tests plus the full suite (no plan, so no written acceptance commands).
   - Then the final-review checks that apply: security pass when triggered, dependency audit, tamper scan, full suite ([review](review.md) RV7 items 2, 4, 5, 6).
   - Preflight runs when the user says go.
2. No spec change. If the work turns out to change specified behaviour, it escalates to gear 2.
3. Ends in a PR (FL13).

## FL3. Gear 2

1. temper drafts a **spec amendment**: the changed requirements in the owning spec(s), found by ownership ([docs-model](docs-model.md) DM3).
2. **Code with no owning spec:** temper first writes an **as built** section for only the touched area, from code and tests, marked descriptive ([docs-model](docs-model.md) DM2.5). The user approves the amendment, not the as-built text.
3. The amendment gets a spec review ([review](review.md) RV5). No gap-finder.
4. **Gate:** the user approves the amendment (FL6).
5. One task; its brief is generated from the amendment. No plan file. Same task loop and final review as gear 3.

## FL4. Gear 3 design

1. **Explore:** read the request, owning specs, and relevant code; keep a files-read list (recorded).
2. **Gap-finder:** a separate fresh agent gets the request, the owning specs and the files-read list, and returns what is missing or ambiguous. Runs in parallel with code scouting.
3. **Resolve:** the main agent answers every gap it can by looking it up. Remaining gaps that are real forks become questions.
4. **Scope check:** if the request is several shippable pieces, propose a program with phases (epic issue plus sub-issues); the user confirms; then design the first phase.
5. **Visual companion** (optional): when a choice is visual, temper may show mockups or diagrams to support the questions.
6. **Questions:** one round, numbered, each with a recommended answer, in outcome terms (what the user would see), never implementation terms. "Grill me" switches to interviewing until every branch is resolved, still one round at a time with recommendations.
7. **Playback:** a short statement: *decided* (by the user), *assuming* (by temper). It doesn't wait; the user may correct it.
8. **Write the spec(s)**, then lint ([docs-model](docs-model.md) DM4) and spec review ([review](review.md) RV5).
9. Questions asked, recommendations taken and assumptions corrected are recorded.

## FL5. Bug path (any gear)

1. The first step is a **reproduction**: a test or script that shows the bug and fails. It becomes the task's acceptance check.
2. If it can't be reproduced, temper says why and uses the best substitute (a log check, a manual step on the PR's unverified list). Never silently skipped.
3. A bug that is really a spec gap (the spec never decided the behaviour) becomes a gear 2 amendment.

## FL6. Gate 1

1. The user sees: the reviewed spec or amendment, the "user's call" findings from spec review, and the issue reconciliation (issues this work addresses, makes obsolete, or discovers).
2. One-line offer: "want this explained in plain terms?" (setting `explain: ask | always | never`, default `ask`).
3. Approval starts the build. Redirection returns to FL4 or FL3.

## FL7. Stop list (after gate 1)

The run waits on the user only when:
1. an action is irreversible, or reaches outside the run's own branch, worktrees, PR and filed issues;
2. a real fork comes up (glossary);
3. a limit is hit: no independent reviewer can start, or every task left depends on an open blocker ([build](build.md) BU4);
4. the environment is broken and temper can't fix it; the stop names the exact command.

Each stop states the condition, the options, a recommended answer, and what happens meanwhile. Wait time and the answer are recorded.

## FL8. Rulings and alerts

1. Everything else that needs a decision is a **ruling**: `what — why — cost if wrong`, recorded and listed in the PR's Decisions section.
2. **Alert:** something urgent only a human can act on (rotate a credential, check for past exploitation, tell users) is sent immediately; the run continues; the item leads the PR.
3. Security problems are fixed, not stopped on ([review](review.md) RV4). A fix that changes behaviour users rely on is a real fork.

## FL9. Redirects mid-run

temper classifies what the user said, and states the classification:
1. **Clarification** that fits the spec: a ruling; work continues.
2. **Spec change:** no new task starts; the current task finishes its loop; side-by-side workers are stopped and their work not yet brought in is discarded, recorded as a ruling naming the tasks; the amendment goes to the user for approval; affected tasks are re-planned; committed work that conflicts is fixed by new tasks, never by rewriting history.
3. **Stop:** the branch is kept, the reason recorded, and the run is resumable.

## FL10. Spike

No spec, no gates, no reviewer. A branch named `spike/<slug>`, marked not for merge (no PR). Ends with a short write-up (what was tried, what was learned, what a spec would need), offered as input to a later request. Use is recorded.

## FL11. PR follow-up

1. PR review comments and CI failures are input. Each follow-up is a new run (new run id) on the PR's branch, at gear 1 or 2, with the same task loop; the PR body is updated.
2. Only comments from the user or the repo's collaborators (checked through `gh`) are acted on. Others are listed in the PR handoff and ignored, because on a public repo anyone can comment.
3. A comment that changes behaviour is a gear 2 amendment and needs the user's approval (FL3.4); it shows in Spec changes.
4. Merge conflicts: the orchestrator **merges** the default branch into the PR branch (never rebases or force-pushes a pushed branch); resolved hunks are re-reviewed ([review](review.md) RV2), and the final review's full suite covers the merged result. Once that merge review is disposed with no open real defect, the run's base moves to the merge commit (a ruling), but only when the merge was made before any task work and changed nothing beyond a clean auto-merge outside the reviewed files; from then on final review and the tamper scan cover the run's work since the merge.

## FL12. Issues

1. GitHub only. Issues are filed only for: real defects in older code outside the plan's area ([review](review.md) RV4), human-only actions, and "discovered" scope the user accepted at gate 1.
2. Every filed issue carries a kind label (feature, defect, debt, risk), an origin label (human, agent), and `needs-human` or `agent-ready`.
3. If `gh` is unavailable, issues are staged in the run record and listed in the PR handoff with the command to file them. Never lost.
4. Programs and phases are an epic issue with sub-issues (optional).

## FL13. PR (gate 2)

The orchestrator pushes and opens the PR; it never merges (X3). The "explain in plain terms?" offer applies here too (FL6.2). Body, in order:
1. **What changed, and how to try it,** in plain terms.
2. **Needs your attention:** blockers; alerts; security fixes outside the plan; approval-class and sensitive-path flags; the unverified checklist. When empty, it says "Nothing needs your attention."
3. **Decisions** (rulings).
4. **Spec changes** since approval.
5. **Advisory findings** (collapsed).
6. **Deferred work:** issues filed or staged.
7. **Run summary:** gear, tiers and resolved models, wall and machine time, tokens, stops, and the local run-record path.

If the push or PR creation can't be done, the run ends with the branch committed locally and the exact commands to push and open the PR, with the body saved to a file.

## FL14. Visual checks (on request only)

temper never runs visual UAT by default. When the user asks ("do a visual review"), it renders the pages or screens at real sizes, reports problems as findings, and, if the user authorises it, fixes them through the normal task loop. Browser tools are probed only when this is enabled.
