# review

**Owns:** reviewer contracts, evidence gate, disposition, what matters, caps, spec review, plan review, final review, security pass, second-family reviewer, tamper scan. **Paths:** `scripts/temper_dispose.py`, `scripts/temper_tamper.py`, `src/agents/**`, `!src/agents/worker*`, `!src/agents/gap-finder*`, `schemas/verdict.json`.
**Links:** [build](build.md) (task loop BU3, limits BU4), [flow](flow.md) (rulings, alerts, issues), [docs-model](docs-model.md) (security file, approval classes, finish line DM2.6), [records](records.md), [index](index.md) (X1–X5).

## RV1. Independence

No agent reviews work it wrote. Every reviewer is a fresh agent at the reviewed work's tier (final review: the plan's highest tier). A reviewer may be resumed for verification laps of the same review. Every reviewer is given the change's finish line ([docs-model](docs-model.md) DM2.6) and works from it: a gap listed under May miss is not a finding, unless it is a security problem. Gear 1 has no spec, so the request stands in for Must do; a follow-up's reviewers also get the finish line already approved on the PR.

## RV2. Task reviewer

1. Input: the task diff against its start commit, including new and untracked files; the task's spec sections; the acceptance results; the open flags of the tamper scan (RV8).
2. Checks: the change does what the task's spec sections promise; real bugs; each new test fails without the change (by reverting or mutating the change in a scratch copy, never in the run checkout); each tamper flag is an edit the task's spec sections (gear 1: the request) call for; implementation code doesn't special-case test inputs. A flagged edit they don't call for is a `behaviour` finding that matters (`worse`).
3. Output: a verdict in the schema `schemas/verdict.json`. Every finding is reported, none filtered. Each finding has: location, evidence (glossary), effect (`behaviour`, `test-quality`, `style`, `rule`), severity (high, medium, low), a summary of at most 100 characters, whether it matters (RV4: `must-do`, `worse`, `harm` or `no`) with the reason in at most 100 characters, and three flags: `security` (a security problem), `human_action` (needs an action only a human can take), `breaks_relied_behaviour` (the fix would change behaviour users rely on). The schema `schemas/verdict.json` is owned here.
4. The reviewer writes nothing to the repo.
5. An invalid verdict gets one retry, by resuming the reviewer with the validation error.

## RV3. Evidence gate

`temper_dispose.py` checks each finding's evidence: the file exists, the line is in range, and the quoted snippet matches the file on disk. A quote that isn't on disk may instead match lines the change under review removed, so a removed assertion, threshold or test file can be reported. A finding that fails is advisory and marked "unverified evidence".

## RV4. Disposition

A finding **matters** when it breaks a Must do (`must-do`), makes things worse than before the change (`worse`), or could cause real harm in normal use (`harm`). Security findings always matter. Effect and severity describe a finding; they don't decide whether it is fixed.

The reviewer judges whether a finding matters; `temper_dispose.py` decides what happens to it. Rows apply in this order, first match wins: evidence gate; `human_action` (alert, and the finding is also dispositioned by the rows below); `security` (fix, or a real fork when `breaks_relied_behaviour`); then matters × location. The script owns finding identity across rounds (file plus summary hash; the line only tells apart findings that share a file and summary, so a line shift never resolves a finding) and refuses to mark a finding resolved without a new review that no longer reports it.

| Finding | Location | Outcome |
|---|---|---|
| Fails the evidence gate | any | advisory |
| `human_action` | any | alert ([flow](flow.md) FL8), then the rows below |
| `security` and `breaks_relied_behaviour` | any | real fork → stop |
| `security` | any | fix; outside the plan → listed under "Security fixes outside the plan" |
| Doesn't matter (`no`) | any | advisory, named on the PR with the reviewer's reason |
| Matters | a file created or changed on this branch | **fix** (never deferred) |
| Matters | older code, inside the plan's area | fix, as a ruling |
| Matters | older code, outside the plan's area | defer: issue filed ([flow](flow.md) FL12) |

Deferrals per run are recorded. A deferral of a finding located on the branch is a script error, not an outcome.

