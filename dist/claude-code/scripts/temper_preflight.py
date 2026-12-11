#!/usr/bin/env python3
"""temper preflight: probe the environment before a build (harness HA5).

Usage:
  temper_preflight.py [--repo DIR] [--branch NAME] [--remote NAME]
                      [--reviewer CMD] [--harness claude-code|codex] [--json]

Prints one line per probe and a summary line (the value for the `run.start`
`preflight` field, at most 100 characters). Exits 1 when the run must stop
(`.git` not writable, `.temper/` not ignored, or a dirty tree), else 0.

No probe changes a real branch or ref: scratch objects and refs are created
under throwaway names and removed, and the push probe is a dry run. Probes
never apply a fix and never touch harness settings (X3).

There is no worktree probe: on Claude Code the run-checkout check runs at
intake, when temper enters the run checkout (flow FL1.5), and a side-by-side
worktree that can't be made means that task runs in the run checkout (BU5.5).
On Claude Code (`--harness claude-code`) the `.claude/worktrees/` ignore rule
is probed too; when it is missing that is noted with its fix, never a stop.

Python 3 standard library only.
"""

import argparse
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys

PASS, FAIL, SKIPPED = "pass", "fail", "skipped"
# Probes whose failure stops the run before any work (HA5 table, FL7.4).
STOP_PROBES = ("git_writable", "ignore_rule", "clean_tree")
LOCAL_TIMEOUT = 30
NET_TIMEOUT = 20


class PreflightError(Exception):
    """An error whose message names the fix (X2)."""


def _env(base=None, repo=None):
    """Environment that makes git and gh fail instead of prompting. Batch-mode
    ssh is added only when the user has no ssh setup of their own (GIT_SSH_COMMAND,
    GIT_SSH or core.sshCommand); otherwise their setup is left alone and the
    timeout is the backstop."""
    env = dict(os.environ if base is None else base)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = shutil.which("false") or "/usr/bin/false"
    env["GH_PROMPT_DISABLED"] = "1"
    if not env.get("GIT_SSH_COMMAND") and not env.get("GIT_SSH") and not _core_ssh_command(repo, env):
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    return env


