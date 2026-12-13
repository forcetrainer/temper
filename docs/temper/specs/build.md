# build

**Owns:** plan format, task loop, optional parallel workers, warm resume, commits and trailers. **Paths:** `scripts/temper_run.py`, `scripts/temper_plan.py`, `scripts/temper_brief.py`, `src/agents/worker*`.
**Links:** [flow](flow.md) (stop list FL7, rulings FL8), [review](review.md), [records](records.md), [harness](harness.md) (tiers, preflight), [index](index.md) (X1–X5).

## BU0. No test harness

If the project has no runnable tests, temper asks one question at gate 1 (or at go, for gear 1): set up a minimal test harness, or proceed with acceptance commands only (recorded). Carried over from forge (I3).

## BU1. Plan (gear 3)

1. One plan per shippable change, at `docs/temper/plans/<date>-<slug>.md`, committed. The plan is **intent**; what happened lives in the run record.
2. Each task has:
   - **Goal**;
   - **Spec:** the sections it delivers (`[spec#section]`), which its reviewer checks against, including the section that holds the finish line ([docs-model](docs-model.md) DM2.6);
   - **Files:** expected paths (informational, not enforced; used to judge whether tasks may run side by side, BU5);
   - **Tests:** behaviours to prove, with expected values from the spec (guidance, not contract items);
   - **Acceptance:** commands in a fenced block, one per line, exit code 0 = pass;
   - **Tier:** trivial, standard or complex, with a one-line reason; standard is the default, complex needs a stated reason;
   - **Depends:** task numbers that must finish first; only real dependencies.
3. Plans carry contracts, not code. Decisions made while planning are listed at the end of the plan.
4. `temper_plan.py lint` checks: required fields, fenced acceptance, valid Depends (no cycles, no unknown tasks), every changed spec section claimed by at least one task, and warns on a pure chain with no stated reason.
5. Plan review ([review](review.md) RV6), then the build starts. No gate.
6. A plan amendment mid-run is committed and recorded as a ruling.

## BU2. Run start

