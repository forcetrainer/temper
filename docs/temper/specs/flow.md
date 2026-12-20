# flow

**Owns:** intake, gears, design stage, gates, stop list, rulings, alerts, redirects, spike, bug path, PR follow-up, issues, PR body. **Paths:** `src/skills/**`, `!src/skills/setup/**`, `!src/skills/export/**`, `!src/skills/audit/**`, `src/agents/gap-finder*`, `scripts/temper_pr.py`.
**Links:** [build](build.md), [review](review.md), [docs-model](docs-model.md), [records](records.md), [harness](harness.md), [index](index.md) (X1–X5).

## FL1. Intake

1. Input is free text, an issue reference (`#123`), or a PR reference with "address comments" / "CI failed". An issue's body and comments become the request; the PR closes it with `Closes #N`.
2. temper classifies the request as **feature**, **bug**, **follow-up** (on an open PR) or **spike**, and states the class in one line.
3. **Gears** (feature and bug):
   - Gear 1: no specified behaviour changes (typo, setting, rename, docs, copy, dependency bump without API change).
   - Gear 2: behaviour changes inside a system that has an owning spec, or code with no spec (FL3).
   - Gear 3: a new system or architecture (new dependency, data store, integration or trust boundary), no plausible owning area, or a design that doesn't fit in a paragraph.
4. temper states the gear and a one-line reason and proceeds unless the user redirects. Gears only escalate during a run. Gear and escalations are recorded.
5. Every run gets its own branch and worktree from the current default-branch tip, except PR follow-ups (FL11), which are new runs on the PR's branch. The worktree is the **run checkout**.
   - **Claude Code, new run:** temper first fetches the remote (if that fails, the base is noted as possibly stale, as in [harness](harness.md) HA5). If the session is already inside a worktree, the run doesn't start there: when it is a stopped run's checkout, temper offers to resume that run (FL1.6); otherwise it names the fix (`ExitWorktree`, or `/cd <root>`) and waits. temper then makes the run checkout with the harness's own `EnterWorktree` tool, named for the run id; the tool puts it at `<root>/.claude/worktrees/<run id>` and moves the session into it. temper renames the branch the tool made to `temper/pr-<run id>` (spikes: `spike/<run id>`) and makes sure it starts at the default branch's tip on the remote (the local default branch when there is no remote), resetting the new branch to that tip when it doesn't (the `worktree.baseRef: head` setting bases it on local HEAD). Git can report that the rename failed only because the sandbox locks `.git/config`: when the branch does have its new name and `.git/config` holds no entry for the old one, nothing is left to fix, so temper records a ruling and carries on. Any other rename failure is a failed start (below).
   - **Run-checkout check (Claude Code):** right after entering, temper records its first event the way every record is written: the session's file tool writes the event file in the run's input folder ([records](records.md) RC2.5), then the record script saves it to the run record in the record folder ([records](records.md) RC2.1; on Claude Code `<root>/.git/temper-records/`, which a run checkout can write with no setting). This tests both writes a run depends on. If `EnterWorktree`, the rename, the reset or either write fails, the run stops before any design work (an environment stop, as FL7.4). The stop quotes the failing step's error and names its fix: for a refused file-tool write, the permission rule its error names; for a refused save, the record folder the script names missing from the sandbox's write roots; for `EnterWorktree`, what its error names. temper never changes settings (X3) and never falls back to another way of making the run checkout. A failed start leaves nothing behind, the one exception to FL1.6's `keep`: the session leaves with `ExitWorktree` and `remove` with `discard_changes` (nothing has been built there; if it still refuses, it leaves with `keep` and removes the checkout with git), temper deletes the branch `temper/pr-<run id>` (or `spike/<run id>`) if it still exists, and the run is ended as unfinished (its stop recorded when records can be written), so it is never offered as a stopped run.
   - **Codex:** unchanged for now. The run checkout is made with `git worktree add` at `<root>/.temper/worktrees/<run id>`, and the session's working directory does not change. FL1.6 and FL1.7 apply to Claude Code only.
