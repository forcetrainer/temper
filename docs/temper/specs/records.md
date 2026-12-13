# records

**Owns:** live log, compact run record, event schema, export. **Paths:** `scripts/temper_record.py`, `scripts/temper_audit.py`, `schemas/event.json`, `src/skills/export/**`.
**Links:** [build](build.md), [review](review.md), [flow](flow.md), [index](index.md) (X1–X5).

## RC1. Purpose

Answer later, without transcripts: where time and tokens went, what stopped and why, what was decided, what review found and what happened to it, and how this compares with forge's baselines (`success-targets.md`).

## RC2. Storage

1. Everything is under `.temper/runs/<run id>/` at the **main checkout root** (resolved from `git rev-parse --git-common-dir`, never inside a worktree), so removing worktrees never removes records. A run's checkout is at `<root>/.claude/worktrees/<run id>` (Claude Code) or `<root>/.temper/worktrees/<run id>` (Codex, and runs from before this change); a script that looks up a run's checkout tries both. Gitignored: `setup` adds the rule, and preflight stops (FL7.4) if it is missing. Never committed.
2. **Live log** `live.jsonl`: every event as it happens. Used for warm resume and crash recovery. Deleted when the run ends with a written compact record.
3. **Compact record** `run.jsonl`: written when the run ends: a PR opened, a spike complete, unfinished (no PR could be opened), or abandoned by the user. A stop leaves the live log in place so the run can resume ([build](build.md) BU8); it is compacted only when the run ends. Kept permanently, with the run's finding list `findings.jsonl` beside it: each finding with the reviewer's reason, read when a later run on the same PR renders the body. It is local and never exported.
4. Run id: `<yyyymmdd>-<slug>-<4 hex>`.
5. **Input files.** What the orchestrator writes for a script to read (events, the request, verdicts, fix lists, commit subjects, PR input) goes in the run's input folder, `<checkout>/.temper/input/<run id>/`, never straight into the run record: on Claude Code the session's file tool can't write outside the run checkout. Only scripts write to `.temper/runs/`. Each run has its own folder, so a follow-up in the same checkout never reads an earlier run's verdict or request. The folder is gitignored and goes when the checkout does, so a script copies what a later run needs (the PR input) into the run record. A run with input files already in its record still reads them there.

## RC3. Writing

1. Only through `temper_record.py append <run-id> <event-json | ->` (`-` reads the event from stdin), which validates against `schemas/event.json` and exits non-zero with the reason on an invalid event (X2).
2. Never recorded: command output, environment values, file contents, briefs, prompts, transcripts. Allowed: ids, counts, durations, paths, enum values, and short summaries (≤ 100 characters).
3. Every line carries `v` (schema version).

## RC4. Live-log events

Each: `t` (seconds since run start), `ev`, and `task` where relevant.
`explain` (where) · `grill` · `run.start` (gear, class, source, specs, base, harness and version, resolved models, preflight) · `plan` (path, tasks) · `gapfinder` · `question` (phase, recommended, answer, matched, wait) · `playback` (assumptions, corrected) · `gate` (which, wait, outcome) · `dispatch` (role, tier, model, effort, attempt, resumed, session id, duration, tokens in/out when reported, outcome) · `acceptance` (exit, duration, env failure) · `tamper` · `verdict` (findings: id, location, evidence ok, where, effect, severity, outcome, summary) · `ruling` · `stop` (condition, recommended, answer, matched, wait) · `alert` · `plan.amend` · `spec.change` · `commit` (sha, task) · `finish` (task) · `defer` (issue or staged) · `blocker` · `escalate` · `redirect` (classification) · `resume` (warm or cold, from) · `run.end` (outcome, PR number, merge-base, wall, machine, tokens, stops, rulings, deferrals).

## RC5. Compact record

Written by `temper_record.py compact`. Target 5–15 KB for an 8-task run.
1. One header line: run facts and totals.
2. One line per task: tier, model, and attempts as a list (role, duration, tokens, resumed, outcome); validation retries; tamper flags; whether it finished.
3. One line per finding.
4. One line per question, playback correction, gate, stop, alert, ruling, plan amendment, spec change, deferral, blocker, escalation and redirect.
Times are seconds from run start; defaults omitted; enum values short-coded. `temper_record.py show` expands a record for reading.

## RC6. Export

`temper export [run ids | --since <date>]` writes one bundle file of compact records.
1. Before writing, it shows what the bundle contains (runs, fields, sample lines).
2. Options: strip finding summaries; strip paths (replaced by stable hashes).
3. It never uploads or sends anything. The user sends the file.
4. The audit tool reads both local records and bundles.

## RC7. What makes later measurement possible

The commit trailers ([build](build.md) BU7.2) plus each record's PR number, merge-base and commit shas let escaped defects be counted the same way as forge's baseline. `export` and the audit tool resolve each PR's merge commit through `gh` when available and add it as `merged`. Who found a later bug is inferred from the fixing commit (a temper run or not), not recorded.
