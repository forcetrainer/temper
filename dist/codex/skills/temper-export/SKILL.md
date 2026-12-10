---
name: temper-export
description: "Bundle finished temper run records into one local file you can choose to send. Shows exactly what the bundle contains first; writes only after you confirm. Nothing is uploaded; merge commits are read from GitHub with `gh pr view` unless you pass `--no-gh`."
---

# export

You are helping the user make a shareable bundle of temper's run records. Speak plainly (X4). Let SKILL_DIR be the folder containing this SKILL.md. All the work is done by temper's `temper_record.py export` command. Its command is `python3 "$SKILL_DIR/../../scripts/temper_record.py" export`. Nothing is uploaded: the command only writes a local file, and the user decides whether to send it. It does read from GitHub: it looks up each run's merge commit with `gh pr view`, unless `--no-gh` is passed (then `merged` stays unknown).

## Steps

1. Ask the user two things:
   - Which runs: all compacted runs, specific run ids, or runs since a date (`YYYY-MM-DD`)?
   - Whether it may read merge commits from GitHub (`gh pr view`), or should stay offline with `--no-gh`.
   - Whether to strip finding summaries, and whether to strip file paths. Stripping summaries keeps only counts, flags, shas and known values. Stripping paths replaces each path with a hash.
2. Run the dry run with their choices, using the same options for every run:
   - all compacted runs: `python3 "$SKILL_DIR/../../scripts/temper_record.py" export --dry-run`
   - specific runs: `python3 "$SKILL_DIR/../../scripts/temper_record.py" export <run id> [<run id> ...] --dry-run`
   - since a date: `python3 "$SKILL_DIR/../../scripts/temper_record.py" export --since <date> --dry-run`
   - add `--strip-summaries` and/or `--strip-paths` when asked, and `--no-gh` to skip the GitHub lookup.
3. Show the user the dry run output in plain words. Say what it contains: how many runs and lines, which runs, and the fields. Include the sample lines. Always say what stays identifying, even with stripping on: the PR numbers, merge shas, commit shas and issue numbers. Use the "Still identifying" line the command prints, and do not leave it out. If it says some runs were not included (no `run.jsonl` yet), say so and tell the user to run `temper_record.py compact <run id>` on them first. If it says `merged` is unknown, say that and give the fix it names.
4. Ask the user to confirm. Do not write anything until they say yes.
5. On confirmation, run the same command again without `--dry-run`. Add `--out <file>` only if the user asked for a specific file. If the command refuses, give the user the fix it prints and do not work around it.
6. Tell the user the file it wrote and that it is on this machine only. Nothing was uploaded or sent. If they want to share it, they send the file themselves. Then offer to show the next step.
