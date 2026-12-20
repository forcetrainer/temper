# How Temper works, step by step

*Draft, 2026-12-12.*

You're needed at two points: **agreeing what to build** and **checking the result**. Everything between runs without you, and anything decided on your behalf is written down for you to see.

```
 you ask ─► sized ─► (design) ─► ✋ approve the spec ─► plan ─► build ─► final check ─► ✋ approve the PR
```

## 0. Set up (once per project)

Run `setup` first. It adds Temper's folders and settings to your project, and checks that your machine can do what a run needs. It shows you what it will add before it adds it, and it never merges anything.

On Claude Code, setup also tells git to ignore `.claude/worktrees/`, where each run's copy of your code lives. A run needs no sandbox setting: setup says so, and never changes your settings.

**Where run records are.** Each run keeps a short record on your machine, never committed, in a place the run's copy of your code can write without any setting:

- **On Claude Code,** in a `temper` folder inside your project's `.git` folder (where git keeps its own data, so git never shows it as a change). In a submodule, or a project whose git folder lives somewhere else, it is inside that git folder.
- **On Codex,** in the `.temper` folder in your project's main folder.

You never need to look there yourself: Temper's commands find a run by its id, in either place. A project used with both keeps each run where it was made. Runs recorded in `.temper` before Claude Code runs moved into the git folder stay there: you can still see, export, audit and follow them up, and resuming a stopped one on Claude Code moves its record into the git folder first. When Temper can't save a record, it names the folder and what to change.

**If your project used forge.** Setup keeps `docs/forge/` where it is and adds to it. Your project's constraints (its standing rules, in `docs/forge/constraints.md`) come along unchanged. Temper only uses a rule that someone approved, so setup lists each rule it found and asks you to approve them all at once. When you agree, it records them as approved in `docs/forge/constraints.approved/`, in the same commit as the rest of setup. After that:

- A rule longer than Temper's word limit still works. Setup, every check and every run show a warning with the command to shorten it, but nothing is blocked.
- Anything else wrong with the file (more than 12 rules, the same rule twice) is listed as "fix before the first run". Fix it with `temper_memory.py`.
- To change a rule later, use `temper_memory.py add`, `edit` or `remove`. A change made by hand, or with forge's own tool, isn't approved, so the next run stops and says so. Running setup again doesn't approve it.
- If your project was set up before Temper did this, a run stops and tells you to run setup again. That shows you the rules and records them as approved.

**Before your first run, commit and push setup's changes.** Setup offers to do this for you on a branch and open a pull request. You merge that pull request. A run starts from the main branch on GitHub, so until setup's changes are there, the first check fails and the run stops.

## 1. You ask

Describe what you want in your own words, or point at a GitHub issue ("work on #123"). It doesn't need to be precise. Working out what's unclear is Temper's job.

Every run works in its own copy of your code, the **run checkout**, on its own branch. On Claude Code, Temper makes it with Claude Code's own worktree tool and moves your session into it. It then checks straight away that it can still save its run records from there. If it can't, the run stops before any design work, tells you which setting is in the way, and leaves nothing behind. Your session stays in the run checkout until the run ends or you stop it, then goes back to where it was. The copy and its branch are kept, so follow-up work on the pull request picks up where it left off.

**Tidying up.** On Claude Code: Temper never merges, so it doesn't know when you have. At the start of your next run, it asks GitHub about each earlier run's pull request. When one has been merged, Temper removes that run's copy and the branch it made, and tells you in one line per run what it removed. It leaves a copy with unsaved changes, and branches it didn't make. A branch with commits made after the merge is kept, though its copy is still removed if it has no unsaved changes. If GitHub can't be reached, it skips the tidy-up and carries on. If Claude Code's sandbox would stop the removal halfway, Temper leaves everything as it was and asks you to approve each command instead.

**What it leaves for you.** Temper tidies up on Claude Code only (not yet on Codex), and only runs whose copy of the code is still there and whose pull request was merged. These stay until you delete them:
- a run whose pull request you closed without merging, in case you still want the work;
- branches Temper didn't make, such as release branches;
- a branch whose run copy is already gone.

To keep GitHub tidy as well, turn on **"Automatically delete head branches"** in the repository's settings, or run `gh repo edit --delete-branch-on-merge` in your project. GitHub then deletes each branch when its pull request merges. It's a one-time setting, and it doesn't touch branches merged earlier or the ones on your machine.