## RV5. Spec review (gear 2 amendments and gear 3 specs)

1. One cold discovery pass. It checks that the finish line is there and that each Must do can be checked, and walks each requirement through: what if it fails, hangs, half-completes, meets existing state, is changed later, or is reached another way.
2. Each finding becomes: **fix now** (spec edited), **test case** (sent downstream into the plan's Tests, or for gear 2 the generated brief's Tests), or **user's call** (waits for the gate; no stop). One that doesn't matter (RV4) is none of these: it is named on the PR with its reason.
3. Fixes get a **resumed** verification lap that checks only the fixes; at most 2 laps.
4. If no reviewer can start: stop (FL7.3).

## RV6. Plan review

One contradiction-only pass by a cold reviewer: does the plan contradict the spec, or itself? A contradiction that matters (RV4) fixes the plan. If the spec is wrong, it is amended, shown in Spec changes, and the fix is verified by resuming the reviewer. No stop unless the fix is a real fork.

## RV7. Final review

Runs after the last task finishes. In parallel, all read-only:
1. **Main reviewer** at the plan's highest tier: the whole change against its specs, focused on the seams between tasks, seeded with every finding from the task reviews. Its prompt includes the security line (RV9.1).
2. **Security pass** (RV9.2), when triggered.
3. **Second-family reviewer** (RV10), when configured and responding.
4. **Dependency audit** (the ecosystem's own tool) when package files changed.
5. **Tamper scan** over the whole change (RV8), including edits to spec text or acceptance criteria since approval. After a follow-up's reviewed merge ([flow](flow.md) FL11.4), the whole change is the run's work since that merge.
6. **The full test suite,** plus the project's CI commands if `setup` found them.

Findings go through RV3–RV4. Fixes go to a fresh worker at the plan's highest tier (a task's worker is resumed only when the fixes fall within that task and its session still exists); the final reviewers are resumed to verify. Things that couldn't be verified go on the PR's unverified list. Then doc-sync ([docs-model](docs-model.md) DM6).

