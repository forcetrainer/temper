# Quick start

From nothing to your first pull request. You'll set Temper up once per project, then ask for a small change and watch it through.

## Before you start

You need:
- **Claude Code** or **Codex CLI**;
- **Python 3.11 or newer** (nothing else to install);
- a project in **git, with a repository on GitHub**;
- the **GitHub command line tool**, signed in (`gh auth login`). Temper uses it to read issues and open pull requests.

Temper trusts your tests to tell it when something works. If your project has none, it will ask whether to set up a small test suite first.

## 1. Install Temper

Follow [Install](../../README.md#get-started) for your tool, then start a new session in your project.

## 2. Set up your project (once)

| Claude Code | Codex |
|---|---|
| `/temper:setup` | `$temper-setup` |

Setup shows you what it will add, asks you to agree, and then checks that your machine can do what a run needs. For anything that fails, it prints the fix. Make the fix, then run setup again to confirm.

**On Claude Code with the sandbox on,** a run needs no sandbox setting. It keeps its records in your project's git folder, which its copy of the code can already write. On Codex, records are in the `.temper` folder in your project. If a run ever stops because it can't save a record, it names the folder and the fix. Temper never changes your settings itself.

**Then merge setup's changes.** Setup offers to open a pull request with them. Merge it before your first run, because runs start from the main branch on GitHub.

**Worth doing now:** let GitHub delete branches once they're merged, so old ones don't pile up:

```bash
gh repo edit --delete-branch-on-merge
```

## 3. Ask for something small

| Claude Code | Codex |
|---|---|
| `/temper:temper add a --version flag` | `$temper add a --version flag` |
| `/temper:temper #123` | `$temper #123` |

Use your own words or an issue number. For a first run, pick a change you could check yourself in a few minutes.

Temper says how big it thinks the job is, then does one of these:
- **A tiny change** (a typo, a setting): it tells you what it will change, and waits for you to say go.
- **Anything that changes behaviour:** it writes down what "done" means and asks you to approve it.

## 4. Approve what "done" means

This is your first decision, and the one most worth your time. Look at two short lists:
- **Must do:** what has to be true for the work to count as done.
- **May miss:** the gaps it accepts.

Say what's wrong in plain words and Temper will change it. Not sure what something means? Ask **"explain this simply"**.

Once you approve, you can leave it to work. It comes back early only if it needs a decision from you or hits something it can't get past.

## 5. Check the pull request

This is your second decision. Read the first two sections:
1. **What changed, and how to try it.** Try it.
2. **Needs your attention.** Anything that needs a closer look is here.

Then choose:
- **Happy with it?** Merge it. Temper never merges a pull request itself.
- **Want changes?** Comment on the pull request, then ask Temper to "address the comments on my PR".
- **Don't want it?** Close it. The branch and its copy of the code stay until you delete them.

## After that

- **Start the next piece of work the same way.** On Claude Code, Temper first clears away its copies of work you've merged.
- **Got interrupted?** Ask Temper for anything, and it offers to resume the run that stopped. See [If work is interrupted](flow.md#if-work-is-interrupted).
- **Want the detail?** [How Temper works, step by step](flow.md) explains each stage.
