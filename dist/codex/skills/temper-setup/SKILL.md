---
name: temper-setup
description: "Set up temper in this repo: scaffold the docs, or adopt a forge repo; seed the security file; detect the test command; check the environment and print the fix for anything broken."
---

# setup

You are running temper's one-time (re-runnable) setup. Speak plainly (X4). Let SKILL_DIR be the folder containing this SKILL.md. All the work is done by temper's `temper_setup.py` script. Always pass `--harness codex`, and `--repo` set to the user's repo root.

## Steps

1. Show the user what setup will do: run `python3 "$SKILL_DIR/../../scripts/temper_setup.py" plan --harness codex`. Repeat its output to the user in plain words: which files it adds, what it inserts into existing specs (adoption only), and, on Codex, which agent and rules files it installs into `.codex/`.
2. If it refuses (a forge run is in progress, the tree is not clean, a path is missing), tell the user why and the fix it names. Do not work around the refusal.
3. Ask the user to agree. The security file seed (`security.md` in the docs root) is a proposal: offer to edit it before you apply, if they want to.
4. Apply: `python3 "$SKILL_DIR/../../scripts/temper_setup.py" apply --harness codex`. Adoption of a forge repo is one commit that only adds; it leaves `docs/forge/` where it is. Setup never merges, and never edits harness settings or permissions.
5. Read the probe results it prints. For each failure, give the cause (sandbox, network or auth) and the narrowest fix and where it goes, exactly as printed. Do not apply a fix yourself. End with: "Re-run $temper-setup to confirm."
6. Tell the user the detected test command and CI config were recorded in `temper.toml`, and that they can edit it.