**Rounds are counted per PR.**
1. A round is one commit reviewed by the final reviewers, however many of them ran on it. The count covers every run on the PR: this run, and each run named by a `Temper-Run` trailer on the PR's commits. A run with no record on this machine can't be counted, and temper says so.
2. After round 1, what matters is fixed and reviewed again without asking.
3. After round 2 or any later round, once every final reviewer has reported, the run stops (FL7.3) if anything still needs a fix: an open finding whose outcome is a fix (RV4; deferred and advisory findings don't count), an open real fork, or a failed suite, CI command, audit or tamper flag. The stop lists what is open, shows how much the code has grown (lines the PR adds and removes now, against the same numbers at its first final review), and offers three choices, one of them recommended:
   - **ship it:** what is open becomes blockers on the PR;
   - **cut it down:** remove or simplify the part that keeps failing, then one more round. The stop names any spec text the cut removes, finish line included; the user's yes approves that edit;
   - **rethink it:** a spec change, back to gate 1 ([flow](flow.md) FL9.2).
   The user may ask for another fix round instead. Every yes covers one round.
4. A follow-up's new commits always get their final review, without asking. The rounds already used on the PR still count, so if that review leaves something to fix, the run stops at once.
5. The script holds this: after round 2 it refuses a final-review fix commit without the user's yes, and refuses the PR body while a finding that needs a fix, or a real fork, is open and the user hasn't chosen to ship. A ship covers only the commit it was given on.
6. A run with no final reviewer (gear 1 without a security pass) counts no rounds: when a check still fails after two fix attempts, temper asks the same question, and every yes covers one more attempt.

**Must do:**
- every spec or amendment temper writes has a finish line, approved at gate 1 and given to every reviewer;
- only findings that matter trigger a fix; the rest are on the PR, each with the reviewer's reason;
- after two final review rounds on a PR, across all its runs, with something that matters open, temper stops, recommends one of the three choices and shows the growth; another round needs the user's yes.

**May miss:**
- a reviewer misjudging whether a finding matters;
- an automatic limit on code growth: the number is shown, nothing more.

The limits on task, spec and plan reviews (BU4, RV5, RV6) are separate and unchanged.

## RV8. Tamper scan

1. `temper_tamper.py` flags, in a diff: deleted tests; skipped, disabled or deselected tests; edited or removed assertions and expected data in existing tests; loosened thresholds; edits to acceptance commands; edits to spec text since approval; test changes hidden from the diff. It reads lines, not meaning: whether an edit is justified is the reviewer's judgment (RV2).
2. **A deleted test is one flag.** Changed lines inside its old body, up to the next test definition, aren't flagged as well. A renamed test class doesn't hide edits to the tests inside it. While another test of the same name is still in the file, the changed lines are flagged too.
3. Edits that match a recorded `plan.amend` or `spec.change` event are not flags; they are listed in Spec changes. No other edit can be exempted before the scan.
4. Flags are not disposition findings. On a task they block finishing ([build](build.md) BU6.2) until a re-scan has none open. An open flag closes when the edit is reverted or the flag is accepted:
   - **a task with a reviewer:** the scan runs before the review, and the reviewer gets its open flags. A verdict on an unscanned commit is refused: scan, then resume the reviewer with the flags for a new verdict. Recording the review with nothing open accepts that commit's flags, with "accepted by the task review" as the reason, unless a finding that matters has unverified evidence (RV3): the flags then stay open until the reviewer corrects its quote or the edit is reverted. `tamper-ack` refuses on such a task.
   - **a task without one** (trivial tier): the orchestrator accepts with a `tamper-ack` ruling.
   - **final review:** the main final reviewer, when there is one, gets the open flags first. The orchestrator accepts the ones it doesn't report with `tamper-ack`, which refuses while a task is running.
5. **An acceptance lasts until the file changes.** It is kept for the run with the flagged file's version. A later scan, of the task or the whole change, doesn't reopen that flag while the file is the same. Any edit to the file reopens it. Starting a restarted task forgets every acceptance, so final review judges those flags again. A flag that was never accepted is open even when others on the same file were accepted.
6. Flags lead the PR, open or accepted, an accepted one with its reason, even if the edit is undone later. A flag accepted on a task isn't listed again for final review.

**Must do:**
- the scan over `e30886f..ab270e4` gives about 88 flags, not 313, and every deleted test is still flagged;
- an accepted flag isn't raised again while its file is unchanged, and is raised again after any edit to that file;
- given a changed expected value, a loosened threshold, a removed assertion and a deleted test file that the spec doesn't call for, the task reviewer reports each one and the task can't finish with any of them in place;
- on a task with a reviewer, the orchestrator can't accept a flag itself.

**May miss:**
- the scripts check that a scan came before the verdict, not that the reviewer was shown its flags; at final review they check neither before `tamper-ack`;
- an edit to one part of a test file reopens the accepted flags on the rest of it;
- a changed assertion inside a renamed test shows only as the old test being deleted;
- acceptances don't carry over to a later run on the same PR.

## RV9. Security

1. **Always:** this line in the final reviewer's prompt: *"Before this change merges, review our code for ways it could be abused or fail unsafely: who could do something they shouldn't, what could leak, and what happens when it errors, races or is overloaded. For each issue, say why it matters and how to fix it."*
2. **Triggered pass:** a separate fresh agent with the same line, plus the security file's precedents and: "compare against this codebase's existing security patterns; report only issues introduced by this change." Triggered when the change touches a sensitive path ([docs-model](docs-model.md) DM8).
3. No checklist skill, no build-time security reminders, no integration with `/security-review`.

## RV10. Second-family reviewer

Optional. Configured as a command that takes the diff and specs and returns a verdict in the schema. Probed at preflight. Off unless configured and responding; its absence is recorded as "not run", never as a pass. A reviewer that never started (not configured, no response at preflight, an empty or unparsable command, or a command that could not be started) is recorded with no `duration`; one that started and then failed (timeout, non-zero exit, no output or an invalid verdict) records the time it ran as `duration`. Either way the audit never counts it as an agent lap ([records](records.md) RC8.2). With no health command configured, preflight reports it as "found, not checked" ([harness](harness.md) HA5).
