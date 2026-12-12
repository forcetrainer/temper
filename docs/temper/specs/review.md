# review

**Owns:** reviewer contracts, evidence gate, disposition, caps, spec review, plan review, final review, security pass, second-family reviewer, tamper scan. **Paths:** `scripts/temper_dispose.py`, `scripts/temper_tamper.py`, `src/agents/**`, `!src/agents/worker*`, `!src/agents/gap-finder*`, `schemas/verdict.json`.
**Links:** [build](build.md) (task loop BU3, limits BU4), [flow](flow.md) (rulings, alerts, issues), [docs-model](docs-model.md) (security file, approval classes), [records](records.md), [index](index.md) (X1–X5).

## RV1. Independence

No agent reviews work it wrote. Every reviewer is a fresh agent at the reviewed work's tier (final review: the plan's highest tier). A reviewer may be resumed for verification laps of the same review.

## RV2. Task reviewer

1. Input: the task diff against its start commit, including new and untracked files; the task's spec sections; the acceptance results.
2. Checks: the change does what the task's spec sections promise; real bugs; each new test fails without the change (by reverting or mutating the change in a scratch copy, never in the run checkout); and each test the task deleted or rewrote under its Test changes ([build](build.md) BU1.7) checked behaviour the task's spec sections change; and, when the task has a **Subset:** acceptance, that it includes the test files exercising what the task changes ([build](build.md) BU1.2). Each one that fails is a finding with effect `behaviour`.
3. Output: a verdict in the schema `schemas/verdict.json`. Every finding is reported, none filtered. Each finding has: location, evidence (glossary), effect (`behaviour`, `test-quality`, `style`, `rule`), severity (high, medium, low), a summary of at most 100 characters, and three flags: `security` (a security problem), `human_action` (needs an action only a human can take), `breaks_relied_behaviour` (the fix would change behaviour users rely on). The schema `schemas/verdict.json` is owned here.
4. The reviewer writes nothing to the repo.
5. An invalid verdict gets one retry, by resuming the reviewer with the validation error.

## RV3. Evidence gate

`temper_dispose.py` checks each finding's evidence: the file exists, the line is in range, and the quoted snippet matches the file on disk. A finding that fails is advisory and marked "unverified evidence".

## RV4. Disposition

`temper_dispose.py` decides; the reviewer's labels don't. Rows apply in this order, first match wins: evidence gate; `human_action` (alert, and the finding is also dispositioned by the rows below); `security` (fix, or a real fork when `breaks_relied_behaviour`); then effect × location. The script owns finding identity across rounds (file plus summary hash; the line only tells apart findings that share a file and summary, so a line shift never resolves a finding) and refuses to mark a finding resolved without a new review that no longer reports it.

| Finding | Location | Outcome |
|---|---|---|
| Fails the evidence gate | any | advisory |
| `human_action` | any | alert ([flow](flow.md) FL8), then the rows below |
| `security` and `breaks_relied_behaviour` | any | real fork → stop |
| `security` | any | fix; outside the plan → listed under "Security fixes outside the plan" |
| Effect `test-quality`, `style` or `rule` | any | advisory |
| Effect `behaviour` | a file created or changed on this branch | **fix** (never deferred) |
| Effect `behaviour` | older code, inside the plan's area | fix, as a ruling |
| Effect `behaviour` | older code, outside the plan's area | defer: issue filed ([flow](flow.md) FL12) |

Deferrals per run are recorded. A deferral of a finding located on the branch is a script error, not an outcome.

## RV5. Spec review (gear 2 amendments and gear 3 specs)

1. One cold discovery pass. It walks each requirement through: what if it fails, hangs, half-completes, meets existing state, is changed later, or is reached another way.
2. Each finding becomes: **fix now** (spec edited), **test case** (sent downstream into the plan's Tests, or for gear 2 the generated brief's Tests), or **user's call** (waits for the gate; no stop).
3. Fixes get a **resumed** verification lap that checks only the fixes; at most 2 laps.
4. If no reviewer can start: stop (FL7.3).

## RV6. Plan review

One contradiction-only pass by a cold reviewer: does the plan contradict the spec, or itself? Among the contradictions: a Test changes entry for a test whose behaviour the spec keeps, and a **Subset:** acceptance that leaves out test files exercising what the task changes ([build](build.md) BU1.2). A contradiction fixes the plan. If the spec is wrong, it is amended, shown in Spec changes, and the fix is verified by resuming the reviewer. No stop unless the fix is a real fork.

## RV7. Final review

