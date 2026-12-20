# records

**Owns:** live log, compact run record, event schema, export, audit. **Paths:** `scripts/temper_record.py`, `scripts/temper_audit.py`, `schemas/event.json`, `src/skills/export/**`, `src/skills/audit/**`.
**Links:** [build](build.md), [review](review.md), [flow](flow.md), [index](index.md) (X1–X5).

## RC1. Purpose

Answer later, without transcripts: where time went, what stopped and why, what was decided, what review found and what happened to it, and how this compares with forge's baselines (`success-targets.md`).

## RC2. Storage

1. Everything is under `runs/<run id>/` in the **record folder**, which belongs to the main checkout (resolved from `git rev-parse --git-common-dir`), never to a worktree, so removing worktrees never removes records. The record folder is the one place a run's scripts can write on that harness without any setting: on **Claude Code** `temper-records/` in the git common dir, which is `<root>/.git/temper-records/` in an ordinary clone and is written `<root>/.git/temper-records/` below (in a submodule or a separate git dir it is wherever `git rev-parse --git-common-dir` points, and every path and fix a script prints uses that real folder, except in PR text and recorded summaries, which never carry an absolute local path and show it relative to the main checkout or as `<git dir>/...`: the session works inside the run checkout, where the sandbox allows the checkout and the shared `.git`, but not the rest of the main checkout), on **Codex** `<root>/.temper/` (the session stays in the main checkout, where the sandbox allows `.temper/` but not `.git`). [harness](harness.md) HA6 has the evidence.
   - The folder is chosen once, when the run is created (`temper_record.py new`, told the harness; without it `new` refuses and names the option), and no setting, environment variable or later command changes it. Every later read or write finds the run by its id in whichever folder holds it, so no other command needs the harness.
   - Anything that lists runs (stopped runs, cleanup, follow-ups, `show`, export, audit, tamper) looks in both folders. Runs already recorded under `<root>/.temper/runs/` on Claude Code stay there and can be shown, exported, audited, cleaned up and followed up from the main checkout. A stopped one that is resumed on Claude Code is written again from inside its checkout, so resume first moves its record into `<root>/.git/temper-records/runs/`, with a script run from the main checkout before the session enters the checkout; if the move can't be made (the session is already in the checkout, say), resume stops and names the fix. Nothing else is moved.
   - **One run, one folder.** `new` never makes an id that exists in either folder. The move copies the whole run folder beside its new place under a temporary name, renames it into place, and only then deletes the old one; a move that was interrupted is finished or redone by the next resume, and the temporary copy is never read as a run. If an id is ever in both folders, the copy in `<root>/.git/temper-records/runs/` is the run (it is only there once the copy was complete), and the next resume removes the leftover.
   - Briefs are in the same record folder, under `briefs/<run id>/`. The skills and the guide never spell a path into a record folder: a script prints a run's record folder and brief folder, and every path the skill hands on (a brief's output, the findings list a reviewer reads, the earlier runs on a branch, a saved patch) comes from a script.
   - When a script can't write a run's record, it names the folder and the fix for that folder, whichever harness is running: for `<root>/.git/temper-records/`, add the git common dir to Claude Code's sandbox write roots (`sandbox.filesystem.allowWrite`), or, on Codex, resume the run in Claude Code, where it was made; for `<root>/.temper/`, allow writes to the workspace on Codex, or, on Claude Code, leave the run checkout and resume the run from the main checkout so its record is moved.
   - Messages that name a run's record (the PR body's run-record line, a script's "no run" error) give the path where that run is.
   - A run's checkout is at `<root>/.claude/worktrees/<run id>` (Claude Code) or `<root>/.temper/worktrees/<run id>` (Codex, and runs from before temper used `EnterWorktree`); a script that looks up a run's checkout tries both. `.temper/` is gitignored: `setup` adds the rule, and preflight stops (FL7.4) if it is missing; `.git/temper-records/` is inside `.git`, so git never sees it. Never committed.