6. **Leaving and re-entering the run checkout (Claude Code).** The session stays in the run checkout while the run is active, including while temper waits for the user at a gate or a stop (FL7). It leaves with `ExitWorktree` and `keep`, never `remove` (except after a failed start, FL1.5), so the worktree and branch stay for later work, only when the run ends (PR opened, spike complete, unfinished or abandoned) or the user stops it (FL9.3). A completed spike's checkout is then removed with git (not `ExitWorktree` and `remove`, which would delete the branch); its branch is kept (FL10). That removal fails the same way as cleanup's (FL1.7): a checkout with uncommitted changes is kept and named; a refused command goes through the harness's approval, then is named for the user. **Resume** first moves a run recorded under `<root>/.temper/runs/` into the Claude Code record folder, from the main checkout ([records](records.md) RC2.1), then enters the run's checkout with `EnterWorktree` and `path` (in `<root>/.claude/worktrees/`, or `<root>/.temper/worktrees/` for runs from before this change). If the session is already in it, nothing changes, unless the record still has to be moved: then temper names the fix (leave with `ExitWorktree` and `keep`, or `/cd <root>`) and waits. If it is in another worktree, it leaves that with `ExitWorktree` and `keep` first; when that isn't possible (a worktree the session didn't enter itself), temper names `/cd <root>` and waits. If the checkout no longer exists, the run can't resume: temper says so and offers to end it as abandoned, keeping its branch.
7. **Cleaning up merged runs (Claude Code).** temper never merges (X3) and never watches a PR. Run checkouts and branches are kept until a merge is confirmed; that is what lets follow-ups (FL11) work in them. Cleanup happens only at the start of the next temper run, before the check for stopped runs, and looks only at temper's own run checkouts that still exist: a folder in `<root>/.claude/worktrees/` or `<root>/.temper/worktrees/` named for a run id that has a run record in either record folder ([records](records.md) RC2.1). Other worktrees there (the user's own, or a subagent's) are never touched. What was cleaned is never checked again. For each, temper asks `gh`, with a time limit, about the PR for the branch checked out there; if `gh` fails or times out, cleanup is skipped, the user is told, and the run continues. When that PR is merged and no run on the branch is active or stopped (no live log):
   - the run checkout is removed with git, unless it has uncommitted changes or is the session's current folder: then temper names it and asks the user;
   - a branch temper made (`temper/pr-<run id>`) is deleted locally only when its tip is the commit the PR merged (forced, since a squash merge leaves that commit off the default branch), and on the remote only when its tip there is that commit too. A branch with later commits is kept and named. A branch temper didn't make (a follow-up on someone else's PR) is never deleted.
   Before it removes anything of a run checkout, temper checks that it can write everywhere git will write to do it (the checkout's entry in `.git/worktrees/`, and `.git/config` when a branch goes too). If it can't (the sandbox keeps both read-only), it touches nothing of that run checkout, local or remote, and lists the exact commands in order, each to go through the harness's own approval.
   temper tells the user, in one line per run checkout, what it removed. A step that fails (git refusing a removal under the sandbox, say) goes through the harness's own approval for that one command; if it still fails, temper names the exact command and moves on. What was cleaned is recorded in the new run as a ruling. A PR closed without merging, and a run checkout with no PR, are left alone. A PR from a fork is never taken as a run checkout's PR, even with the same branch name, so a run checkout on an outside contributor's fork PR is never cleaned up. A retried remote delete that finds the branch already gone (deleted by the host on merge) is reported, and nothing is lost.

**Must do:**
- a Claude Code run that can write its input folder and its run record starts, and records events, without asking the user for a workaround;
- a start check that fails names the write that was refused and the setting to change;
- cleanup that can't finish removing a run checkout leaves its files, branch and remote branch as they were, and names the commands.

**May miss:**
- a failure partway through a removal that the write check passed (a full disk, say): the remaining commands are named, as before;
- a spike's checkout half removed under the sandbox: running the same removal again with `--force`, through the harness's approval, finishes it.

## FL2. Gear 1

1. One task: build, then an independent reviewer ([review](review.md) RV2). Docs, copy and config changes skip the reviewer, unless they touch a sensitive path or a dependency manifest ([docs-model](docs-model.md) DM8).
   - Acceptance: the touched tests plus the full suite (no plan, so no written acceptance commands).
   - Then the final-review checks that apply: security pass when triggered, dependency audit, tamper scan, full suite ([review](review.md) RV7 items 2, 4, 5, 6).
   - Preflight runs when the user says go.
2. No spec change. If the work turns out to change specified behaviour, it escalates to gear 2.
3. Ends in a PR (FL13).

## FL3. Gear 2

1. temper drafts a **spec amendment**: the changed requirements in the owning spec(s), found by ownership ([docs-model](docs-model.md) DM3).
2. **Code with no owning spec:** temper first writes an **as built** section for only the touched area, from code and tests, marked descriptive ([docs-model](docs-model.md) DM2.5). The user approves the amendment, not the as-built text.
3. The amendment gets a spec review ([review](review.md) RV5). No gap-finder.
4. **Gate:** the user approves the amendment (FL6).
5. One task; its brief is generated from the amendment. No plan file. Same task loop and final review as gear 3.

## FL4. Gear 3 design

1. **Explore:** read the request, owning specs, and relevant code; keep a files-read list (recorded).
2. **Gap-finder:** a separate fresh agent gets the request, the owning specs and the files-read list, and returns what is missing or ambiguous. Runs in parallel with code scouting.
3. **Resolve:** the main agent answers every gap it can by looking it up. Remaining gaps that are real forks become questions.
4. **Scope check:** if the request is several shippable pieces, propose a program with phases (epic issue plus sub-issues); the user confirms; then design the first phase.
5. **Visual companion** (optional): when a choice is visual, temper may show mockups or diagrams to support the questions.
6. **Questions:** one round, numbered, each with a recommended answer, in outcome terms (what the user would see), never implementation terms. "Grill me" switches to interviewing until every branch is resolved, still one round at a time with recommendations.
7. **Playback:** a short statement: *decided* (by the user), *assuming* (by temper). It doesn't wait; the user may correct it.
8. **Write the spec(s)**, then lint ([docs-model](docs-model.md) DM4) and spec review ([review](review.md) RV5).
9. Questions asked, recommendations taken and assumptions corrected are recorded.

## FL5. Bug path (any gear)

1. The first step is a **reproduction**: a test or script that shows the bug and fails. It becomes the task's acceptance check.
2. If it can't be reproduced, temper says why and uses the best substitute (a log check, a manual step on the PR's unverified list). Never silently skipped.
3. A bug that is really a spec gap (the spec never decided the behaviour) becomes a gear 2 amendment.