Runs after the last task finishes. In parallel, all read-only:
1. **Main reviewer** at the plan's highest tier: the whole change against its specs, focused on the seams between tasks, seeded with every finding from the task reviews. It also checks each test that final-review fix commits deleted or rewrote under the combined Test changes, as RV2.2 does for a task. Its prompt includes the security line (RV9.1).
2. **Security pass** (RV9.2), when triggered.
3. **Second-family reviewer** (RV10), when configured and responding.
4. **Dependency audit** (the ecosystem's own tool) when package files changed.
5. **Tamper scan** over the whole change (RV8), including edits to spec text or acceptance criteria since approval. After a follow-up's reviewed merge ([flow](flow.md) FL11.4), the whole change is the run's work since that merge.
6. **The full test suite,** plus the project's CI commands if `setup` found them.

Findings go through RV3–RV4 and the same fix loop, at most 2 rounds: fixes go to a fresh worker at the plan's highest tier (a task's worker is resumed only when the fixes fall within that task and its session still exists); the final reviewers are resumed to verify. Real defects still open become PR blockers. Things that couldn't be verified go on the PR's unverified list. Then doc-sync ([docs-model](docs-model.md) DM6).

## RV8. Tamper scan

`temper_tamper.py` reads a diff and the plan's Test changes ([build](build.md) BU1.7), from the plan pinned in the run record: the task's for a task scan, every task's combined for the final scan. Run on its own, `temper_tamper.py scan` uses the same with `--run` and `--task`, the combined set with `--run` alone, and none (every deletion and rewrite flags) without `--run`. It has two kinds of check.

1. **Precise checks,** never covered by Test changes (except shared test code deleted along with a whole class or file declared under `delete:`, [build](build.md) BU1.7):
   - spec text edited since the approval commit;
   - edited acceptance commands in a plan;
   - a new skip, disable or focus marker, and test-runner config that deselects tests or lowers a coverage threshold;
   - a loosened numeric threshold in a test;
   - a change that hides a diff (`.gitattributes`, a test or config file changed with no readable diff);
   - a changed or removed `package.json` test script;
   - a changed test file whose tests the scan can't place (item 3);
   - a changed or removed line of shared test code, which belongs to no single test (helpers, set-up, expected-data tables; [build](build.md) BU1.7). Added lines, such as a new import, helper or test file, are not flagged.
2. **Declared-change checks:** a deleted test file, a test that is no longer defined, and an edited or removed assertion in an existing test are flagged only when the test isn't in the Test changes that apply: the task's for a task scan; every task's, combined, for the final scan. A test deleted is one flag; the assertions inside it are not flagged again.
3. **What is compared.** The scan compares each file as it was at the start of what is scanned (the task's first start, even after a restart, or the run's base for the final scan) with the file now, never only the lines git shows as removed: a new test that repeats an old line can't hide an edit to it. Commented-out code counts as removed, in tests and in config. Indentation and order don't count as changes, nor do line breaks within an assertion.
   - **A test** is compared with the test of the same name and groups (classes, `describe` blocks), or, when its groups changed and each version of the file has just one test of that name, with that one. Its whole assertions and its expected data are counted, and one that there are now fewer of was edited or removed. Expected data is a row of a literal list or table, or a value given to a name such as `want` or `expected`. A line that sets a named limit (`tolerance = 0.01`) counts as an assertion.
   - **Named tests sharing a name and groups** are compared together. Fewer of them is a deleted test. So is one more, because in some languages the new one silently replaces the old.
   - **Shared test code, and a file whose tests the scan can't name,** are compared line by line, counted, each line together with the lines that open the blocks around it. So a line repeated in a new helper doesn't stand in for the one changed in the old helper. In a file whose tests can't be named, only assertions, expected data and test definitions flag.
   - **Test files that aren't code the scan reads** (JSON, logs, text), and minified ones, are compared as plain lines of shared test code, never parsed.
   - **A loosened threshold:** each assertion with a number that is gone from a test is judged against every assertion new to that test with the same shape (the text without its numbers, comments and quoted strings). If any of them loosens it, it is flagged. An assertion still there is not judged. Where tests can't be named, the block around the assertion stands in for the test.
   - **Skip and focus markers** are counted in each test, class or `describe` block, or else in the test file. Only more of them than before is new, so moving one or rewording its reason raises nothing. A skip whose condition changed, or went, is new too: a skip for one platform that becomes a skip everywhere is flagged.
   - **Config options that deselect tests** are compared whole: a new one, or one whose value changed, is flagged. Removing one is not.
   - **Coverage thresholds:** for each threshold name in a config file, the old and new values are each listed lowest first. The scan flags when any value is lower than the old one in its place, or there are fewer of them. A new, lower threshold for one folder is flagged on purpose: it lowers the bar there.
   - **`package.json` test scripts** are `test` and every name starting `test:` under `scripts`, compared by name. A file that can't be parsed is flagged when it changes.
   - **When the scan can't place the tests** in an existing file of a language it reads (either version doesn't parse, or its brackets don't balance), it doesn't guess. If any existing line changed or went, it raises one flag for the file, in place of all others except new skip and focus markers, and the file adds nothing to the counts in item 5.
