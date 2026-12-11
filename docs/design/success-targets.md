# Success targets (draft, 2026-12-10)

**Status: draft for the user's approval.** These targets are set before building so the results can't be chosen afterwards. Each is measured from the successor's local run records (and exported records from others) and compared against forge's figures in `../audit/work/run-evidence.md`.

## When we judge

After the first **10 gear-3 runs**, across at least 2 repos and both harnesses. Before then, the numbers are reported but not judged.

## Quality guards (must hold, or the speed results don't count)

| # | Measure | Forge baseline | Target |
|---|---|---|---|
| Q1 | **Escaped defects:** confirmed follow-up fixes within 30 days touching lines the run wrote (fix word in subject, attributed by `git blame`, hand-checked) | **0.37 per merge** (46 fixes / 126 runs, 13 personal repos; 95% CI ≈ 0.27–0.49); 28% of runs had at least one; high+medium 0.28 per merge. Likely an undercount. Medium-low confidence. `../audit/work/escaped-defects.md` | No worse than forge, compared **repo by repo** (rates range 0–0.6), plus the pooled figure |
| Q2 | Share of acted-on review findings that were real defects | 60% (197 of 330) | ≥ 80% |
| Q3 | Findings deferred from code written on the branch | Common; the main pain point | 0 (enforced by the script, so this checks that the script works) |
| Q4 | High-severity defects that reach the PR unflagged | Not measured | 0 known |

## Speed and cost

| # | Measure | Forge baseline | Target |
|---|---|---|---|
| S1 | **Stops after gate 1, per run** | 80 of 86 post-design questions had one clear answer or were mechanical; 11 task-level escalations | ≤ 1 per run on average, and ≥ 80% of stops are real forks or a broken environment |
| S2 | Hours runs sit idle waiting on the user after gate 1 | 104 h idle against 90 h of machine time (Codex, 7 repos) | Idle time below machine time, at a run-weighted median |
| S3 | Share of machine time spent on repeated work | 44% | ≤ 25% |
| S4 | Machine time lost to cold restarts | 12.9% | ≤ 2% |
| S5 | Verdict-validation retries | 104 dispatches, 5.3% of machine time | ≤ 1% of machine time |
| S6 | First-review pass rate | 30% (Codex); 60% (Claude, 4ogs) | ≥ 50% on Codex, and no worse on Claude |
| S7 | Machine minutes per task | About 27 (#160) | ≤ 20 |
| S8 | Input tokens per task | From `run-evidence.md` | 30% lower |
| S9 | ~~Parallel speedup per gear-3 plan~~ **Dropped 2026-12-10** (tasks run serially; no speedup is measured) | Not applicable (serial) | Dropped |

## Usage signals (no target; watched)

- How often spike mode, "grill me" and explanations are used.
- Assumptions corrected at the playback and at gate 1; gap-finder findings per run.
- The share of runs by gear, and how often gears are escalated.

## Logging needed to measure Q1 the same way

The merged commit ID per run; `Temper-Run` and `Temper-Task` trailers on every commit; the lines each run added (derivable from the trailers); a `Fixes-Run` trailer on later temper fixes (who found a bug is inferred from the fixing commit); the merged commit, resolved from the PR number by `export` or the audit tool; finding severity; the tool version.

## Caveats

- **Models change between forge's runs and ours,** so some gains or losses will come from the model, not the process. Where we can, compare like-sized plans on the same model family.
- Forge's baselines are floors in places (receipts kept only the last attempt), so forge looks better than it was on S1, S3 and S5.
- Exported records from other users are self-selected.
- Forge's post-2026-11-02 runs mostly haven't completed their 30-day window. Re-measure the forge baseline after 2027-01-10.
- If a quality guard fails, the fix comes before any speed claim in the guide.