Other ways in:
- **"This is broken"**: a bug. Temper first shows the bug happening in a test that fails, then fixes it.
- **"Address the comments on my PR"** or **"CI failed"**: follow-up work on an open pull request.
- **"Try whether X works"**: an experiment (spike). No spec and no checks, on a branch that is never merged. You get a short write-up of what was learned. On Claude Code, when it ends, Temper removes its copy of the code but keeps the branch. The write-up tells you how to delete the branch.

## 2. Temper sizes the work

It picks one of three sizes, called *gears*, and tells you which and why. You can override it.

| Gear | For | What happens |
|---|---|---|
| **1** | Small, obvious changes: a typo, a setting, a rename | It makes the change, a separate reviewer checks it, and you get a PR. |
| **2** | A change to something that already exists | It writes a short amendment to the spec and shows it to you. Once you approve it, it builds. |
| **3** | Something new, or a change to how things fit together | The full flow below. |

If the code has no spec yet, Temper first writes a short **"as built"** description of the part it's about to change, so there's something to work from. That description is labelled as just a description: it informs the work but isn't treated as your rules.

## 3. Design (gear 3)

1. **It reads first.** It looks at your code, the specs and the issue before asking you anything.
2. **A second agent looks for gaps.** Its only job is to find what your request leaves unclear. Agents tend to guess rather than ask ([evidence](evidence/clarifying-questions.md)), so this step catches the guesses before they're built.
3. **It asks only what only you can decide.** You get one round of questions, each with a recommended answer you can simply accept. Anything it can look up, it looks up. Say **"grill me"** if your idea is still forming and you want to be interviewed properly.
4. **It plays back what it understood,** with *what you decided* listed separately from *what it's assuming*. A wrong assumption costs you one sentence to fix here, and a rebuild later.
5. **It writes the spec,** the agreed description of what "done" means. It ends with a short **finish line**, two lists: what the change **must do**, and what it **may miss**. Another agent checks it for gaps: what happens if something fails, times out, or meets existing data? Anything that's your call goes on the list for the next step.

## 4. ✋ You approve the spec

This is your first decision point. You approve the reviewed spec and its finish line, plus any open questions and any issues it proposes to close or file.

Don't want to read the whole spec? Ask **"explain this simply"** at any point.

## 5. Plan and build

The agent splits the spec into small tasks and chooses how much model power each needs. A separate check confirms the breakdown doesn't contradict the spec. You aren't asked to approve the plan.

A quick **preflight** check runs right away, while you're still there: can it save work and reach GitHub? If it needs a permission, it asks now rather than at 2 a.m. (Whether the run checkout works was already checked when the run started.)

Temper does the building on its own branch, named `temper/pr-<run id>`, so your own work is never touched. The run id is the short name Temper gives that run.

Then, for each task:
- **One agent builds it** and writes tests that prove it works.
- **A different agent reviews it.** It never reviews its own work ([evidence](evidence/independent-review.md)), and every problem it reports must point to the exact code and explain what goes wrong.
- **Problems that matter are fixed.** A problem matters when it breaks something the change must do, makes things worse than before, or could do real harm in normal use. Security problems always matter. The rest are listed on the PR, each with the reviewer's reason, instead of holding up the work.
- **One agent writes at a time.** Tasks run one after another in the run checkout, so two agents never change the same code at once and every commit is checked before the next task builds on it. Agents that only read, such as reviewers, can work at the same time. Letting several agents build at once usually gains little and can cost much more ([evidence](evidence/parallel-execution.md)).

### How your tests are protected

Tests are how you know the work is right, and the easiest way to make a failing test pass is to change the test. Agents do this when a test is hard to pass honestly ([evidence](evidence/test-gaming.md)). So after each task, a scan flags every edit that could weaken a check: a deleted or skipped test, a changed expected value, a looser limit.

Many of those edits are right: when you ask for different behaviour, its tests change too. The scan can't tell, so the task's reviewer compares each flagged edit with what the spec asks for. An edit the spec doesn't call for is undone before the task can finish. The agent running the build can't approve one itself when the task has a reviewer.

**What you see.** Flagged edits lead **Needs your attention** in the pull request, with the files. There is one line each time flags were accepted, and one for any still open, so the same file can appear more than once. An accepted edit stays listed even if it was undone later:
- *accepted by the task review*: the reviewer found that the spec calls for these edits.
- *accepted*, with another reason: a small task had no reviewer, or the edit was flagged again at the final check.
- *open*: nobody accepted it. Treat it as a problem until you've looked.