def _core_ssh_command(repo, env):
    if not repo:
        return ""
    try:
        proc = subprocess.run(["git", "config", "--get", "core.sshCommand"], cwd=repo,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                              universal_newlines=True, timeout=LOCAL_TIMEOUT, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _run(argv, repo, timeout, missing, input_text=None):
    """Run argv with no stdin and no prompts; return (rc, stdout, stderr).
    A missing binary or a timeout comes back as a failing code, never raises."""
    try:
        proc = subprocess.run(
            argv, cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL if input_text is None else None, input=input_text,
            universal_newlines=True, timeout=timeout, env=_env(repo=repo),
        )
    except FileNotFoundError:
        return 127, "", missing
    except subprocess.TimeoutExpired:
        return 124, "", "%s timed out after %ds" % (" ".join(argv[:3]), timeout)
    return proc.returncode, proc.stdout, proc.stderr


def run_git(repo, args, timeout=LOCAL_TIMEOUT):
    return _run(["git", *args], repo, timeout, "git not found: install git")


def run_gh(repo, args, timeout=NET_TIMEOUT):
    return _run(["gh", *args], repo, timeout, "gh not found: install gh (https://cli.github.com)")


def run_cmd(repo, argv, timeout=NET_TIMEOUT):
    return _run(argv, repo, timeout, "%s not found" % argv[0])


def _result(name, ok, detail="", fix="", status=None):
    return {"name": name, "status": status or (PASS if ok else FAIL),
            "detail": detail, "fix": fix}


def _first_line(text):
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


# --- probes ------------------------------------------------------------------

def probe_git_writable(repo, git):
    """Write and delete a scratch object and a scratch ref."""
    rc, out, err = git(repo, ["rev-parse", "--git-common-dir"], timeout=LOCAL_TIMEOUT)
    if rc == 127:
        return _result("git_writable", False, _first_line(err), "install git, then re-run")
    if rc != 0:
        return _result("git_writable", False, _first_line(err) or "not a git repo",
                       "run temper from inside a git repository (git init)")
    gitdir = out.strip()
    if not os.path.isabs(gitdir):
        gitdir = os.path.join(repo, gitdir)
    rc, head, err = git(repo, ["rev-parse", "HEAD"], timeout=LOCAL_TIMEOUT)
    if rc != 0:
        return _result("git_writable", False, "repository has no commits",
                       "make an initial commit (git commit --allow-empty -m init)")
    head = head.strip()
    token = secrets.token_hex(8)
    ref = "refs/temper-preflight/%s" % token
    sha = None
    problems = []
    try:
        # scratch object: unique content so we never remove a real object
        rc, out, err = _run(["git", "hash-object", "-w", "--stdin"], repo, LOCAL_TIMEOUT,
                            "git not found: install git", input_text="temper-preflight %s\n" % token)
        if rc == 0:
            sha = out.strip()
        else:
            problems.append(_first_line(err) or "hash-object failed")
        rc, _, err = git(repo, ["update-ref", ref, head], timeout=LOCAL_TIMEOUT)
        if rc != 0:
            problems.append(_first_line(err) or "update-ref failed")
    finally:
        # runs on any exception, including KeyboardInterrupt
        rc, _, _ = git(repo, ["update-ref", "-d", ref], timeout=LOCAL_TIMEOUT)
        if rc != 0 and not any("update-ref" in x for x in problems):
            rc2, ex, _ = git(repo, ["rev-parse", "--verify", "-q", ref], timeout=LOCAL_TIMEOUT)
            if rc2 == 0 and ex.strip():
                problems.append("update-ref -d failed")
        if sha:
            try:
                os.remove(os.path.join(gitdir, "objects", sha[:2], sha[2:]))
            except FileNotFoundError:
                pass
            except OSError as exc:
                problems.append("cannot delete scratch object: %s" % exc)
    if problems:
        return _result("git_writable", False, "; ".join(problems)[:200],
                       "make %s writable (check its permissions and, under a sandbox, "
                       "allow writes to .git for this session), then re-run" % gitdir)
    return _result("git_writable", True, "scratch object and ref written and deleted")


def probe_network(repo, git, remote):
    rc, _, err = git(repo, ["ls-remote", remote], timeout=NET_TIMEOUT)
    if rc != 0:
        return _result("network", False, _first_line(err) or "ls-remote failed",
                       "check the network and the `%s` remote (git remote -v); the base may be stale" % remote)
    return _result("network", True, "git ls-remote %s ok" % remote)


def probe_push(repo, git, remote, branch):
    rc, _, err = git(repo, ["push", "--dry-run", "--no-verify", remote, "HEAD:refs/heads/%s" % branch],
                  timeout=NET_TIMEOUT)
    if rc != 0:
        return _result("push", False, _first_line(err) or "push dry-run failed",
                       "check push access to `%s` (git push --dry-run %s HEAD:%s); "
                       "work continues locally" % (remote, remote, branch))
    return _result("push", True, "git push --dry-run ok")


def probe_ignore_rule(repo, git):
    """`.temper/` itself and a file under it must both be ignored."""
    for target in (".temper/", ".temper/runs/preflight/live.jsonl"):
        rc, _, err = git(repo, ["check-ignore", "-q", target], timeout=LOCAL_TIMEOUT)
        if rc == 1:
            return _result("ignore_rule", False, "%s is not ignored" % target,
                           "add `.temper/` to .gitignore (run /temper:setup). A run's checkout is made from "
                           "origin/<default branch>, so setup's changes must be committed and pushed to the "
                           "default branch first: commit them on a branch, open a PR and merge it (the setup "
                           "skill offers the branch and PR), then start the run again")
        if rc != 0:
            return _result("ignore_rule", False, _first_line(err) or "git check-ignore failed",
                           "run temper from inside a git repository, then re-run")
    return _result("ignore_rule", True, ".temper/ is ignored")


CLAUDE_WORKTREES = ".claude/worktrees/"


def probe_claude_ignore(repo, git):
    """Claude Code only: run checkouts live in `.claude/worktrees/` (FL1.5), so
    that folder must be ignored. Missing on projects set up before it: noted
    with the fix, never a stop (temper stages explicit paths only)."""
    for target in (CLAUDE_WORKTREES, CLAUDE_WORKTREES + "preflight/README.md"):
        rc, _, err = git(repo, ["check-ignore", "-q", target], timeout=LOCAL_TIMEOUT)
        if rc == 1:
            return _result("claude_ignore", False, "%s is not ignored" % target,
                           "re-run setup (/temper:setup), or add `%s` to .gitignore; work continues, "
                           "since temper stages explicit paths only" % CLAUDE_WORKTREES)
        if rc != 0:
            return _result("claude_ignore", False, _first_line(err) or "git check-ignore failed",
                           "run temper from inside a git repository, then re-run")
    return _result("claude_ignore", True, "%s is ignored" % CLAUDE_WORKTREES)


def probe_gh(repo, gh):
    # `gh api user` only: `gh auth status` also fails on stale secondary accounts
    rc, _, err = gh(repo, ["api", "user"], timeout=NET_TIMEOUT)
    if rc != 0:
        return _result("gh", False, "gh api user failed: %s" % _first_line(err),
                       "install gh and run `gh auth login` (under a sandbox, allow `gh *` "
                       "to run outside it); work continues locally")
    return _result("gh", True, "gh api user ok")


def probe_clean_tree(repo, git):
    """Clean means `git status --porcelain` stdout is empty. Stderr is ignored:
    sandboxed runs print warnings such as "could not open directory" there."""
    rc, out, err = git(repo, ["status", "--porcelain"], timeout=LOCAL_TIMEOUT)
    if rc != 0:
        return _result("clean_tree", False, "git status failed: %s" % _first_line(err),
                       "fix the repository so `git status --porcelain` succeeds, then re-run")
    changed = [line for line in out.splitlines() if line.strip()]
    if changed:
        return _result("clean_tree", False, "%d changed path(s), first: %s" % (len(changed), changed[0].strip()),
                       "commit, stash or discard your changes (git status), then re-run")
    return _result("clean_tree", True, "working tree clean")


def probe_reviewer(repo, reviewer_cmd, which, cmd, reviewer_health=None):
    """Missing binary: not run. Present: run the configured health command, if
    one is named; with none configured, report it as "found, not checked" (it is
    available, but nothing showed it responds). The reviewer is never called
    with guessed arguments."""
    if not reviewer_cmd:
        return _result("reviewer", False, "not configured", status=SKIPPED)
    try:
        parts = shlex.split(reviewer_cmd)
        health = shlex.split(reviewer_health) if reviewer_health else None
    except ValueError as exc:
        return _result("reviewer", False, "bad command: %s" % exc,
                       "fix the reviewer command in .temper config; the review is recorded as not run")
    if not parts or not which(parts[0]):
        return _result("reviewer", False, "%s not found" % (parts[0] if parts else "empty command"),
                       "install the reviewer command or fix its path in config; recorded as not run")
    if health:
        rc, _, err = cmd(repo, health, timeout=NET_TIMEOUT)
        if rc != 0:
            return _result("reviewer", False, "configured but not responding: %s" % (_first_line(err) or "exit %d" % rc),
                           "make `%s` succeed or fix the reviewer health command; recorded as not run" % reviewer_health)
        return _result("reviewer", True, "%s responds" % parts[0])
    return _result("reviewer", True, "%s found, not checked (no health command configured; "
                   "set --reviewer-health to check it responds)" % parts[0])


# --- orchestration -----------------------------------------------------------

def current_branch(repo, git):
    rc, out, _ = git(repo, ["symbolic-ref", "--short", "-q", "HEAD"], timeout=LOCAL_TIMEOUT)
    return out.strip() if rc == 0 and out.strip() else "temper-preflight-scratch"


def run_preflight(repo, branch=None, remote="origin", reviewer_cmd=None,
                  git=run_git, gh=run_gh, which=shutil.which, cmd=run_cmd, reviewer_health=None,
                  harness=None):
    """Run every probe; return a dict:
      probes: list of {name, status, detail, fix}
      stop: True if the run must stop before any work (with `stop_fixes`)
      alerts: list of probe names (gh, push) to alert on; work continues locally
      notes: fixes for failures that are noted only (the `.claude/worktrees/`
             ignore rule on Claude Code); work continues
      stale_base: True if fetching from the remote failed
      reviewer_run: False when the second-family reviewer is "not run"
      reviewer_checked: True only when a health command showed it responds
      summary: short string for the run.start `preflight` field
    The `.claude/worktrees/` ignore probe runs only when `harness` is
    "claude-code". `git`, `gh` and `which` are injectable so tests never touch
    the network."""
    if not os.path.isdir(repo):
        raise PreflightError("repo directory %s does not exist: pass --repo <existing git repo>" % repo)
    branch = branch or current_branch(repo, git)
    probes = [
        probe_git_writable(repo, git),
        probe_network(repo, git, remote),
        probe_push(repo, git, remote, branch),
        probe_ignore_rule(repo, git),
    ]
    if harness == "claude-code":
        probes.append(probe_claude_ignore(repo, git))
    probes += [
        probe_gh(repo, gh),
        probe_clean_tree(repo, git),
        probe_reviewer(repo, reviewer_cmd, which, cmd, reviewer_health),
    ]
    by_name = {p["name"]: p for p in probes}
    failed = lambda n: by_name[n]["status"] == FAIL
    stops = [by_name[n] for n in STOP_PROBES if failed(n)]
    return {
        "probes": probes,
        "stop": bool(stops),
        "stop_fixes": [p["fix"] for p in stops],
        "alerts": [n for n in ("gh", "push") if failed(n)],
        "notes": [p["fix"] for p in probes if p["name"] == "claude_ignore" and p["status"] == FAIL],
        "stale_base": failed("network"),
        "reviewer_run": by_name["reviewer"]["status"] == PASS,
        "reviewer_checked": by_name["reviewer"]["status"] == PASS and bool(reviewer_health),
        "summary": summarize(probes),
    }


def summarize(probes):
    """One line, at most 100 characters, for the run.start preflight field."""
    short = {"git_writable": "git", "network": "net", "push": "push", "ignore_rule": "ignore",
             "claude_ignore": "cignore", "gh": "gh", "clean_tree": "clean", "reviewer": "rev"}
    mark = {PASS: "ok", FAIL: "FAIL", SKIPPED: "off"}
    text = " ".join("%s:%s" % (short[p["name"]], mark[p["status"]]) for p in probes)
    return text[:100]


def main(argv=None):
    ap = argparse.ArgumentParser(description="temper preflight probes (HA5)")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--branch")
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--reviewer")
    ap.add_argument("--reviewer-health", help="command that checks the reviewer responds")
    ap.add_argument("--harness", choices=("claude-code", "codex"), default=None,
                    help="claude-code also checks the .claude/worktrees/ ignore rule")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        result = run_preflight(os.path.abspath(args.repo), args.branch, args.remote, args.reviewer,
                             reviewer_health=args.reviewer_health, harness=args.harness)
    except PreflightError as exc:
        sys.stderr.write("preflight: %s\n" % exc)
        return 2
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for p in result["probes"]:
            print("%-12s %-8s %s" % (p["name"], p["status"], p["detail"]))
            if p["status"] == FAIL and p["fix"]:
                print("             fix: %s" % p["fix"])
        for note in result["notes"]:
            print("note: %s" % note)
        print(result["summary"])
    if result["stop"]:
        sys.stderr.write("preflight: stop before any work. %s\n" % " | ".join(result["stop_fixes"]))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