1. Preflight ([harness](harness.md) HA5) starts the moment the user approves (gate 1, or gear 2's amendment) or says go (gear 1), so permission requests reach the user while they are present. Planning runs after it.
2. Resolve each tier to a model and effort for this harness; pin them for the run; record them ([harness](harness.md) HA3).
3. Create the live log ([records](records.md)).

## BU3. Task loop

For each task, in turn (BU5):
1. **Brief** (generated; carries forge's I4–I7 rules: run touched tests each cycle, cover at the lowest level that proves the behaviour, the project's anti-patterns file if present, a word budget): the goal; the delivered spec sections plus one hop of linked cross-cutting specs; Tests; Acceptance; and standing rules:
   - don't hard-code to make tests pass; implement the general behaviour (anti-hard-coding paragraph);
   - don't edit or delete existing tests, unless the task's spec sections change the behaviour they check;
   - if the plan or spec looks wrong, stop and report it; don't invent a workaround.
2. **Worker:** a native subagent at the task's pinned model and effort. It writes code and tests and runs the touched tests. It never commits and never runs git or `gh`.
3. **Orchestrator checks:** run the acceptance commands on the run checkout's uncommitted tree; on a pass, commit the task (BU7), so a failing attempt is never committed; then run the tamper scan ([review](review.md) RV8) on the committed task. The task can only finish once its latest commit has a clean scan (the finish gate, BU6.2).
4. **Review:** a cold reviewer ([review](review.md) RV2). Trivial-tier tasks skip it.
5. **Disposition:** the script decides ([review](review.md) RV4).
6. **Fix:** the worker is **resumed** with the fix list; the orchestrator commits the fix; the reviewer is **resumed** and checks only the new changes. At most 2 review rounds per task.
7. **Worker reports the plan or spec is wrong:** temper amends (plan: a ruling; spec: shown in Spec changes) and resumes, unless the fix is a real fork (stop).

## BU4. Limits

1. **Review cap:** a real defect still open after 2 rounds makes the task an **open blocker**.
2. **Non-converging acceptance:** the same acceptance command failing twice with the same failure ends the task's loop; open blocker.
3. **Open blocker:** tasks that don't depend on it continue; the run stops (FL7.3) only when every task left depends on an open blocker. Open blockers at the end go to the PR's Needs your attention.
4. **Per-dispatch timeout** (default 30 min, configurable). A timed-out or stalled worker gets one fresh retry; a second failure is an open blocker. Stalls are recorded.
5. **Reviewer can't start** (no agent available or every attempt fails): stop (FL7.3). "Unavailable" is never recorded as a pass.

## BU5. Parallel workers (optional)

1. Tasks run one at a time by default, in the run checkout. `temper_run.py next` names the next task: the first in plan order whose Depends are finished, skipping tasks behind an open blocker; when only those remain, it returns a stop (BU4.3).
2. The orchestrator may have up to 3 workers building at once, counting the one in the run checkout, when it judges that it helps, and only when all of these hold: the tasks don't depend on each other; their Files don't overlap; none touches a shared file (lockfiles, migrations, generated files such as `dist/**`). When in doubt, serial.
3. Each side-by-side worker builds in its own git worktree, which the orchestrator creates detached from the run branch's current tip (never the harness's own worktree default) and removes afterwards. Two workers never share a checkout.
4. Workers never commit, so a side-by-side result is a set of uncommitted changes. When its task's turn comes, in plan order, the orchestrator applies those changes to the run checkout, and the task goes through the normal loop from BU3.3 on the combined tree: acceptance, commit (with its trailers, BU7), tamper scan, review. Once its changes are applied, the side-by-side worktree is removed, and all later work on that task (acceptance fixes, review fixes) happens in the run checkout. Changes that don't apply cleanly are rolled back first, so the run checkout is clean, and are then rebuilt or resolved by a worker in the run checkout (the same worker resumed, or a fresh one with the task's brief), going through the same loop.
5. This is the orchestrator's judgement, written in prose: no script schedules, tracks or measures side-by-side work. Each use is recorded as a ruling (which tasks, and why they were judged independent), so it shows in the PR's Decisions. No preflight probe checks for side-by-side worktrees ([harness](harness.md) HA5): when one can't be made, or its worker reports it can't write there, that task's side-by-side work is discarded, the worktree removed if it was made, and the task runs in the run checkout in its turn, recorded as a ruling.
6. Read-only work (gap-finder, scouts, final reviewers, security pass) runs in parallel freely.

## BU6. Finishing a task

1. A task finishes when its review has no open real defect (or its tier skips review) and the run checkout is clean.
2. **Finish gate:** `temper_run.py finish` refuses a task unless its latest commit has a clean tamper scan, or its flags were accepted with a `tamper-ack` ruling ([review](review.md) RV8). Acceptance is checked earlier, at commit: with the accept gate (on by default from the CLI), a task commit needs a passing acceptance run on exactly the tree being committed (BU3.3). With the review gate (also on by default from the CLI), `finish` also refuses a task whose tier needs review unless its last recorded review covered the current HEAD with no open real defect; a commit after that review needs a new review first. The open count comes from the disposition the script recorded for that HEAD ([review](review.md) RV4), never from the orchestrator: recording a review is refused when no verdict has been disposed for the current HEAD, or when that disposition already backs an earlier round. A real fork counts as open until a later review finds it fixed, or the user keeps the behaviour and the task is blocked, naming it.
3. **Agent runs are recorded:** `finish` also refuses a task with no recorded `dispatch` of a builder that reported, or, when its tier needs review, none of a reviewer. The refusal names the event to record.
4. There is no landing step: tasks commit straight onto the run branch, so the commits that were reviewed are the branch's commits.

**Must do:**
- no task finishes on a review whose verdict was invalid, missing, or for an earlier commit, or with a fix from that verdict still open;
- no final-review fix is committed unless the full suite (BU7.6) passed on exactly that tree, or the user chose to commit it with the failing suite as a blocker on the PR;
- no task finishes with its builder or reviewer missing from the record.

**May miss:**
- wrong durations or token counts in a recorded dispatch;
- unrecorded fix rounds, spec and plan reviews, and final reviews;
- the suite result reported at final review for a commit that isn't a fix.

## BU7. Commits

1. One commit per task (`<type>: <task goal> (task N)`), plus separate commits for fix rounds, tamper fixes, final-review fixes and doc-sync.
2. Every commit carries trailers `Temper-Run: <run id>` and `Temper-Task: <n|final|docs>`. A later commit that fixes a temper run's code carries `Fixes-Run: <run id>`.
3. The orchestrator never edits implementation files itself; changes come from workers.
4. The orchestrator stages explicit paths, never `git add -A`.
5. The working tree must be clean at run start and after every commit (preflight checks it).
6. **A final-review fix is committed only after the full suite passes on exactly the tree being committed.** `temper_run.py accept <run> final` runs the project's test command as the approved base sets it, or, when it sets none, every task's acceptance commands. It doesn't run the configured CI entries, which may be file paths; final review covers those ([review](review.md) RV7). The result is recorded like a task's. When the same command fails twice with the same failure, the script says so and the run stops for the user ([flow](flow.md) FL7.3), who chooses: **commit it anyway** (allowed only on a tree whose last suite run failed, with the user's decision recorded; the failing suite becomes a blocker on the PR), or **drop it** (the uncommitted fix is discarded and its finding stays open). temper recommends committing when the suite already failed without the fix. Spikes (no gates) and doc-sync commits (docs only) need no such run.

## BU8. Warm resume

1. A run that stops, crashes, or hits a quota resumes from the live log.
2. Finished tasks are never redone. The current task resumes its worker or reviewer session if the harness still has it; otherwise a fresh agent gets the record of the task so far (brief, diff, findings, rulings).
3. Uncommitted edits left by a crashed worker are saved as a patch under the run record, recorded, and discarded from the tree, so preflight's clean-tree check passes; the task restarts or resumes from its last commit.
4. A task left unfinished resumes in the run checkout from its last commit; its commits stay on the run branch. Side-by-side worktrees (BU5) are not resumed: the orchestrator removes any left over, records a ruling naming the tasks whose work was discarded, and those tasks are built again in the run checkout.
5. The resume type (warm or cold) and what it resumed from are recorded.
6. Run state written by a temper that built tasks in separate lane worktrees is read as finished only where its work is already on the run branch (a landed task, or a lane whose branch is an ancestor of the run HEAD). Anything else is refused, with the fix: finish that run with the older temper, or end it and start a new run.