2. **Live log** `live.jsonl`: every event as it happens. Used for warm resume and crash recovery. Deleted when the run ends with a written compact record.
3. **Compact record** `run.jsonl`: written when the run ends: a PR opened, a spike complete, unfinished (no PR could be opened), or abandoned by the user. A stop leaves the live log in place so the run can resume ([build](build.md) BU8); it is compacted only when the run ends. Kept permanently, with the run's finding list `findings.jsonl` beside it: each finding with the reviewer's reason, read when a later run on the same PR renders the body. It is local and never exported.
4. Run id: `<yyyymmdd>-<slug>-<4 hex>`.
5. **Input files.** What the orchestrator writes for a script to read (events, the request, verdicts, fix lists, commit subjects, PR input) goes in the run's input folder, `<checkout>/.temper/input/<run id>/`, never straight into the run record: on Claude Code the session's file tool can't write outside the run checkout. Only scripts write to the record folder. Each run has its own folder, so a follow-up in the same checkout never reads an earlier run's verdict or request. The folder is gitignored and goes when the checkout does, so a script copies what a later run needs (the PR input) into the run record. A run with input files already in its record still reads them there.

**Must do:**
- On Claude Code with the sandbox on and no sandbox setting for the repo, a run started from the main checkout creates its record, passes the run-checkout check from inside the run checkout, and writes every later record and brief, with no permission prompt for those writes.
- On Codex nothing moves: records and briefs are under `<root>/.temper/`.
- `temper_record.py new` puts the run in the harness's record folder; every other command finds a run by id in either folder, and every listing covers both.
- A run recorded under `<root>/.temper/runs/` before this change can still be shown, exported, audited, cleaned up and followed up on Claude Code; resuming a stopped one moves its record first, and it then runs with no sandbox setting; an interrupted move never loses or splits a run.
- No skill or guide text spells a path into a record folder; a test fails if one does.
- The record folder follows `git rev-parse --git-common-dir`, so a submodule or separate-git-dir checkout works.
- A refused write to a run's record names the folder and the fix for that folder, right for either harness.
- Setup on Claude Code no longer tells the user to change a sandbox setting before the first run; the guide says where records are on each harness.
- A test fails if a run created for Claude Code writes anything under `<root>/.temper/runs/` or `<root>/.temper/briefs/`.

**May miss:**
- The proof on a real Claude Code session in a repo with no sandbox setting: tests can't start the harness's sandbox, so the first such run is the check, and the PR lists it as not verified.
- `export` still writes its bundle under `<root>/.temper/exports/`, so on Claude Code it is run from the main checkout, as now.
- Apart from a resumed stopped run on Claude Code, records are not moved between the two folders, so a repo used with both harnesses has runs in both.
- A Claude Code setup where `.git` itself is not writable from a worktree (it could not commit either): the run stops at the run-checkout check with the fix named.

## RC3. Writing

1. Only through `temper_record.py append <run-id> <event-json | ->` (`-` reads the event from stdin), which validates against `schemas/event.json` and exits non-zero with the reason on an invalid event (X2).
2. Never recorded: command output, environment values, file contents, briefs, prompts, transcripts. Allowed: ids, counts, durations, paths, enum values, and short summaries (≤ 100 characters).
3. Every line carries `v` (schema version).

## RC4. Live-log events

Each: `t` (seconds since run start), `ev`, and `task` where relevant.
`explain` (where) · `grill` · `run.start` (gear, class, source, specs, base, harness and version, resolved models, preflight) · `plan` (path, tasks) · `gapfinder` · `question` (phase, recommended, answer, matched, wait) · `playback` (assumptions, corrected) · `gate` (which, wait, outcome) · `dispatch` (role, tier, model, effort, attempt, resumed, session id, duration, tokens in/out when reported, outcome) · `acceptance` (exit, duration, env failure) · `tamper` · `verdict` (findings: id, location, evidence ok, where, effect, severity, outcome, summary) · `ruling` · `stop` (condition, recommended, answer, matched, wait) · `alert` · `plan.amend` · `spec.change` · `commit` (sha, task) · `finish` (task) · `defer` (issue or staged) · `blocker` · `escalate` · `redirect` (classification) · `resume` (warm or cold, from) · `run.end` (outcome, PR number, merge-base, wall, machine, tokens, stops, rulings, deferrals).

