# build

**Owns:** plan format, task loop, parallel lanes, landing, warm resume, commits and trailers. **Paths:** `scripts/temper_run.py`, `scripts/temper_plan.py`, `scripts/temper_brief.py`, `src/agents/worker*`.
**Links:** [flow](flow.md) (stop list FL7, rulings FL8), [review](review.md), [records](records.md), [harness](harness.md) (tiers, preflight), [index](index.md) (X1–X5).

## BU0. No test harness

If the project has no runnable tests, temper asks one question at gate 1 (or at go, for gear 1): set up a minimal test harness, or proceed with acceptance commands only (recorded). Carried over from forge (I3).

## BU1. Plan (gear 3)

1. One plan per shippable change, at `docs/temper/plans/<date>-<slug>.md`, committed. The plan is **intent**; what happened lives in the run record.
2. Each task has:
   - **Goal**;
   - **Spec:** the sections it delivers (`[spec#section]`), which its reviewer checks against;
   - **Files:** expected paths (informational; used for scheduling, not enforced);
   - **Tests:** behaviours to prove, with expected values from the spec (guidance, not contract items);
   - **Acceptance:** commands in a fenced block, one per line, exit code 0 = pass;
   - **Tier:** trivial, standard or complex, with a one-line reason; standard is the default, complex needs a stated reason;
   - **Depends:** task numbers that must land first; only real dependencies.
3. Plans carry contracts, not code. Decisions made while planning are listed at the end of the plan.
4. `temper_plan.py lint` checks: required fields, fenced acceptance, valid Depends (no cycles, no unknown tasks), every changed spec section claimed by at least one task, and warns on a pure chain with no stated reason.
5. Plan review ([review](review.md) RV6), then the build starts. No gate.
6. A plan amendment mid-run is committed and recorded as a ruling.

## BU2. Run start

1. Preflight ([harness](harness.md) HA5) starts the moment the user approves (gate 1, or gear 2's amendment) or says go (gear 1), so permission requests reach the user while they are present. Planning runs after it.
2. Resolve each tier to a model and effort for this harness; pin them for the run; record them ([harness](harness.md) HA3).
3. Create the live log ([records](records.md)).

## BU3. Task loop

For each task, when it is scheduled (BU5):
1. **Brief** (generated; carries forge's I4–I7 rules: run touched tests each cycle, cover at the lowest level that proves the behaviour, the project's anti-patterns file if present, a word budget): the goal; the delivered spec sections plus one hop of linked cross-cutting specs; Tests; Acceptance; and standing rules:
   - don't hard-code to make tests pass; implement the general behaviour (anti-hard-coding paragraph);
   - don't edit or delete existing tests, unless the task's spec sections change the behaviour they check;
   - if the plan or spec looks wrong, stop and report it; don't invent a workaround.
2. **Worker:** a native subagent at the task's pinned model and effort. It writes code and tests and runs the touched tests. It never commits and never runs git or `gh`.
3. **Orchestrator checks:** run the acceptance commands on the lane's uncommitted tree; on a pass, commit the task (BU7), so a failing attempt is never committed; then run the tamper scan ([review](review.md) RV8) on the committed task. Landing waits for it (the land gate, BU6.5).
4. **Review:** a cold reviewer ([review](review.md) RV2). Trivial-tier tasks skip it.
5. **Disposition:** the script decides ([review](review.md) RV4).
6. **Fix:** the worker is **resumed** with the fix list; the orchestrator commits the fix; the reviewer is **resumed** and checks only the new changes. At most 2 review rounds per task.
7. **Worker reports the plan or spec is wrong:** temper amends (plan: a ruling; spec: shown in Spec changes) and resumes, unless the fix is a real fork (stop).

## BU4. Limits

1. **Review cap:** a real defect still open after 2 rounds makes the task an **open blocker**.
2. **Non-converging acceptance:** the same acceptance command failing twice with the same failure ends the task's loop; open blocker.
3. **Open blocker:** tasks that don't depend on it continue; the run stops (FL7.3) only when the next task to start depends on it. Open blockers at the end go to the PR's Needs your attention.
4. **Per-dispatch timeout** (default 30 min, configurable). A timed-out or stalled worker gets one fresh retry; a second failure is an open blocker. Stalls are recorded.
5. **Reviewer can't start** (no agent available or every attempt fails): stop (FL7.3). "Unavailable" is never recorded as a pass.

## BU5. Parallel lanes

1. Up to **3** lanes at once (configurable; 1 means serial).
2. A task may start when: all its Depends have landed; its Files don't overlap any running lane's Files; and it touches no **hotspot** (lockfiles, migrations, generated files such as `dist/**`, files listed as hotspots in config). Otherwise it waits. A task that touches a hotspot starts only when no other lane is running, and no other task starts until it lands.
3. Each lane is a git worktree created by the orchestrator from the run branch's current tip (never the harness's own worktree default). Its review base is that start commit.
4. Worktrees unavailable (preflight): serial, noted in the run summary.
5. Read-only work (gap-finder, scouts, final reviewers, security pass) runs in parallel freely.

## BU6. Landing

1. Only the orchestrator lands, one lane at a time, in plan order among finished lanes, as a commit on the run branch tip. History stays linear.
2. Before landing, files actually changed are checked against running lanes; an overlap missed at scheduling makes the later lane wait and re-base.
3. After landing, the landed diff's patch-id is compared with the reviewed diff's. If they differ (the base moved and changed the result), acceptance re-runs and the changed hunks get a re-review.
4. Speedup per run = sum of lane durations ÷ wall time of the build phase; recorded. If the median over a repo's last 10 gear-3 runs stays below 1.15×, temper sets `lanes: 1` for that repo automatically, records it as a ruling, and says so in the next PR; the user can turn lanes back on.
5. **Land gate:** a lane lands only when its HEAD has a clean tamper scan, or its flags were accepted with a `tamper-ack` ruling ([review](review.md) RV8). Acceptance is checked earlier, at commit: with the accept gate (on by default from the CLI), a task commit needs a passing acceptance run on exactly the tree being committed (BU3.3).

## BU7. Commits

1. One commit per task (`<type>: <task goal> (task N)`), plus separate commits for fix rounds, tamper fixes, final-review fixes and doc-sync.
2. Every commit carries trailers `Temper-Run: <run id>` and `Temper-Task: <n|final|docs>`. A later commit that fixes a temper run's code carries `Fixes-Run: <run id>`.
3. The orchestrator never edits implementation files itself; changes come from workers.
4. The orchestrator stages explicit paths, never `git add -A`.
5. The working tree must be clean at run start and after every commit (preflight checks it).

## BU8. Warm resume

1. A run that stops, crashes, or hits a quota resumes from the live log.
2. Landed tasks are never redone. The current task resumes its worker or reviewer session if the harness still has it; otherwise a fresh agent gets the record of the task so far (brief, diff, findings, rulings).
3. Uncommitted edits left by a crashed worker are saved as a patch under the run record, recorded, and discarded from the tree, so preflight's clean-tree check passes; the task restarts or resumes from its last commit.
4. Lane commits that were made but not landed are landed through BU6 if still valid against the plan; otherwise the task is re-planned. Lanes held by a redirect (FL9.2) follow the same rule after the amendment.
5. The resume type (warm or cold) and what it resumed from are recorded.
