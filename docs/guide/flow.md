# How temper works, step by step

*Draft, 2026-12-10.*

You're needed at two points: **agreeing what to build** and **checking the result**. Everything between runs without you, and anything decided on your behalf is written down for you to see.

```
 you ask ─► sized ─► (design) ─► ✋ approve the spec ─► plan ─► build ─► final check ─► ✋ approve the PR
```

## 1. You ask

Describe what you want in your own words, or point at a GitHub issue ("work on #123"). It doesn't need to be precise. Working out what's unclear is temper's job.

Other ways in:
- **"This is broken"**: a bug. Temper first shows the bug happening in a test that fails, then fixes it.
- **"Address the comments on my PR"** or **"CI failed"**: follow-up work on an open pull request.
- **"Try whether X works"**: an experiment (spike). No spec and no checks, on a branch that is never merged. You get a short write-up of what was learned.

## 2. Temper sizes the work

It picks one of three sizes, called *gears*, and tells you which and why. You can override it.

| Gear | For | What happens |
|---|---|---|
| **1** | Small, obvious changes: a typo, a setting, a rename | It makes the change, a separate reviewer checks it, and you get a PR. |
| **2** | A change to something that already exists | It writes a short amendment to the spec and shows it to you. Once you approve it, it builds. |
| **3** | Something new, or a change to how things fit together | The full flow below. |

If the code has no spec yet, temper first writes a short **"as built"** description of the part it's about to change, so there's something to work from. That description is labelled as just a description: it informs the work but isn't treated as your rules.

## 3. Design (gear 3)

1. **It reads first.** It looks at your code, the specs and the issue before asking you anything.
2. **A second agent looks for gaps.** Its only job is to find what your request leaves unclear. Agents tend to guess rather than ask ([evidence](evidence/clarifying-questions.md)), so this step catches the guesses before they're built.
3. **It asks only what only you can decide.** You get one round of questions, each with a recommended answer you can simply accept. Anything it can look up, it looks up. Say **"grill me"** if your idea is still forming and you want to be interviewed properly.
4. **It plays back what it understood,** with *what you decided* listed separately from *what it's assuming*. A wrong assumption costs you one sentence to fix here, and a rebuild later.
5. **It writes the spec,** the agreed description of what "done" means, and another agent checks it for gaps: what happens if something fails, times out, or meets existing data? Anything that's your call goes on the list for the next step.

## 4. ✋ You approve the spec

This is your first decision point. You approve the reviewed spec, plus any open questions and any issues it proposes to close or file.

Don't want to read the whole spec? Ask **"explain this simply"** at any point.

## 5. Plan and build

The agent splits the spec into small tasks and chooses how much model power each needs. A separate check confirms the breakdown doesn't contradict the spec. You aren't asked to approve the plan.

A quick **preflight** check runs right away, while you're still there: can it save work and reach GitHub? If it needs a permission, it asks now rather than at 2 a.m.

Then, for each task:
- **One agent builds it** and writes tests that prove it works.
- **A different agent reviews it.** It never reviews its own work ([evidence](evidence/independent-review.md)), and every problem it reports must point to the exact code and explain what goes wrong.
- **Real problems are fixed.** Style and test-polish suggestions are saved for the PR instead of holding up the work.
- **Independent tasks run side by side,** up to three at once ([evidence](evidence/parallel-execution.md)).

## 6. Final check

The whole change is checked once more, as one piece, because problems hide in the seams between tasks. This includes:
- a security review of anything sensitive ([evidence](evidence/security-pass.md));
- the full test suite, and your project's CI commands if it has them;
- a scan for tests that were weakened or skipped ([evidence](evidence/test-gaming.md)).

The spec is then updated with anything settled during the build. It's never rewritten to match what got built: if the two disagree, that's a problem reported to you.

## 7. ✋ You approve the PR

This is your second decision point. Temper opens the pull request and never merges it.

## What it decides, and what it asks

**After you approve the spec, it decides for itself and writes the decision down.** Each decision records what it chose, why, and what it would cost if that was wrong. In forge's records, almost every question asked after design had one obvious answer: 33 of 34 times, the recommended answer was taken ([evidence](evidence/when-to-ask.md)).

**It stops and waits for you only when:**
1. something can't be undone, or reaches outside the project;
2. there's a real choice between paths that changes what you'd see, and no test can settle it;
3. it hits a limit, such as a problem it couldn't fix in two tries that blocks the next task;
4. its environment is broken in a way it can't fix. It tells you the exact command to run.

**It alerts you without stopping** when something needs a person *now*: a leaked password to change, say. The work carries on, and the alert leads the PR.

**Security problems it finds are fixed,** including in older code, and shown at the top of the PR. A fix that would change how people use the product (tightening who can see what, for example) is your choice and comes to you as a real fork.

**Nothing written during this work is left for later.** If it's a real problem in new code, it gets fixed ([evidence](evidence/deferrals.md)). The only things filed as issues are real problems in older code outside this change, and things only you can do.

**Changing your mind mid-build is fine.** Say so. Temper tells you whether it's treating what you said as a clarification (it logs it and carries on) or as a change to the spec (it pauses, shows you the amendment, and re-plans).

## Reading the pull request

The PR is ordered so you can tell within seconds whether it needs a close look:

1. **What changed, and how to try it,** in plain terms.
2. **Needs your attention:** anything blocked, anything only you can do, security fixes outside the plan, changes to sensitive areas, and anything it couldn't check. **If this section is empty, you know at a glance.**
3. **Decisions made on your behalf,** each with its reason.
4. **Spec changes since you approved it.**
5. **Suggestions** (collapsed): style and test polish. Say "fix these" if you want them done.
6. **Follow-up work filed as issues,** with links.
7. **Run summary:** models used, time, cost, stops, and a link to the local run record.

Ask **"explain this simply"** about any part of it.