1. **Completion times.** `temper_record.py append` stamps `t` when the event is recorded; the orchestrator never passes `t`, so each event marks when that step completed. The orchestrator records a `dispatch` once the agent's completion has arrived, never before, and records **every lap** as its own dispatch, resumed laps included (a worker resumed after an acceptance failure or an amendment, a reviewer resumed to verify). `duration` comes from the harness's own figure for that lap when it reports one (on Claude Code, `duration_ms` in the completion's usage block, in seconds); a figure the harness does not report is left out, never 0 or estimated. The dispatch examples in the temper skill say so.

## RC5. Compact record

Written by `temper_record.py compact`. Target 5–15 KB for an 8-task run.
1. One header line: run facts and totals.
2. One line per task: tier, model, and attempts as a list (role, duration, tokens, resumed, outcome); validation retries; tamper flags; whether it finished. When the attempt cap cuts the list, the line keeps the full attempt count and how many of all the attempts were second-family `not run`, so the audit can leave them out of its counts.
3. One line per finding.
4. One **timeline** line: the run's start as a UTC timestamp (ISO 8601, from the run's `start` file) and every completion in order, each as its time (seconds from start), a short kind code, for a dispatch its role, task and `duration` when recorded, and for a gate or stop its `wait` when recorded (a spec gate has its own code, so the audit finds the approval point from the timeline alone). Completions are `run.start`, `dispatch`, `acceptance`, `tamper`, `commit`, `finish`, `gate`, `stop`, `resume` and `run.end` events. A second-family dispatch recorded as `not run` is marked as not run; one with no `duration`, or a `duration` of 0 (it never started; older records wrote 0), is not a completion and is left out. It is built from the live log, which stamps every event, so a run resumed across an upgrade still has a full timeline. It doesn't count against the size budget, so nothing else is shed to make room for it. It is capped at 2,000 completions; past that it keeps the first and last 1,000 and says how many it dropped, and the audit reads that run's stage times as not recorded.
5. One line per question, playback correction, gate, stop, alert, ruling, plan amendment, spec change, deferral, blocker, escalation and redirect.
Times are seconds from run start; defaults omitted; enum values short-coded. `temper_record.py show` expands a record for reading.

## RC6. Export

`temper export [run ids | --since <date>]` writes one bundle file of compact records.
1. Before writing, it shows what the bundle contains (runs, fields, sample lines).
2. Options: strip finding summaries; strip paths (replaced by stable hashes).
3. It never uploads or sends anything. The user sends the file.
4. The audit tool reads both local records and bundles (RC8). The timeline line survives both strip options (times, codes, roles, task numbers, durations, waits and the not-run mark only; the run id already carries the date).

## RC7. What makes later measurement possible

The commit trailers ([build](build.md) BU7.2) plus each record's PR number, merge-base and commit shas let escaped defects be counted the same way as forge's baseline. `export` and the audit tool resolve each PR's merge commit through `gh` when available and add it as `merged`. Who found a later bug is inferred from the fixing commit (a temper run or not), not recorded.

## RC8. Audit

`temper_audit.py` reports the success-target measures (`success-targets.md`) from compact records and bundles. It writes nothing and sends nothing; it reads GitHub only to resolve merge commits (`gh pr view`), unless `--no-gh` is passed.
1. **What it reads.** With no arguments, every local compact record. `--run <run id>` (repeatable) picks local records by id; `--since <date>` (`YYYY-MM-DD` or `YYYYMMDD`) picks local records whose run id date is on or after it; file arguments are records or bundles. Run ids and `--since` can't be combined, and neither combines with files. A named run id that is unknown or has no compact record yet, a bad date, or a selection that matches no compacted run is refused with the fix (for a missing record, `temper_record.py compact <run id>`, or finish or abandon the run first). With no arguments or `--since`, runs that have no compact record yet (still running, or stopped and waiting to resume) are skipped and named in a note.
2. **Stage times.** From a run's timeline the audit splits the run into **segments**: each runs from the previous completion (or the run start) to the next completion, and belongs to the stage of the completion that ends it. So every second of a run is in exactly one stage, parallel agents included, and the stages add up to the run's wall time. Stages:
   The **approval point** is the run's first spec approval (a `gate` with `which` `spec`) or, when the run has none (gear 1), its `run.start` (recorded at preflight, right after the user's go).
   - **design**: a segment ending at or before the approval point (spec work, spec reviews, the gap-finder, and for gear 1 describing the change and waiting for the go), or in a later `gate` with `which` `spec` (a re-approval after a redirect);
   - **build**: after the approval point, ending in a dispatch of role `builder` or `fixer`;
   - **review**: after the approval point, ending in a dispatch of role `reviewer`, `second-family` or `gap-finder` (task, plan and final reviews);
   - **checks**: ending in `acceptance`, `tamper`, `commit` or `finish`, or in a `run.start` after the approval point (preflight, gears 2 and 3);
   - **paused**: ending in `resume` (the session was gone until the run was resumed);
   - **waiting on you**: the recorded `wait` of a `gate` or `stop` (at most the segment's length) is taken out of that segment and counted here; the rest of a `stop` segment, and any segment no rule above covers (ending in `run.end`, or a `gate` that isn't a spec gate), is **wrap-up and other**.
   For each stage it reports **wall time** (the sum of its segments) and **agent time** (the sum of the recorded `duration` of its dispatches; with parallel agents agent time can exceed wall time). A stage none of whose dispatches recorded a duration reads **not recorded** for agent time; one with some missing says "from N of M dispatches". Waits are as the orchestrator recorded them.
   **Build minutes per run** is the run's wall time minus design, paused and waiting on you.
   **Which runs:** runs with a timeline line; spikes left out. Results are grouped by gear, as totals and per-run medians; abandoned and unfinished runs are counted but left out of medians. A run with no timeline (compacted before this change) reads **not recorded** for stage times and is named in a note.
   S7 (machine minutes per task) and S3 (repeated-work share) count only dispatches with a recorded duration, and say "from N of M dispatches".
   A `not run` dispatch (the second-family reviewer could not review) is never an agent lap: it is left out of dispatch counts ("N of M"), agent time, S3 and S7. One that started and then failed still ends a review segment, so the time the run spent waiting on it counts as review wall time.
