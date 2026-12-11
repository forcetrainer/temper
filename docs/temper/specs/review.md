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
   - a changed or removed line of shared test code, which belongs to no single test (helpers, set-up, expected-data tables; [build](build.md) BU1.7). Added lines, such as a new import, helper or test file, are not flagged.
2. **Declared-change checks:** a deleted test file, a test that is no longer defined, and an edited or removed assertion in an existing test are flagged only when the test isn't in the Test changes that apply: the task's for a task scan; every task's, combined, for the final scan. A test deleted is one flag; the assertions inside it are not flagged again.
3. **Acknowledgements carry forward by unit.** An acknowledgement accepts a whole unit as it stood when accepted, never single lines: no later change hides behind it. The scan never guesses which new line an old line became.
   - **The unit** a flag belongs to, as it is at the scanned commit, byte for byte (whitespace included, so a re-indent is a change):
     - a flag in a test: that test's whole text, from its decorators and the comment lines directly above it to its end, found by its name and groups; when no single test has that name and groups (it was renamed or deleted, it shares its name with another, or the scan can't name it), the whole file, or its absence;
     - a skip or focus marker outside any test: the class or `describe` block it marks, whole, or the whole file for a module-level marker;
     - shared test code: every line of that file that belongs to no test;
     - test-runner config: the whole file;
     - a plan's edited acceptance: that task's whole heading line and its acceptance commands, or their absence when the task is gone;
     - every other file-level flag (a spec edit, a hidden diff, a deleted file): the file as it is at the scanned commit, or its absence.
   - **Identity.** A flag is identified by its kind, file, test name (for a plan's acceptance, the task; otherwise none), the classes or `describe` blocks around it, and a hash of its unit. Flags of one kind in one unit share an identity. A unit moving within its file, unchanged, keeps it. The record holds the hash, never the text.
   - **Counted.** A `tamper-ack` accepts the flags open at that moment, each identity as many times as it was open. A later scan of the same task, and the final scan, drop an accepted identity at most that many times, so a second flag of the same kind in an unchanged unit is still raised.
   - **What this means.** A fix commit that leaves an accepted test (or config file, or shared code) exactly as accepted raises only its own new flags. One that changes it in any way, even by an unrelated line, raises that unit's accepted flags again, for a person to look at once more. The final scan is counted the same way, against the unit as it now stands: a unit accepted in one task and changed again in a later one can have some of its flags raised again, once, at the final scan. That over-raising is deliberate: a change made outside any task's scan can never hide behind a later acceptance.
   - **Recording.** A scan is recorded when its open flags, or its RV8.4 counts (tests deleted, rewritten, declared, undeclared), differ from the last recorded scan's, and a clean scan is always recorded. After a `tamper-ack`, the next scan with any flag open is always recorded, so a flag still open always reaches the PR.
   - **Thresholds are judged against every candidate.** The loosened-threshold check (RV8.1) judges each changed assertion whole, however its lines break, against every added assertion of the same shape in the same test (or file, outside tests), and flags if any of them loosens it, so a decoy can't decide it, not even one that repeats the old assertion. A deleted test has no candidates: its deletion is the flag.
   - Acknowledgements recorded before flags had identities, or with the earlier line-by-line identities (runs started by an older temper), don't carry forward: the next scan raises those flags again, once.
4. **In the PR** ([flow](flow.md) FL13): one summary line (tests deleted and rewritten, how many were declared, how many weren't); and, under Needs your attention, every undeclared flag, every acknowledged precise-check flag, and every Test changes entry and **Subset:** line not in the first pinned plan ([build](build.md) BU1.6), each by name. Among those tamper items, flags still open at final review come first. For an older run whose record has no counts, the summary line is left out.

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

Edits that match a recorded `plan.amend` or `spec.change` event are not flags; they are listed in Spec changes. There is no other exemption: no per-file allow list. Flags in the task loop are not disposition findings: they block finishing the task until a re-scan of the task is clean or a `tamper-ack` ruling accepts them ([build](build.md) BU6.2). The scan doesn't detect special-casing of test inputs in implementation code; the task reviewer does (RV2).

## RV9. Security

1. **Always:** this line in the final reviewer's prompt: *"Before this change merges, review our code for ways it could be abused or fail unsafely: who could do something they shouldn't, what could leak, and what happens when it errors, races or is overloaded. For each issue, say why it matters and how to fix it."*
2. **Triggered pass:** a separate fresh agent with the same line, plus the security file's precedents and: "compare against this codebase's existing security patterns; report only issues introduced by this change." Triggered when the change touches a sensitive path ([docs-model](docs-model.md) DM8).
3. No checklist skill, no build-time security reminders, no integration with `/security-review`.

## RV10. Second-family reviewer

Optional. Configured as a command that takes the diff and specs and returns a verdict in the schema. Probed at preflight. Off unless configured and responding; its absence is recorded as "not run", never as a pass. With no health command configured, preflight reports it as "found, not checked" ([harness](harness.md) HA5).