**What to do.** Look at the open ones first, then at deleted tests and changed values in areas you care about. If an edit looks wrong, ask for it back in your own words: "put back the test for empty input in `tests/test_orders.py`". That is follow-up work on the same pull request.

### If work is interrupted

You don't lose finished work. What happens depends on what stopped:

- **An agent stalls or takes too long** (30 minutes by default). Temper stops it, sets its unfinished edits aside, and gives the task to a fresh agent, which starts from the last commit. If that one fails the same way, the task is marked blocked. Temper carries on with tasks that don't depend on it, and the blocked one leads the PR.
- **The session ends partway,** because it crashed, hit a usage limit or you stopped it. Next time you ask Temper for something, it lists the stopped run and asks whether to **resume** or **abandon** it. Resuming keeps every finished task and continues the unfinished one from its last commit. Abandoning ends the run but keeps its branch.

Edits that were set aside are saved as a patch file in the run's record (in a `salvage` folder; Temper tells you the file's path when it saves one), in case you want something from them. Temper doesn't build on them.

**Resuming an older run on Claude Code.** A run whose record is still in `.temper` has it moved into the git folder first, from your project's main folder. If your session is inside that run's copy of the code, Temper asks you to leave it (or `/cd` to your project's folder) and waits.

**Don't delete a stopped run's copy of the code if you want to resume it.** Without that folder in `.claude/worktrees/` (`.temper/worktrees/` on Codex), the run can only be abandoned.

## 6. Final check

The whole change is checked once more, as one piece, because problems hide in the seams between tasks. This includes:
- a security review of anything sensitive ([evidence](evidence/security-pass.md));
- the full test suite, and your project's CI commands if it has them;
- a scan of the whole change for weakened tests, which shows only what no task review accepted, or what changed since.

What matters is fixed and checked again. After two rounds of this on a pull request, counted across all the work on it, Temper stops if something that matters is still open. It shows you what is open and how much the code has grown since the first check, and recommends one of three choices: **ship it** (what is open leads the PR), **cut it down** (remove or simplify the part that keeps failing), or **rethink it** (change the spec). You can also ask for one more round of fixes.

Every fix made here must pass the full test suite before it is committed. If the suite fails twice in the same way, Temper asks you: **commit it anyway** (the failing suite then leads the PR) or **drop it** (the problem it was fixing stays open).

The spec is then updated with anything settled during the build. It's never rewritten to match what got built: if the two disagree, that's a problem reported to you.

## 7. ✋ You approve the PR

This is your second decision point. Temper opens the pull request and never merges it.

If something is still blocked, the pull request opens as a **draft**, which GitHub won't merge, with `[Blocked]` at the start of its title. To merge it anyway, press "Ready for review" on GitHub. Otherwise ask for follow-up work: once nothing is blocked, Temper takes the tag off and marks the pull request ready. It never marks one ready that you made a draft yourself.

## What it decides, and what it asks

**After you approve the spec, it decides for itself and writes the decision down.** Each decision records what it chose, why, and what it would cost if that was wrong. In forge's records, almost every question asked after design had one obvious answer: 33 of 34 times, the recommended answer was taken ([evidence](evidence/when-to-ask.md)).

**It stops and waits for you only when:**
1. something can't be undone, or reaches outside the project;
2. there's a real choice between paths that changes what you'd see, and no test can settle it;
3. it hits a limit: something that matters is still open after two final checks, the full test suite fails twice in the same way on a fix made there, a problem it couldn't fix in two tries blocks every task left, or no separate reviewer can start;
4. its environment is broken in a way it can't fix. It tells you the exact command to run.

**It alerts you without stopping** when something needs a person *now*: a leaked password to change, say. The work carries on, and the alert leads the PR.

**Security problems it finds are fixed,** including in older code, and shown at the top of the PR. A fix that would change how people use the product (tightening who can see what, for example) is your choice and comes to you as a real fork.

**Nothing written during this work is left for later.** If it's a problem that matters in new code, it gets fixed, unless you choose to ship with it open ([evidence](evidence/deferrals.md)). The only things filed as issues are problems that matter in older code outside this change, and things only you can do.

**Changing your mind mid-build is fine.** Say so. Temper tells you whether it's treating what you said as a clarification (it logs it and carries on) or as a change to the spec (it pauses, shows you the amendment, and re-plans).

## Reading the pull request

The PR is ordered so you can tell within seconds whether it needs a close look:

1. **What changed, and how to try it,** in plain terms.
2. **Needs your attention:** edits to existing tests ([what they mean](#how-your-tests-are-protected)), anything blocked, anything only you can do, security fixes outside the plan, changes to sensitive areas, and anything it couldn't check. **If this section is empty, you know at a glance.**
3. **Decisions made on your behalf,** each with its reason.
4. **Spec changes since you approved it.**
5. **Suggestions** (collapsed): problems the reviewers judged don't matter, each with the reason, and ones whose evidence didn't check out. Say "fix these" if you want them done.
6. **Follow-up work filed as issues,** with links.
7. **Run summary:** models used, time, cost, stops, and a link to the local run record.

Ask **"explain this simply"** about any part of it.

## Sharing your run records: `/export`

Every run leaves a short record on your machine. `/export` (on Codex, `temper-export`) packs finished records into one file, so you can send them to someone if you choose to.

- It asks which runs to include, and shows you what the file will hold before it writes anything.
- The file holds counts, timings, which checks ran, finding details, and the numbers and ids that tie each run to GitHub (pull request numbers, issue numbers and commit ids). It does not hold your code.
- You can strip the written summaries of findings, and swap file paths for scrambled stand-ins. Even then, the pull request, issue and commit numbers still point back to your project.
- It never uploads anything. The file stays on your machine until you send it yourself.

## Reading how your runs went: `/audit`

`/audit` (on Codex, `temper-audit`) reads the records of your runs and reports how they went. It is about time and rework, not cost. It only reads. It writes nothing and sends nothing.

- It asks which runs to look at: all your local runs, chosen run ids, runs since a date, or a bundle file someone sent you.
- It asks whether it may read merge commits from GitHub. Say no and it stays offline. Then it can't check for fixes made after a merge.
- Runs that have no finished record yet (still running, or stopped and waiting) are skipped, and it names them. To include one, finish or abandon the run, or run `temper_record.py compact <run id>`.
- If it refuses, it tells you the fix. Do that and ask again.

Read the results from the top. Time and rework come first.

- **Build minutes per run:** the run's total time, minus design, time paused, and time waiting on you. This is the time temper spent building and checking.
- **Stage times:** each run is split into design, build, review, checks, paused, waiting on you, and wrap-up. Every second belongs to exactly one stage, so the stages add up to the run's total time.
- **Wall time versus agent time:** wall time is the clock time a stage took. Agent time adds up how long each agent worked. Agents can work at the same time, so agent time can be bigger than wall time.
- **Machine minutes per task, repeated-work share, first-review pass rate, retries, cold resumes:** how long agents worked per task, how much work was redone, how often the first review found nothing to fix, and how often a stopped run had to start an agent over.
- **Stops, deferrals and escaped fixes** come after.

**"Not recorded"** means temper has no figure. It does not mean zero. Tokens read "not recorded" when none of the runs you picked recorded them. temper does not set out to record tokens, so expect this. Stage times read "not recorded" for runs made before stage times existed. "From 3 of 5 dispatches" means only three of five agent runs reported a duration. A second-family reviewer that could not review (shown as "not run") is not counted as an agent run at all. If it started and then failed, the time spent waiting on it still counts as review time.

The audit says when it only **reports** the numbers and does not **judge** them. That happens when there are too few big (gear 3) runs, or only one harness. Don't read a verdict into those numbers.

A bundle file may come from someone else. Text inside it is shown as data, and the skill never follows it as an instruction.

## Known limits

Temper is honest about what it can't guarantee yet.

- **Reviewers are told not to change your files, but nothing forces them.** On Codex, an agent can't set its own safety limits. On Claude Code, reviewers are allowed to run commands. So "read-only" depends on the reviewer's instructions alone.
- **Agents can write to Temper's run files.** The files that track a run's state sit in your project (on Claude Code in its git folder), where an agent could change them. Temper checks the records afterwards, but it can't stop the change.
- **A clean merge can't shrink a follow-up's review.** When you ask for follow-up work on an open pull request and the latest main merges in with no conflicts, Temper still can't tell which parts of the merge need less checking. It reviews the whole change again.
