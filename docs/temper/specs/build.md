# build

**Owns:** plan format, task loop, optional parallel workers, warm resume, commits and trailers. **Paths:** `scripts/temper_run.py`, `scripts/temper_plan.py`, `scripts/temper_brief.py`, `src/agents/worker*`.
**Links:** [flow](flow.md) (stop list FL7, rulings FL8), [review](review.md), [records](records.md), [harness](harness.md) (tiers, preflight), [index](index.md) (X1–X5).

## BU0. No test harness

If the project has no runnable tests, temper asks one question at gate 1 (or at go, for gear 1): set up a minimal test harness, or proceed with acceptance commands only (recorded). Carried over from forge (I3).

## BU1. Plan (gear 3)

1. One plan per shippable change, at `docs/temper/plans/<date>-<slug>.md`, committed. The plan is **intent**; what happened lives in the run record.
2. Each task has:
   - **Goal**;
   - **Spec:** the sections it delivers (`[spec#section]`), which its reviewer checks against;
   - **Files:** expected paths (informational, not enforced; used to judge whether tasks may run side by side, BU5);
   - **Tests:** behaviours to prove, with expected values from the spec (guidance, not contract items);
   - **Test changes** (optional): the existing tests the task expects to change, on two lines, `delete:` and `rewrite:`, each a list of entries, each entry in backticks and separated by commas (BU1.7). Leaving it out declares nothing;
   - **Acceptance:** commands in a fenced block, one per line, exit code 0 = pass. By default it includes the project's `test_command` (the full suite); with no `test_command` (BU0, acceptance commands only) there is no default and no Subset rule. A task may run a subset instead only when its **Subset:** line gives the reason (the suite is too slow, say); the subset then includes the test files that exercise the modules the task changes, not only the files it edits. The planner chooses them; plan review checks them in gear 3 (RV6) and the task reviewer in every gear (RV2);
   - **Tier:** trivial, standard or complex, with a one-line reason; standard is the default, complex needs a stated reason;
   - **Depends:** task numbers that must finish first; only real dependencies.
3. Plans carry contracts, not code. Decisions made while planning are listed at the end of the plan.
4. `temper_plan.py lint` checks: required fields, fenced acceptance, valid Depends (no cycles, no unknown tasks), every changed spec section claimed by at least one task, and the form of each Test changes entry. It warns on a pure chain with no stated reason, on a declared test that doesn't exist at the run's base (an earlier task may create it, so this is a warning, not a failure), and on a task whose Acceptance leaves out `test_command` with no **Subset:** reason.
5. Plan review ([review](review.md) RV6), then the build starts. No gate.
6. A plan amendment mid-run is committed and recorded as a ruling. An amendment may add entries to a task's Test changes (BU3.7), or add or widen a **Subset:**. Whatever route changed the pinned plan, each Test changes entry and each **Subset:** line that isn't in the plan as first pinned at `init` is listed by name in the PR's Needs your attention ([flow](flow.md) FL13); the comparison is with that first pin, not with the last amendment.
7. **Test changes entries.** An entry is `file::name` or, under `delete:` only, a bare `file` for a test file deleted whole.
   - `name` is a test as the tamper scan names it: a test function or method, a test class, or a JavaScript test title. An entry covers every test with that name in the file (two classes with a `test_basic` each are both covered by `file::test_basic`). A class entry covers the tests in the class. When the class is deleted whole under `delete:`, the entry also covers its set-up and helpers, and a bare `file` under `delete:` covers everything in the file; otherwise set-up and helpers stay shared test code (below). A renamed test is a `delete:` of its old name; the new name is a new test.
   - `rewrite:` lets the task change what a test asserts. It never allows a new skip, disable or focus marker, or a loosened threshold ([review](review.md) RV8).
   - In a file whose tests the scan can't name (languages other than Python, JavaScript and Go), a `file::name` entry covers the whole file. In a supported language, a test the scan can't name (a generated or table-driven test, say) is covered by any entry for its file.
   - Shared test code is the code in a test file, or a test-support file (helpers, `conftest.py`), that belongs to no single test: helpers, set-up, expected-data tables. It can't be declared: a changed or removed line in it is always flagged (RV8). Added lines are not: a new import, a new helper or a new test file raises no flag. When a task needs to change shared test code (deleting a helper only removed tests used, say), the flag is accepted with a `tamper-ack`, which the PR lists by name.
   - Gear 1 declares no Test changes ([flow](flow.md) FL2): `init` and `amend-plan` refuse a plan that has them while the run is gear 1. Escalating to gear 2 (a recorded `escalate`) lets `amend-plan` add them. Gear 2's one-task plan declares them for its one task; the task reviewer checks them (RV2), since gear 2 has no plan review.
   - A task with Test changes or a **Subset:** is always reviewed (RV2), whatever its tier: the trivial-tier skip (BU3.4) doesn't apply to it.

## BU2. Run start

