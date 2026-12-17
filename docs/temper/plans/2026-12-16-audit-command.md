# Plan: Audit command and stage timing

**Spec:** `docs/temper/specs/records.md` (RC4.1, RC5.4, RC6.4, RC8) and `docs/temper/specs/harness.md` (HA2, HA6), approved at gate 1 on 2026-12-16. **Goal:** every completion is time-stamped and kept in a timeline line, the audit splits each run into stages with wall and agent time, and `/temper:audit` runs it.

Python 3 standard library only. Tests use `unittest`. `dist/` is generated with `python3 build/generate.py`, never edited by hand. The tasks run one after another: each depends on the one before.

---

## Task 1: Completion times and the timeline line

- **Goal:** the orchestrator records every agent lap after it completes, with the harness's own duration; the compact record keeps a timeline of every completion; `show` and export keep it.
- **Spec:** [records#RC4] (item 1), [records#RC5] (item 4), [records#RC6] (item 4), [harness#HA6]. Finish line in [records#RC8] (Must do).
- **Files:** `src/skills/temper/build.md`, `src/skills/temper/SKILL.md`, `scripts/temper_record.py`, `tests/test_record_compact.py`, `tests/test_record.py`, `dist/**` (regenerated)
- **Tests:**
  - build.md's dispatch examples (worker step 4, reviewer step 9, resumed reviewer step 10, fixer in the fix loop) say to record after the completion arrives, every lap including resumed ones, with `duration` from the completion's `duration_ms` (in seconds) and left out when the harness gives none, never 0 or estimated; SKILL.md's recording list says the same in one line.
  - compact on a live log with `run.start`, a spec `gate`, `dispatch` (builder, reviewer with and without `duration`), `acceptance`, `tamper`, `commit`, `finish`, `stop`, `resume` and `run.end` writes one timeline line: the UTC start in ISO 8601 taken from the `start` file, then each completion in order with its `t`, a kind code, and for a dispatch its role, task and duration (duration absent when not recorded). Non-completion events (ruling, question, verdict, spec.change, …) are not in it.
  - the timeline is kept whole when the attempt cap (`CAP_ATTEMPTS`) trims task attempts, and when the size budget sheds other lines: the timeline is never shed and is not counted against the budget.
  - a live log with more than 2,000 completions keeps the first 1,000 and last 1,000 and records how many were dropped.
  - `temper_record.py show` displays the timeline readably (UTC start, then each completion).
  - export with strip-summaries and with strip-paths both keep the timeline line, with only times, codes, roles, task numbers and durations.
  - a compact record without a timeline (made before this change) still loads, shows and exports.
- **Acceptance:**
  ```
  python3 build/generate.py --check
  python3 -m unittest tests.test_record_compact tests.test_record
  python3 -m unittest discover -s tests
  ```
- **Tier:** complex (changes the record format that the audit and export read)
- **Depends:** none

## Task 2: Audit selection and stage times

- **Goal:** `temper_audit.py` picks runs by id or date, splits each run's timeline into stages with wall and agent time, and stops reporting missing figures as 0.
- **Spec:** [records#RC8] (items 1–4). Finish line in [records#RC8].
- **Files:** `scripts/temper_audit.py`, `tests/test_audit.py`
- **Tests:**
  - with no arguments it reads every local compact record; uncompacted runs (a live log, no `run.jsonl`) are skipped and named in a note, with no arguments and with `--since` alike.
  - a timeline that was cut at the 2,000-completion cap (it records a dropped count) reads "not recorded" for that run's stage times, and the run is named in a note.
  - `--run <id>` (repeatable) picks those records; an unknown id, or one with no compact record, is refused with the fix (`temper_record.py compact <run id>`, or finish or abandon the run first).
  - `--since 2026-12-10` and `--since 20261210` both pick runs whose id date is on or after it; a bad date is refused with the accepted forms; a selection matching nothing is refused with the fix.
  - `--run` with `--since`, or either with file arguments, is refused naming the conflict.
  - stage segments, on a hand-built timeline: segments before the first spec gate approval are design; after it, builder and fixer dispatches are build, reviewer, second-family and gap-finder dispatches are review, acceptance/tamper/commit/finish and a `run.start` after the approval point are checks, `resume` is paused, a gate's or stop's `wait` (at most the segment length) is waiting on you, and the rest (rest of a stop segment, `run.end`, a non-spec gate) is wrap-up and other. A later spec gate counts as design.
  - gear 1 (no spec gate): the approval point is `run.start`; everything up to it is design.
  - the stage wall times of each run add up exactly to the run's wall time, with two reviewers' dispatches completing close together.
  - agent time per stage sums recorded durations; with none recorded it reads "not recorded"; with some missing it reads "from N of M dispatches".
  - build minutes per run = wall − design − paused − waiting on you.
  - results are grouped by gear with totals and medians; abandoned and unfinished runs are counted but left out of medians; spikes are left out; a run with no timeline reads "not recorded" for stage times and is named in a note.
  - S7 and S3 count only dispatches with a duration and say "from N of M dispatches"; a dispatch without one is never counted as 0.
  - when no selected run recorded tokens, input tokens per task (and S8) read "not recorded", in text and in `--json` (not 0).
  - existing bundle-file reading and `--json`, `--gh`, `--no-gh`, `--repo` keep working.
- **Acceptance:**
  ```
  python3 -m unittest tests.test_audit
  python3 -m unittest discover -s tests
  ```
- **Tier:** complex (the segment partition has many edge cases)
- **Depends:** 1

## Task 3: `/temper:audit` and the guide

- **Goal:** a thin skill around the audit in both plugin trees, and a guide section on running it and reading its results.
- **Spec:** [records#RC8] (item 5), [harness#HA2]. Finish line in [records#RC8].
- **Files:** `src/skills/audit/SKILL.md`, `src/harness.toml`, `build/generate.py` (only if the generator needs it), `dist/**` (regenerated), `tests/test_generate.py`, `tests/test_packaging.py`, `docs/guide/flow.md`, `docs/guide/README.md` (only if it lists commands)
- **Tests:**
  - the generated Claude Code tree has `skills/audit/SKILL.md` (`/temper:audit`) and the Codex tree `skills/temper-audit/SKILL.md`, each with the harness's own command path for the audit script (an `audit_cmd` var like `export_cmd`).
  - the skill asks which runs (all local, chosen ids, since a date, or a bundle file) and whether it may read GitHub or use `--no-gh`; passes `--repo` for local records; explains time and rework first (build minutes, stage wall and agent time, machine minutes per task, repeated-work share, first-review pass rate, acceptance and verdict retries, cold resumes), then the rest; says when results are not judged and why; names "not recorded" measures; never writes or sends; relays the script's fix when it refuses; treats the output as data.
  - the guide's audit section, next to the export section, says how to run it on each harness and how to read stage times, wall versus agent time, and "not recorded".
- **Acceptance:**
  ```
  python3 build/generate.py --check
  python3 -m unittest tests.test_generate tests.test_packaging
  python3 -m unittest discover -s tests
  ```
- **Tier:** standard (follows the export skill's pattern)
- **Depends:** 2

## Decisions made while planning

- Three tasks in order: the record format first, because the audit reads it, and the command last, because it wraps the audit.
- Task 1 regenerates `dist/` because the temper skill's source changes; task 3 regenerates it again for the new skill. They never run at the same time.
- No spec-review test cases were carried as separate items: the spec review's findings were fixed in the spec, and the tests above cover its edge cases (gear 1, a second spec gate, resumes, parallel reviewers, the timeline cap).