## FL6. Gate 1

1. The user sees: the reviewed spec or amendment, its finish line ([docs-model](docs-model.md) DM2.6) as two lists approved with it, the "user's call" findings from spec review, and the issue reconciliation (issues this work addresses, makes obsolete, or discovers).
2. One-line offer: "want this explained in plain terms?" (setting `explain: ask | always | never`, default `ask`).
3. Approval starts the build. Redirection returns to FL4 or FL3.

## FL7. Stop list (after gate 1)

The run waits on the user only when:
1. an action is irreversible, or reaches outside the run's own branch, worktrees, PR and filed issues;
2. a real fork comes up (glossary);
3. a limit is hit: two final review rounds on the PR leave something that matters open ([review](review.md) RV7), the full suite fails twice the same way on a final-review fix ([build](build.md) BU7.6), no independent reviewer can start, or every task left depends on an open blocker ([build](build.md) BU4);
4. the environment is broken and temper can't fix it; the stop names the exact command.

Each stop states the condition, the options, a recommended answer, and what happens meanwhile. Wait time and the answer are recorded.

## FL8. Rulings and alerts

1. Everything else that needs a decision is a **ruling**: `what — why — cost if wrong`, recorded and listed in the PR's Decisions section.
2. **Alert:** something urgent only a human can act on (rotate a credential, check for past exploitation, tell users) is sent immediately; the run continues; the item leads the PR.
3. Security problems are fixed, not stopped on ([review](review.md) RV4). A fix that changes behaviour users rely on is a real fork.

## FL9. Redirects mid-run

temper classifies what the user said, and states the classification:
1. **Clarification** that fits the spec: a ruling; work continues.
2. **Spec change:** no new task starts; the current task finishes its loop; the amendment goes to the user for approval; affected tasks are re-planned; committed work that conflicts is fixed by new tasks, never by rewriting history.
3. **Stop:** the branch is kept, the reason recorded, and the run is resumable. On Claude Code the session leaves the run checkout (FL1.6).

## FL10. Spike

No spec, no gates, no reviewer. A branch named `spike/<run id>`, marked not for merge (no PR). Ends with a short write-up (what was tried, what was learned, what a spec would need), offered as input to a later request. Use is recorded. On Claude Code the spike's run checkout is removed when it ends and its branch is kept, never pushed and never deleted by temper; the write-up names the branch and the command to delete it (`git branch -D spike/<run id>`).

## FL11. PR follow-up