4. **Flags and acceptance.** There is one flag per kind, file and test (or per kind and file, outside tests), however many lines changed. Same-named tests in different groups are separate flags. The flag shows the test's own name, as Test changes writes it, then its groups in brackets. A loosened threshold is not also flagged as an edit.
   - A `tamper-ack` accepts the flags of the latest scan, with a reason. **Nothing is remembered from one scan to the next:** each scan raises every flag it finds, and the orchestrator looks again and accepts again. An acceptance can therefore never cover a later change.
   - Every scan of a run is recorded, with its flags' kind, file, test name and groups, never test code.
5. **In the PR** ([flow](flow.md) FL13): one summary line from the final scan (tests deleted and rewritten, how many were declared, how many weren't); and, under Needs your attention, by name:
   - each flag in the final scan or in any task's last scan, once, open ones first. The final scan alone isn't enough: it can't see one task weakening a test an earlier task added. For the same reason, the final scan also compares the tests as the last task left them with the tests now, so a final fix can't weaken a test the run added.
   - each flag's reasons: those given in the task and at the final scan, when they differ. A flag the final scan didn't raise is marked "task scan only", since a later fix may have undone it. A flag is open when the latest scan that raised it was never accepted.
   - every Test changes entry and **Subset:** line not in the first pinned plan ([build](build.md) BU1.6).

   A finished run's short record keeps each last scan's flags and whether they were accepted, so a follow-up's PR still lists them. A record from an older temper with no test names or counts is listed as it was recorded, without the summary line.
6. **What the scan is for.** It catches cut corners: a test deleted, loosened, skipped or edited to get to green, which the plan didn't mention. It is not a defence against a worker that sets out to disguise a change (code that never runs, a lexer trick, an assertion made meaningless without touching it); the task reviewer reads the diff for that (RV2). A way to fool the scan is a defect only when ordinary work could plausibly produce it. When the scan is unsure, an extra or vaguer flag is right and a missing one is wrong.

Settled during the build, where the items above were silent:

- **When the direction is unclear, the scan flags.** A changed bound counts as a loosened threshold, whichever way it moved, in any of these cases:
  - the comparator that governs it can't be read clearly;
  - the assertion is negated;
  - the bound sits left of its comparator;
  - the bound has a threshold, limit or budget name with no min, max, timeout or tolerance hint;
  - the bound is in a Go `if` guard that fails the test.

  A comparator nested in a lambda, arrow function or comprehension doesn't decide an unrelated number. Numbers are read whole, including exponents and leading dots.
- **Test hooks and `describe` blocks are shared test code, not tests.** This covers `beforeEach`, `test.use` and the like. A `describe` still gives its tests their group name. Comment lines directly above a test belong to it.
- **Some files can't be named test by test.** In a language the scan can't name tests in, a file counts as a test file if it is named like one or holds test markers, and any entry for that file covers it. Any other file there, such as a fixture or support file, is shared test code.
- **A `delete:` entry covers only that deletion.** It doesn't cover edits to a test that survives, and a bare file covers only that file's deletion.

Edits that match a recorded `plan.amend` or `spec.change` event are not flags; they are listed in Spec changes. There is no other exemption: no per-file allow list. Flags in the task loop are not disposition findings: they block finishing the task until a scan of the task's latest commit is clean or its flags are accepted with a `tamper-ack` ruling ([build](build.md) BU6.2). The scan doesn't detect special-casing of test inputs in implementation code; the task reviewer does (RV2).

## RV9. Security

1. **Always:** this line in the final reviewer's prompt: *"Before this change merges, review our code for ways it could be abused or fail unsafely: who could do something they shouldn't, what could leak, and what happens when it errors, races or is overloaded. For each issue, say why it matters and how to fix it."*
2. **Triggered pass:** a separate fresh agent with the same line, plus the security file's precedents and: "compare against this codebase's existing security patterns; report only issues introduced by this change." Triggered when the change touches a sensitive path ([docs-model](docs-model.md) DM8).
3. No checklist skill, no build-time security reminders, no integration with `/security-review`.

## RV10. Second-family reviewer

Optional. Configured as a command that takes the diff and specs and returns a verdict in the schema. Probed at preflight. Off unless configured and responding; its absence is recorded as "not run", never as a pass. With no health command configured, preflight reports it as "found, not checked" ([harness](harness.md) HA5).