1. Preflight ([harness](harness.md) HA5) starts the moment the user approves (gate 1, or gear 2's amendment) or says go (gear 1), so permission requests reach the user while they are present. Planning runs after it.
2. Resolve each tier to a model and effort for this harness; pin them for the run; record them ([harness](harness.md) HA3).
3. Create the live log ([records](records.md)).

## BU3. Task loop

For each task, in turn (BU5):
1. **Brief** (generated; carries forge's I4–I7 rules: run touched tests each cycle, cover at the lowest level that proves the behaviour, the project's anti-patterns file if present, a word budget): the goal; the delivered spec sections plus one hop of linked cross-cutting specs; Tests; Test changes; Acceptance; and standing rules:
   - don't hard-code to make tests pass; implement the general behaviour (anti-hard-coding paragraph);
   - don't edit or delete existing tests other than those in the task's Test changes, and never add a skip or loosen a threshold in one; if another existing test, or shared test code, needs to change, stop and report it (BU3.7);
   - a final-review fix worker's Test changes are every task's, combined; a gear 1 worker, including a gear 1 PR follow-up, has none; a gear 2 PR follow-up has its one-task plan's;
   - if the plan or spec looks wrong, stop and report it; don't invent a workaround.
2. **Worker:** a native subagent at the task's pinned model and effort. It writes code and tests and runs the touched tests. It never commits and never runs git or `gh`.
3. **Orchestrator checks:** run the acceptance commands on the run checkout's uncommitted tree; on a pass, commit the task (BU7), so a failing attempt is never committed; then run the tamper scan ([review](review.md) RV8) on the committed task. The task can only finish once its latest commit has a clean scan (the finish gate, BU6.2).
4. **Review:** a cold reviewer ([review](review.md) RV2). Trivial-tier tasks skip it, unless they have Test changes or a **Subset:** (BU1.7).
5. **Disposition:** the script decides ([review](review.md) RV4).
6. **Fix:** the worker is **resumed** with the fix list; the orchestrator commits the fix; the reviewer is **resumed** and checks only the new changes. At most 2 review rounds per task.
7. **Worker reports the plan or spec is wrong:** temper amends (plan: a ruling; spec: shown in Spec changes) and resumes, unless the fix is a real fork (stop). A report that an undeclared test needs to change is handled the same way: the orchestrator either adds it to the task's Test changes by a plan amendment (listed in the PR, BU1.6) or has the worker leave the test as it is. A report that shared test code needs to change is allowed when the task needs it: the worker makes the change and the orchestrator accepts the flag with a `tamper-ack` (BU1.7).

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

1. A task finishes when its review has no open real defect (or it skips review: trivial tier with no Test changes and no **Subset:**, BU1.7) and the run checkout is clean.
2. **Finish gate:** `temper_run.py finish` refuses a task unless its latest commit has a clean tamper scan, or its flags were accepted with a `tamper-ack` ruling ([review](review.md) RV8). Acceptance is checked earlier, at commit: with the accept gate (on by default from the CLI), a task commit needs a passing acceptance run on exactly the tree being committed (BU3.3). With the review gate (also on by default from the CLI), `finish` also refuses a task that needs review (BU6.1) unless its last recorded review covered the current HEAD with no open real defect; a commit after that review needs a new review first.
3. There is no landing step: tasks commit straight onto the run branch, so the commits that were reviewed are the branch's commits.

## BU7. Commits

1. One commit per task (`<type>: <task goal> (task N)`), plus separate commits for fix rounds, tamper fixes, final-review fixes and doc-sync.
2. Every commit carries trailers `Temper-Run: <run id>` and `Temper-Task: <n|final|docs>`. A later commit that fixes a temper run's code carries `Fixes-Run: <run id>`.
3. The orchestrator never edits implementation files itself; changes come from workers.
4. The orchestrator stages explicit paths, never `git add -A`.
5. The working tree must be clean at run start and after every commit (preflight checks it).

## BU8. Warm resume

1. A run that stops, crashes, or hits a quota resumes from the live log.
2. Finished tasks are never redone. The current task resumes its worker or reviewer session if the harness still has it; otherwise a fresh agent gets the record of the task so far (brief, diff, findings, rulings).
3. Uncommitted edits left by a crashed worker are saved as a patch under the run record, recorded, and discarded from the tree, so preflight's clean-tree check passes; the task restarts or resumes from its last commit.
4. A task left unfinished resumes in the run checkout from its last commit; its commits stay on the run branch. Side-by-side worktrees (BU5) are not resumed: the orchestrator removes any left over, records a ruling naming the tasks whose work was discarded, and those tasks are built again in the run checkout.
5. The resume type (warm or cold) and what it resumed from are recorded.
6. Run state written by a temper that built tasks in separate lane worktrees is read as finished only where its work is already on the run branch (a landed task, or a lane whose branch is an ancestor of the run HEAD). Anything else is refused, with the fix: finish that run with the older temper, or end it and start a new run.