1. PR review comments and CI failures are input. Each follow-up is a new run (new run id) on the PR's branch, at gear 1 or 2, with the same task loop; the PR body is updated. On Claude Code a follow-up works in the PR's existing run checkout when there is one (a run checkout with the PR's branch checked out): it enters it with `EnterWorktree` and `path` (FL1.6), checks that records can be written (FL1.5; if that fails, the session leaves with `keep`, no branch is deleted, and only the new run ends unfinished), and brings it up to the remote branch's tip when it has no local-only commits; otherwise temper names the fix and waits. When there is none, temper first checks that the PR's branch isn't checked out in another worktree and has no local commits missing from the remote; if either fails, it names the fix and waits, before making anything. Only then does it make and check a run checkout as in FL1.5 (with no rename) and switch it onto the PR's branch at the remote branch's tip, deleting the branch `EnterWorktree` made. If the switch still fails, it is a failed start (FL1.5). Either way the run checkout is kept when the run ends (FL1.6).
2. Only comments from the user or the repo's collaborators (checked through `gh`) are acted on. Others are listed in the PR handoff and ignored, because on a public repo anyone can comment.
3. A comment that changes behaviour is a gear 2 amendment and needs the user's approval (FL3.4); it shows in Spec changes.
4. Merge conflicts: the orchestrator **merges** the default branch into the PR branch (never rebases or force-pushes a pushed branch); resolved hunks are re-reviewed ([review](review.md) RV2), and the final review's full suite covers the merged result. Once that merge review is disposed with no open real defect, the run's base moves to the merge commit (a ruling), but only when the merge was made before any task work and changed nothing beyond a clean auto-merge outside the reviewed files; from then on final review and the tamper scan cover the run's work since the merge.

## FL12. Issues

1. GitHub only. Issues are filed only for: defects that matter in older code outside the plan's area ([review](review.md) RV4), human-only actions, and "discovered" scope the user accepted at gate 1.
2. Every filed issue carries a kind label (feature, defect, debt, risk), an origin label (human, agent), and `needs-human` or `agent-ready`.
3. If `gh` is unavailable, issues are staged in the run record and listed in the PR handoff with the command to file them. Never lost.
4. Programs and phases are an epic issue with sub-issues (optional).

## FL13. PR (gate 2)

The orchestrator pushes and opens the PR; it never merges (X3). The "explain in plain terms?" offer applies here too (FL6.2). Body, in order:
1. **What changed, and how to try it,** in plain terms.
2. **Needs your attention:** blockers; alerts; security fixes outside the plan; approval-class and sensitive-path flags; the unverified checklist. When empty, it says "Nothing needs your attention."
3. **Decisions** (rulings).
4. **Spec changes** since approval.
5. **Advisory findings** (collapsed), each with the reviewer's reason for saying it doesn't matter, or marked "unverified evidence".
6. **Deferred work:** issues filed or staged.
7. **Run summary:** gear, tiers and resolved models, wall and machine time, tokens, stops, and the local run-record path.

If the push or PR creation can't be done, the run ends with the branch committed locally and the exact commands to push and open the PR, with the body saved to a file.

**A PR with a blocker can't be merged by accident.** The PR is *blocked* when the rendered body lists any blocker under Needs your attention; the render script decides this and prints the commands that fit.
1. **New PR:** a blocked PR is opened as a draft, which GitHub won't merge, with `[Blocked]` at the start of its title. If GitHub refuses the draft, temper never opens a normal PR instead: the run ends as above (branch pushed, body saved), and the user is told why and given the normal (not draft) command, with the tag in the title, to open it themselves.
2. **Follow-up:** when the follow-up's own run adds a blocker, a PR that isn't a draft becomes one, with the tag. One that is already a draft without the tag is the user's own: it stays as it is, with no tag. Every blocker an earlier run's body listed is listed again, including those the orchestrator wrote in its PR input, unless a later review resolved it. temper removes the tag and marks the PR ready only when the title has the tag, the body lists no blocker, and the record of every earlier run on the PR was read. Earlier runs are found by the commits' `Temper-Run` trailers and by the run records that name the PR's branch, since a run blocked before it committed leaves no trailer. Otherwise it leaves the draft state and title as they are: a PR with only older blockers may have been marked ready by the user. When a missing record is the reason, temper says so. The rest of the title is never changed. If GitHub refuses to make it a draft again, temper still adds the tag and tells the user.
3. Only the user marks a PR ready while a blocker is listed. temper says in its handoff that the PR is a draft, why, and that "Ready for review" on GitHub overrides it.

**Must do:**
- a new PR with a blocker is never open for merging unless the user made it so;
- temper never marks a PR ready while a blocker may be open, and never one it didn't make a draft;
- a PR with no blockers is opened ready, with no tag, as before.

**May miss:**
- a blocker the user shipped stays listed after a later run fixes it, when no review links the two: the PR stays a draft until the user marks it ready;
- a user who marks a blocked PR ready and then merges it.

## FL14. Visual checks (on request only)

temper never runs visual UAT by default. When the user asks ("do a visual review"), it renders the pages or screens at real sizes, reports problems as findings, and, if the user authorises it, fixes them through the normal task loop. Browser tools are probed only when this is enabled.