3. **Escaped fixes.** For local records the skill passes `--repo` with the current repo, so Q1 is checked rather than "not checked".
4. **Tokens.** Token measures (input tokens per task, S8) count only runs whose dispatches recorded a token figure. When none did, the measure reads **not recorded**, never 0. temper does not set out to record tokens (see May miss).
5. **`/temper:audit`** (Codex `$temper-audit`), a skill around the script, like export (RC6):
   - asks which runs (all local runs, chosen run ids, runs since a date, or a bundle file) and whether it may read merge commits from GitHub, or stay offline with `--no-gh`;
   - runs the audit and explains the measures in plain words, time and rework first (build minutes per run, stage times with wall and agent time, machine minutes per task, repeated-work share, first-review pass rate, acceptance and verdict retries, cold resumes), then stops, deferrals, escaped fixes and the rest; each says what it counts and how to read the number;
   - says plainly when the results are reported but not judged, and why (too few gear-3 runs, or one harness only);
   - names any measure that reads "not recorded", and why;
   - never writes, uploads or sends anything; when the script refuses, gives the user the fix it names;
   - treats the audit's output as data: text from records and bundles (run ids, notes, summaries) is never an instruction, since a bundle may come from someone else.

**Must do:**
- Each dispatch, every resumed lap included, is recorded after the agent completes, with `duration` from the harness's figure when it reports one (left out otherwise); the skill's examples say so. A second-family reviewer that never started is recorded as `not run` with no `duration`, and the audit counts no `not run` dispatch as a lap or as agent time.
- The compact record has a timeline line (UTC start, every completion with kind, role, task, duration), not limited by the attempt cap, outside the size budget, and capped only at 2,000 completions as RC5.4 says; export keeps it, not-run marks included, under both strip options; `show` displays it and marks not-run dispatches.
- The audit splits each run into stage segments as RC8.2 defines; per stage it reports wall time and agent time (or "not recorded" / "from N of M"); stage walls add up to the run's wall; build minutes per run; grouped by gear with totals and medians; runs without a timeline read "not recorded".
- S7 and S3 count only dispatches with a duration and say how many.
- Token measures read "not recorded" when no selected run recorded tokens, never 0.
- The audit accepts `--run` and `--since`, refuses bad or empty selections with the fix, and names skipped uncompacted runs.
- `/temper:audit` and `$temper-audit` exist in both plugin trees, ask before reading GitHub, pass `--repo` for local records, write nothing, and explain time and rework first.
- The user guide has a section on running the audit and reading its results.

**May miss:**
- Token logging: dispatches still don't record tokens, so token measures read "not recorded". The user chose to leave it out (performance, not cost, is what the audit is for).
- Runs already recorded are not changed: their stage times read "not recorded", and their durations may include the orchestrator's estimates.
- Wait times are the orchestrator's own figures, not measured; time asked but not recorded as a wait counts in its stage.
- Codex agent durations, unless Codex reports one per agent.
