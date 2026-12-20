---
name: temper-setup
description: "Set up temper in this repo: scaffold the docs, or adopt a forge repo; seed the security file; detect the test command; check the environment and print the fix for anything broken."
---

# setup

You are running temper's one-time (re-runnable) setup. Speak plainly (X4). Let SKILL_DIR be the folder containing this SKILL.md. All the work is done by temper's `temper_setup.py` script. Always pass `--harness codex`, and `--repo <repo root>` set to the user's repo root (`git rev-parse --show-toplevel`), on every command.

## Steps

1. Show the user what setup will do: run `python3 "$SKILL_DIR/../../scripts/temper_setup.py" plan --harness codex --repo <repo root>`. Repeat its output to the user in plain words: which files it adds, what it inserts into existing specs (adoption only), and, on Codex, which agent and rules files it installs into `.codex/`. On an adoption whose constraints file holds rules, the preview has a `constraints:` block: show the user every rule it lists (id and rule text) and say that agreeing records them as approved, so the first run uses them as they stand. Pass on each `warning` line (a rule over its word budget; it never blocks a run) and each `fix before the first run` line with the fix it names.
2. If it refuses (a forge run is in progress, the tree is not clean, a path is missing), tell the user why and the fix it names. Do not work around the refusal.
3. Ask the user to agree. The security file seed (`security.md` in the docs root) is a proposal: offer to edit it before you apply, if they want to.
4. **Branch first.** Setup's changes reach the default branch only through a PR, so before applying, check the current branch (`git branch --show-current`). If it is the default branch, switch to a new branch: `git switch -c temper/setup`. If `temper/setup` already exists (a re-run of setup): when it is the branch checked out, reuse it; otherwise make `temper/setup-<YYYYMMDD>` (today's date) instead. Apply refuses to commit an adoption on the default branch and names this fix.
5. Apply: `python3 "$SKILL_DIR/../../scripts/temper_setup.py" apply --harness codex --repo <repo root>`. Adoption of a forge repo is one commit that only adds; it leaves `docs/forge/` where it is. Setup never merges, and never edits harness settings or permissions.
6. Read the probe results it prints. For each failure, give the cause (sandbox, network or auth) and the narrowest fix and where it goes, exactly as printed. Do not apply a fix yourself. Pass on every `note:` line too: on Claude Code one says that the run-checkout check runs only when a run starts, and that it needs no sandbox setting (run records are kept in the main checkout's git folder, which a run checkout can write). Never tell the user to change a sandbox setting for it, and never change one yourself. End with: "Re-run $temper-setup to confirm."
7. Tell the user the detected test command and CI config were recorded in `temper.toml`, and that they can edit it.
8. End by telling the user plainly: **setup's changes must be committed and pushed to the default branch before the first run.** A run's checkout is made from `origin/<default branch>`, so without them it has no `.temper/` ignore rule and preflight stops. Offer to do it for them, on the setup branch from step 4 (never on the default branch): for a scaffold, stage exactly the files setup added or changed (`git add -- <file> ...`) and commit them (`git commit -m "chore: set up temper"`), while an adoption already made its one commit there; then push that branch (`git push -u origin <setup branch>`) and open a PR (`gh pr create --fill`). Never commit to the default branch itself, and never merge: the user merges the PR, then starts their first run.
