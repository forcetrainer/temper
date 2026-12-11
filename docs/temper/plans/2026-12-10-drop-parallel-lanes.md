# Plan: drop parallel lanes

**Spec:** the amendment in commit `3e5367d` (approved at gate 1, 2026-12-10): [build#BU5], [build#BU6], [build#BU8] and the linked edits. **Goal:** tasks run one at a time in the run checkout; side-by-side workers become prose limits; the lane machinery (scheduler, landing, patch-id checks, lane salvage, hold/release, speedup and the lanes-off rule) is removed. The acceptance gate stays.

Removal only: no task adds machinery beyond the `finish` gate and its event, which replace landing. Every task regenerates `dist/` with `python3 build/generate.py`. Each task's acceptance runs only the test files it touches plus `generate.py --check`; workers run only those too (brief rule I4). The full suite runs once, at final review (amended after task 1: the full suite takes about 4 minutes and was being run several times per task). Tests of removed behaviour are deleted, not replaced (user's decision at gate 1); tests that used `land` or `lanes=` only as a step to reach other behaviour are changed to the new step, with their assertions unchanged. Each deleted or edited test is flagged by the tamper scan and acknowledged with a ruling citing this spec change.

---

## Task 1: Every task runs in the run checkout

- **Goal:** remove lane worktrees and the scheduler. `start` never creates a worktree; `init` drops `--lanes`, `--hotspot` and `--no-worktrees`; `next` names the first task in plan order whose Depends are finished, skipping tasks behind an open blocker, and returns a stop when only those remain. `temper_plan.py` loses `schedule`, the hotspot helpers, `DEFAULT_HOTSPOTS` and its `next` command. `temper.toml`'s `hotspots` key is no longer read. Preflight's worktree message says side-by-side workers are unavailable instead of "lanes run serially". Landing still exists after this task (serial landing is a no-op); task 2 removes it.
- **Spec:** [build#BU1], [build#BU3], [build#BU4], [build#BU5], [flow#FL7], [harness#HA1], [harness#HA5], [index#X5]
- **Files:** `scripts/temper_run.py`, `scripts/temper_plan.py`, `scripts/temper_preflight.py`, `tests/test_run.py`, `tests/test_plan.py`, `tests/test_brief.py`, `tests/test_preflight.py`, `dist/**`
- **Tests:**
  - plan with tasks 1, 2 (depends on 1), 3: `next` names 1; after 1 finishes, 2.
  - task 1 blocked, task 2 depends on it, task 3 independent: `next` names 3; after 3 finishes, `next` returns a stop naming task 2 (BU4.3, BU5.1).
  - `start` returns the run checkout as its path and creates no worktree (`git worktree list` unchanged).
  - deleted: tests of parallel landing order, overlap waiting, hotspots, worktree fallback, lane-branch collision, the scheduler.
- **Acceptance:**
  ```
  python3 -m unittest discover -s tests
  python3 -c "import sys; sys.path.insert(0,'scripts'); import temper_plan; assert not hasattr(temper_plan, 'schedule')"
  ```
- **Tier:** standard (removal with a small `next` rewrite; clear test path)
- **Depends:** none

## Task 2: Finishing replaces landing

- **Goal:** `finish` is a task's last step: it refuses unless the run checkout is clean, the task has commits, and (with the tamper gate on) the latest commit has a clean tamper scan or a `tamper-ack`; it records a `finish` event. Remove `land` and its helpers, patch-ids, the reopened and replan states, `hold` and `release`, attempt-branch retiring and orphan-lane sweeping. Resume keeps saving and clearing uncommitted edits in the run checkout and aborting a half-done merge or cherry-pick; finished tasks stay finished; an unfinished task resumes from its last commit. The event schema gains `finish` (task) and loses `land`; the compact record's task line says whether it finished; the shared fixture `tests/fixtures/live-8task.jsonl` swaps its `land` events for `finish`. The skill prompts stop naming `land`, `hold` and `release` (the redirect becomes prose; the orchestrator records `redirect` itself), because `test_prompts` checks every named subcommand exists; task 4 does the rest of the prose.
- **Spec:** [build#BU6], [build#BU8], [flow#FL9], [review#RV2], [review#RV7], [review#RV8], [records#RC4], [records#RC5]
- **Files:** `scripts/temper_run.py`, `scripts/temper_record.py`, `schemas/event.json`, `scripts/temper_pr.py`, `src/skills/temper/SKILL.md`, `src/skills/temper/build.md`, `tests/test_run.py`, `tests/test_record.py`, `tests/test_record_append.py`, `tests/test_record_compact.py`, `tests/test_pr.py`, `tests/test_e2e.py`, `tests/test_brief.py`, `tests/test_prompts.py`, `tests/test_audit.py`, `tests/fixtures/**`, `dist/**`
- **Tests:**
  - `finish` on a task whose last commit has an open tamper flag refuses, naming `tamper` and `tamper-ack`; after `tamper-ack` it succeeds.
  - `finish` on a task with commits after its last scan refuses and names the scan command.
  - `finish` records `{"ev": "finish", "task": n}`; a `land` event is rejected by `append`.
  - resume after a crash with uncommitted edits saves them as a patch, clears the tree, keeps finished tasks finished, and resumes the running task.
  - deleted: tests of landing, patch-id reopen, rebase conflicts, hold/release (including the redirect event `hold` emitted), orphan lanes, attempt branches, relanding on resume.
  - the generated prompts name no `land`, `hold <run>` or `release <run>` command.
- **Acceptance:**
  ```
  python3 -m unittest tests.test_run tests.test_record tests.test_record_append tests.test_record_compact tests.test_pr tests.test_e2e tests.test_brief tests.test_prompts tests.test_audit
  python3 build/generate.py --check
  python3 scripts/temper_run.py land x 2>&1 | grep -q "invalid choice"
  ```
- **Tier:** complex (resume and crash semantics; the finish gate replaces an enforcement point)
- **Depends:** 1

## Task 3: No speedup measurement

- **Goal:** remove the speedup measurement and the automatic lanes-off rule: `speedup`, `actual_lanes`, the speedup history, `.temper/lanes.json` and the `lanes-on` and `lanes-announced` commands in `temper_run.py`; `lanes` in the `plan` event and `speedup` in `run.end`; the lanes-off announcement, its `after` commands and the "Lanes …; parallel speedup …" run-summary line in `temper_pr.py`; the `lanes` and `speedup` header fields in `temper_record.py` (compact, show, export); success target S9 in `temper_audit.py`.
- **Spec:** [build#BU5], [flow#FL13], [records#RC2], [records#RC4], [records#RC5]
- **Files:** `scripts/temper_run.py`, `scripts/temper_pr.py`, `scripts/temper_record.py`, `scripts/temper_audit.py`, `schemas/event.json`, `tests/test_run.py`, `tests/test_pr.py`, `tests/test_record.py`, `tests/test_record_append.py`, `tests/test_record_compact.py`, `tests/test_audit.py`, `tests/fixtures/**`, `dist/**`
- **Tests:**
  - the rendered PR run summary has no "speedup" or "Lanes" text, and no `after` commands.
  - `run.end` with a `speedup` field and `plan` with a `lanes` field are rejected by `append`.
  - the audit report has no S9 line.
  - deleted: speedup, lanes-off rule, announcement and lanes-on tests.
- **Acceptance:**
  ```
  python3 -m unittest tests.test_run tests.test_pr tests.test_record tests.test_record_append tests.test_record_compact tests.test_audit
  python3 build/generate.py --check
  python3 scripts/temper_run.py lanes-on 2>&1 | grep -q "invalid choice"
  ```
- **Tier:** standard (removal across records, PR and audit; clear test path)
- **Depends:** 2

## Task 4: Orchestrator and reviewer prompts

- **Goal:** the skill and agent prompts match the serial loop: `next`, `start`, brief, worker, `accept`, `commit`, `tamper`, review, `dispose`, `reviewed`, `finish`; no `land`, `hold`, `release`, `--lanes`, `--no-worktrees` or `--hotspot`; FL9.2 redirect as prose (don't start the next task; stop side-by-side workers; record discarded work as a ruling); resume as BU8.4. Add BU5's side-by-side limits as prose, including how to make a detached worktree from the run tip, bring its uncommitted changes into the run checkout, roll back changes that don't apply, remove the worktree, and record each use as a ruling. The final reviewer reviews after the last task finishes.
- **Spec:** [build#BU3], [build#BU5], [build#BU8], [flow#FL9], [review#RV7]
- **Files:** `src/skills/temper/SKILL.md`, `src/skills/temper/build.md`, `src/agents/final-reviewer.md`, `src/agents/worker.md`, `tests/test_prompts.py`, `dist/**`
- **Tests:**
  - the generated skill and agent prompts contain no `land` command, `hold <run>`, `release <run>`, `lanes-on`, `--lanes`, `--no-worktrees` or `--hotspot`, and no word "lane" or "lanes" (ordinary prose such as "rules that always hold" stays).
  - the build prompt names `finish` as the task's last step and states the side-by-side limits (at most 3 building, counting the run checkout; no shared files; when in doubt, serial).
- **Acceptance:**
  ```
  python3 -m unittest tests.test_prompts tests.test_generate
  python3 build/generate.py --check
  ! grep -rniE "\blanes?\b|\bland\b|hold <run>|release <run>" src/skills src/agents
  ```
- **Tier:** standard (prose that must match the scripts exactly)
- **Depends:** 3

## Task 5: Guide, design record and repo rules

- **Goal:** the user guide and design docs match: `docs/guide/flow.md` says tasks run one at a time, with side-by-side workers only when clearly independent; `docs/guide/evidence/parallel-execution.md` keeps its research and gets a dated note under "What the tool does" describing the new rule; `docs/design/successor-design.md` gets a decision row superseding the parallel-tasks decision; `docs/design/success-targets.md` marks S9 dropped; `AGENTS.md` says: "Never edit or delete a test to make it pass. Tests for behaviour that an approved spec removes are deleted along with that behaviour."
- **Spec:** [build#BU5]
- **Files:** `docs/guide/flow.md`, `docs/guide/evidence/parallel-execution.md`, `docs/design/successor-design.md`, `docs/design/success-targets.md`, `AGENTS.md`
- **Tests:** none (documentation).
- **Acceptance:**
  ```
  python3 build/generate.py --check
  ! grep -n "up to three at once" docs/guide/flow.md
  ```
- **Tier:** trivial (docs only, no behaviour)
- **Depends:** 4

## Decisions made while planning

- **Chain:** tasks 1–4 are a pure chain on purpose: each removes the layer the next one stands on (worktrees, then landing, then measurement, then the prose that names the commands), so the suite stays green after every task. Task 5 waits for 4 so the docs describe the final commands.
- **Landing survives task 1:** removing worktrees first makes landing a no-op, so task 2 can remove it without a broken middle state.
- **Tests:** deletions and step changes are acknowledged per task with `tamper-ack`, citing gate 1's authorization.
