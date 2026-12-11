# Plan: Plan-declared test changes for the tamper scan, and full-suite acceptance

Delivers the spec amendment in `daacb9f` (issue #15). Every task regenerates `dist/` with `python3 build/generate.py` and runs the full suite as its acceptance. The tasks run in order: each builds on the one before.

This run is driven by the installed temper 0.2.0, which doesn't read Test changes yet. The entries below are still declared, so plan review and the task reviewers can check them. The run's own tamper flags are accepted against them by `tamper-ack`.

## Task 1: Plan format, lint and pinning for Test changes and Subset

- **Goal:** The plan parser reads each task's optional Test changes (`delete:` and `rewrite:` lists of backticked entries) and its optional **Subset:** line. Lint checks their form and warns as BU1.4 says. `init` keeps the plan as first pinned. `init` and `amend-plan` refuse Test changes while the run is gear 1. `plan.amend` records the entries and Subset tasks that amendment added or changed. The brief's standing rules and the worker prompt carry BU3.1's rules as amended (moved here from task 5: the spec commit makes the standing-rules tests fail until they match).
- **Spec:** [build#BU1], [records#RC4]
- **Files:** `scripts/temper_plan.py`, `scripts/temper_run.py`, `scripts/temper_record.py`, `scripts/temper_brief.py`, `src/agents/worker.md`, `schemas/event.json`, `tests/test_plan.py`, `tests/test_run.py`, `tests/test_record.py`, `tests/test_record_append.py`, `tests/test_brief.py`, `tests/test_prompts.py`, `dist/**`
- **Tests:**
  - A task with `- **Test changes:**` and the lines `delete: `tests/a.py::test_x`, `tests/b.py`` and `rewrite: `tests/a.py::TestK`` parses to delete `["tests/a.py::test_x", "tests/b.py"]` and rewrite `["tests/a.py::TestK"]`. A task without the field parses to two empty lists, and lint passes it as today.
  - A JavaScript title holding a comma or `::` inside backticks (`` `t.test.js::returns a, b` ``) is one entry.
  - Lint fails on an entry that isn't backticked, on a bare `file` under `rewrite:`, and on a `file::` with an empty name, naming the fix.
  - Lint warns, without failing, when a declared file or test doesn't exist at the given base, and when a task's Acceptance leaves out `test_command` from `temper.toml` and has no **Subset:** line. With no `test_command` configured there is no such warning.
  - `init --gear 1` with a plan that has Test changes refuses, naming the fix. `amend-plan` adding Test changes refuses on a gear 1 run, and is accepted once an `escalate` event to gear 2 is recorded.
  - `init` keeps a first-pin copy of the plan. `amend-plan`, and resume's re-pin of a committed plan edit, keep it unchanged. `plan.amend` lists the Test changes entries in the new pin that weren't in the previous pin, and the tasks whose **Subset:** line was added or changed against the previous pin (RC4). Separately, a function returns that comparison for any run (current pin against first pin), and it is empty for a run that has no first-pin copy. The record validator accepts these fields.
  - The brief's standing rules match BU3.1's four bullets verbatim, in order; the worker prompt holds each of them.
- **Test changes:**
  - rewrite: `tests/test_brief.py::test_standing_rules_are_verbatim_from_the_build_spec`, `tests/test_prompts.py::test_standing_rules_verbatim_from_build_spec`, `tests/test_run.py::DeclaredTestsTests::test_declared_since_first_pin_is_empty_without_a_first_pin_copy`
- **Acceptance:**
  ```
  python3 build/generate.py
  python3 build/generate.py --check
  python3 -m unittest discover -s tests
  ```
- **Tier:** standard. A well-specified parser and lint change with clear tests.
- **Depends:** none

## Task 2: Tamper scan against declared Test changes

- **Goal:** `temper_tamper.py` flags precise checks always, and flags deleted or rewritten tests only when they're outside the Test changes that apply.
  - A deleted test is one flag, with no flags for the assertions inside it.
  - Changed or removed lines of shared test code are always flagged; added lines are not.
  - A class or file deleted whole under `delete:` covers its set-up and helpers.
  - Each flag carries an identity: kind, path, test name and a hash of the whitespace-normalised line text.
  - `--allow` is removed, from the scan and from `temper_run.py tamper` (its `allow` argument and option), so the suite passes after this task.
  - `scan(..., with_counts=True)` also returns `counts`: tests deleted and rewritten, declared and undeclared. The default return is unchanged.
  - The standalone CLI reads Test changes from the pinned plan with `--run` and `--task`, uses the combined set with `--run` alone, and uses none without `--run`.
- **Spec:** [review#RV8], [build#BU1]
- **Files:** `scripts/temper_tamper.py`, `scripts/temper_run.py`, `tests/test_tamper.py`, `tests/test_brief.py`, `dist/**`
- **Tests:**
  - **Declared deletions.** Deleting `test_a` (3 assertions) with `delete: `tests/test_x.py::test_a`` gives no flag. With nothing declared it gives exactly one `deleted-test` flag, with no `edited-assertion` flags from its body.
  - **Declared rewrites.**
    - An assertion edit inside `test_a` with `rewrite: `tests/test_x.py::test_a`` gives no flag. Inside the undeclared `test_b` in the same file it is flagged.
    - With the same rewrite entry, adding `@unittest.skip` to `test_a` is flagged (`skipped-test`), and loosening `0.9` to `0.5` in it is flagged (`loosened-threshold`).
  - **Shared test code.**
    - Changing a line in a module-level helper or `setUp` in a test file, or in `tests/helpers.py`, is flagged even when every test in the file is declared.
    - Adding a new helper, a new import or a new test file is not flagged.
    - Deleting a whole class declared under `delete:` covers its `setUp`. A `rewrite:` entry for the class doesn't.
  - **Name matching.**
    - `file::test_basic` covers same-named methods in two classes.
    - A JavaScript `it("returns a, b")` is matched by its title.
    - In a file the scan can't name tests in (a `.rs` file under `tests/`), any entry for the file covers it.
  - **Flag identity.** Each flag has `test` (name or null) and `id` (a stable hash). Moving the same removed line within the file keeps its `id`, and changing the line's text changes it.
  - **No `--allow`.** `--allow` no longer exists: `scan()` has no `allow` argument, and both CLIs (`temper_tamper.py scan`, `temper_run.py tamper`) reject the flag as unknown.
  - **Counts.** With 2 declared deletions, 1 undeclared deletion and 1 declared rewrite, `with_counts=True` returns deleted 3, rewritten 1, declared 3, undeclared 1.
  - **CLI.** `scan --run R --task 2` uses task 2's entries, and `--run R` alone uses every task's entries combined.
  - **Precise checks keep working.** Spec edits since approval, edited acceptance commands, runner-config deselection and `.gitattributes` changes are still flagged whatever is declared. Amendment exemptions work as before.
- **Test changes:**
  - delete: `tests/test_tamper.py::test_allowed_test_path_is_not_flagged`, `tests/test_tamper.py::test_allow_exempts_assertion_edits_only`, `tests/test_tamper.py::test_bad_allow_paths_error`, `tests/test_brief.py::test_allow_needs_a_ruling_and_records_it`
  - rewrite: `tests/test_tamper.py::test_expected_data_edits`, `tests/test_tamper.py::test_identifier_tokens_not_substrings`
- **Acceptance:**
  ```
  python3 build/generate.py
  python3 build/generate.py --check
  python3 -m unittest discover -s tests
  ```
- **Tier:** complex. It works out which test each changed line belongs to, across languages, with new identity semantics.
- **Depends:** 1

## Task 3: Run integration: declared lists, acknowledgements carried forward, records, finish gate

- **Goal:**
  - `temper_run.py tamper` passes each task's Test changes to the scan, and every task's combined for `final`.   - `tamper-ack` stores the identities it accepts. Later scans of the task, and the final scan, drop flags whose identity was accepted. Acknowledgements with no identities (older runs) don't carry forward.
  - A scan whose open flag set is unchanged from the last recorded one records no new event, and a clean task scan is always recorded.
  - `tamper` events record flags (kind, path, test clipped to 100 characters, id) and the deleted, rewritten, declared and undeclared counts. The record validator and the compact record accept them.
  - `finish` and `reviewed` treat a trivial-tier task with Test changes or a **Subset:** as needing review.
- **Spec:** [review#RV8], [build#BU6], [build#BU3], [records#RC4]
- **Files:** `scripts/temper_run.py`, `scripts/temper_record.py`, `tests/test_run.py`, `tests/test_brief.py`, `tests/test_record.py`, `tests/test_record_append.py`, `tests/test_record_compact.py`, `tests/test_e2e.py`, `dist/**`
- **Tests:**
  - **Declared deletions.** A task whose plan declares `delete: `tests/test_two.py::test_old`` deletes that test, and `tamper` returns `open: false`, recording a `clean` event with declared count 1.
  - **Carry-forward.** After `tamper-ack` on 3 open flags, a fix commit that adds a test to the same file returns `open: false`. A fix commit that adds a new undeclared edit returns `open: true` with exactly that one flag.
  - **Final scan.** The final scan raises none of the 3 acknowledged flags.
  - **No duplicate events.** Re-running `tamper` on an unchanged HEAD with the same open flags adds no second `tamper` event.
  - **Older acknowledgements.** A state file with an acknowledgement that has no identities raises its flags again on the next scan.
  - **Finish gate.** A trivial-tier task with Test changes is refused by `finish` until it is reviewed. The same task without Test changes or a Subset finishes unreviewed, as today.
  - **Record validation.** The validator rejects a `tamper` flag whose `test` is over 100 characters. Compact keeps the counts on the task line.
- **Test changes:** none expected (task 2 removed `--allow` and its test).
- **Acceptance:**
  ```
  python3 build/generate.py
  python3 build/generate.py --check
  python3 -m unittest discover -s tests
  ```
- **Tier:** complex. It changes state, records and the finish gate together, and must stay compatible with runs already in flight.
- **Depends:** 1, 7

## Task 4: PR body: tamper summary line and by-name attention items

- **Goal:** `temper_pr.py render` writes the tamper summary line in the Run summary: tests deleted and rewritten, declared and undeclared. Under Needs your attention it lists, each by name:
  - undeclared flags still open (first among the tamper items);
  - acknowledged undeclared flags;
  - acknowledged precise-check flags;
  - every Test changes entry and Subset task in the current pin but not in the first pin, from the comparison task 1 provides, whatever route changed the pin.

  A record with no counts gets no summary line. Handling of the removed `allowed` event goes.
- **Spec:** [review#RV8], [flow#FL13]
- **Files:** `scripts/temper_pr.py`, `tests/test_pr.py`, `dist/**`
- **Tests:**
  - **Summary line.** A run with 55 declared deletions, 12 declared rewrites and 0 undeclared renders "Tests: 55 deleted and 12 rewritten, all declared in the plan." in the Run summary, and nothing about tamper under Needs your attention.
  - **Open flags.** One open undeclared `deleted-test` flag in `tests/test_a.py::test_x` renders under Needs your attention as an open flag naming `tests/test_a.py::test_x`, before any acknowledged tamper item.
  - **Acknowledged precise-check flags.** An acknowledged `skipped-test` flag renders by name with its ruling.
  - **Additions after the first pin.** A run whose current pin adds `tests/b.py::test_y` and changes task 2's Subset compared with its first pin renders both under Needs your attention, also when the re-pin came from resume with no `plan.amend`. An entry added and then removed again isn't listed.
  - **Older records.** A record from the old format (tamper events with `kind`, `paths`, `n` only) renders as today, with no summary line.
- **Test changes:**
  - delete: `tests/test_pr.py::test_allowed_test_edits_show_as_accepted`
- **Acceptance:**
  ```
  python3 build/generate.py
  python3 build/generate.py --check
  python3 -m unittest discover -s tests
  ```
- **Tier:** standard. A rendering change over the record fields task 3 defines.
- **Depends:** 7 (it builds on task 3's commits, already on the run branch; task 3 is blocked on #16, a re-raised-flag nuisance left for a separate fix)

## Task 5: Briefs, agent prompts, skill and guide

- **Goal:** Workers, reviewers and the orchestrator follow the new rules.
  - **Task briefs** quote the task's Test changes (task 1 already updated the standing rules). A final-review fix brief built with `--run` carries every task's Test changes combined. Gear 1 briefs carry none.
  - **Worker prompt:** same rule.
  - **Task reviewer:** checks declared deletions and rewrites, and Subset coverage (RV2.2).
  - **Plan reviewer:** counts a wrong declaration or a thin Subset as a contradiction (RV6).
  - **Final reviewer:** checks the fix commits' test changes (RV7.1).
  - **Skill `build.md` and `SKILL.md`:**
    - plan format, with Test changes and Subset;
    - gear 1 and gear 2 plans;
    - always review a task with Test changes;
    - tamper steps without `--allow`;
    - shared-code acknowledgements;
    - undeclared-test reports handled by amendment.
  - **Guide** `docs/guide/flow.md` describes the scan in plain words.
- **Spec:** [build#BU3], [review#RV2], [review#RV6], [review#RV7], [flow#FL2], [flow#FL3]
- **Files:** `scripts/temper_brief.py`, `src/agents/worker.md`, `src/agents/task-reviewer.md`, `src/agents/plan-reviewer.md`, `src/agents/final-reviewer.md`, `src/skills/temper/build.md`, `src/skills/temper/SKILL.md`, `docs/guide/flow.md`, `tests/test_brief.py`, `tests/test_prompts.py`, `dist/**`
- **Tests:**
  - A task brief for a task with `delete: `tests/a.py::test_x`` contains that entry inside a quoted data block and the rule "don't edit or delete existing tests other than those in the task's Test changes", and no longer contains "unless the task's spec sections change the behaviour they check".
  - `adhoc --run R` for a final-review fix includes every task's entries. `adhoc --gear 1` includes none, and says so.
  - `test_prompts` checks that the worker, task-reviewer, plan-reviewer and final-reviewer prompts and the skill name Test changes, and that the skill no longer mentions `--allow`.
- **Test changes:** none expected (task 1 took the standing-rules tests).
- **Acceptance:**
  ```
  python3 build/generate.py
  python3 build/generate.py --check
  python3 -m unittest discover -s tests
  ```
- **Tier:** standard. Prompt and brief wording, with a small brief change.
- **Depends:** 4

## Task 6: Loosened thresholds on assertion continuation lines

- **Goal:** Close task 2's open review blocker. A loosened numeric bound on any line of a multi-line assertion (a continuation line holding the expected value, say) is flagged `loosened-threshold`, so a `rewrite:` entry never covers it (RV8.1, BU1.7). A tightened bound or another changed value on that line stays `edited-assertion`, as before.
- **Spec:** [review#RV8]
- **Files:** `scripts/temper_tamper.py`, `tests/test_tamper.py`, `dist/**`
- **Tests:**
  - `self.assertGreaterEqual(\n    score(),\n    0.9,\n)` with `0.9` changed to `0.5`, and `rewrite: `tests/test_x.py::test_a`` declared, gives one `loosened-threshold` flag.
  - `self.assertLess(elapsed(),\n                2.0)` with `2.0` changed to `9.0` gives `loosened-threshold`; `2.0` to `1.0` with the rewrite declared gives no flag.
  - A JavaScript regex literal holding an unbalanced bracket, inside a block that the indentation fallback alone would end at the wrong line, keeps later module-level helper edits flagged as `shared-test-code`. This test fails with regex-literal lexing turned off.
- **Test changes:** none expected.
- **Acceptance:**
  ```
  python3 build/generate.py
  python3 build/generate.py --check
  python3 -m unittest discover -s tests
  ```
- **Tier:** complex. It pairs old and new lines inside a multi-line assertion in the scan's trickiest code.
- **Depends:** 1 (it builds on task 2's commits, already on the run branch; task 2 itself is blocked)

## Task 7: Flag a changed bound when the governing comparator is unclear

- **Goal:** Close task 6's open review blocker, erring toward a flag. In a multi-line assertion, when the scan finds the comparator that governs a changed number clearly (the assertion's own kind, a tolerance keyword, or a top-level comparator of a bare `assert`), it judges loosening by that comparator, as task 6 does. When it can't (the comparator sits inside brackets, as in `assert (\n score()\n >= 0.9\n)`, `self.assertTrue(\n score() >=\n 0.9)` or `expect(score() >=\n 0.9).toBe(true)`), it falls back to judging the whole assertion, as `f619dc2` did, so a loosened bound is flagged `loosened-threshold` and a `rewrite:` entry doesn't cover it.
- **Spec:** [review#RV8]
- **Files:** `scripts/temper_tamper.py`, `tests/test_tamper.py`, `dist/**`
- **Tests:**
  - With `rewrite: `tests/test_x.py::test_a`` declared, 0.9 to 0.1 gives `loosened-threshold` in each of: `assert (\n        score()\n        >= 0.9\n    )`; `self.assertTrue(\n    score() >=\n    0.9)`; JS `expect(score() >=\n    0.9).toBe(true)`.
  - With the same rewrite, 0.9 to 0.95 in each gives no flag.
  - Task 6's tests still pass. A comparator nested in an arrow function or comprehension, where a governing comparator is found, still doesn't decide an unrelated number. Where none is found, an unrelated number change in an assertion that holds a nested `>` may be flagged, which is the accepted cost.
- **Test changes:** none expected.
- **Acceptance:**
  ```
  python3 build/generate.py
  python3 build/generate.py --check
  python3 -m unittest discover -s tests
  ```
- **Tier:** complex. It is the same delicate pairing code, now with a fallback rule.
- **Depends:** 1 (it builds on task 6's commits, already on the run branch; task 6 itself is blocked)

## Decisions made while planning

- **Five tasks, run serially.** Tasks 2–4 build on each other's record fields. Task 5 needs only task 1's parser, but it shares `tests/test_brief.py` and `dist/` with tasks 2–4, so it depends on task 4 and runs last.
- **Acceptance is the full suite** (`test_command`, about 83s), as the new default asks. Each task also regenerates `dist/` and checks it.
- **Declarations are kept short.** Entries name the tests known now to change. A worker that finds another reports it, and the plan is amended (BU3.7). This run's temper doesn't enforce the lists, so the run's own tamper flags are acknowledged against them.
- **Escalation for gear 1 `amend-plan`** is read from a recorded `escalate` event (from 1 to 2 or 3) in the live log. No new state field is added.
- **Task 6 was added mid-run** (user's choice at a stop): task 2 hit the review cap with one open defect, a loosened threshold on an assertion's continuation line. Task 6 fixes it with its own review; tasks 3–5 build on it.
- **Task 7 was added mid-run** (user's choice at a second stop): task 6 hit the review cap when its narrower comparator rule missed bounds inside brackets. Task 7 flags whenever the governing comparator is unclear, accepting a rare extra flag over a missed weakening.
- **Task 4 no longer waits on task 3** (user's choice at a third stop): task 3 hit the review cap with one open defect, an acknowledged flag re-raised when a hunk's added lines don't pair with its removed ones. It hides nothing, so it is filed as #16 for a fresh look, and tasks 4–5 build on task 3's commits.
- **A rewrite was added to task 1's Test changes at final review:** the security pass found that a missing `plan-first.md` silently hid mid-run additions from the PR. The fix makes a missing or changed first pin an error when the run recorded one, so task 1's test that expected an empty result now covers only an older run with no first-pin record.
