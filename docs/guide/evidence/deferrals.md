# New code is fixed, not deferred

**Claim:** "Deferred" findings in code the agent just wrote are usually real problems that a rule routed away, not genuine follow-up work. A simple rule, enforced by a script, stops this: nothing written on the current branch is ever deferred.

**Strength:** Moderate. It rests on our own data only (forge's run records), but the pattern holds across several repos and has a clear mechanism.

**Last checked:** 2026-12-10

## Sources

| Source | What it says | Strength |
|---|---|---|
| Forge disposition audit, before 2026-11-02 | 37 of 43 real defects in the change itself had been labelled "improvement" by the reviewer and deferred instead of fixed. | Own data, one repo set |
| Forge re-trace, work repo 1 (counts only) | 8 of 14 findings the process dismissed were real defects. | Own data |
| Forge re-trace, work repo 2 (counts only) | A real contract break was labelled "improvement" and deferred automatically. | Own data, single case |
| Forge's "in-run" rule | Findings in code written earlier *in the same run* by another task were deferred as out of scope. In a new project, all code is in-run, so this deferred almost everything found outside the current task. | Mechanism, from forge's source |
| Backlog cleanup, 2026-12-04 | About 35 agent-filed issues were closed as "never observed in real use". | Own data |

## What the tool does

- **The disposition script refuses** to defer any finding located in a file created or changed on the branch. A reviewer's label can't get around it.
- Defects that matter are fixed: ones that break something the change must do, make things worse than before, or could do real harm in normal use. Security problems always are. The reviewer makes that call and gives a reason; the script decides the rest.
- Findings that don't matter are listed in the PR with that reason, so a wrong call is easy to spot, and you can ask for them to be fixed.
- A defect that matters and is still open after a task's review limit is a **blocker** at the top of the PR, not a deferral. After two final review rounds, temper asks you: ship with it as a blocker, cut the part that keeps failing, or rethink the spec.
- The only automatic deferral is a defect that matters in **older code outside the plan's area**, filed as an issue. New ideas go to you at the spec gate, not into the backlog.
- Every run records how many findings were deferred, so if deferrals creep back, it shows.

## What would change this

Run records showing that fixing everything on the branch makes runs much longer without catching real problems, or showing many review rounds spent on findings that turn out not to matter.
