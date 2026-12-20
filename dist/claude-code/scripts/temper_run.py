#!/usr/bin/env python3
"""temper_run: the git and state side of the orchestrator (build BU4-BU8, flow FL7).

Run state, commits with trailers and explicit paths, serial task scheduling in
the run checkout, the finish gate (BU6), limits (review cap, non-converging
acceptance, dispatch retries, open blockers) and warm resume.

Two places matter:
  - the run checkout: the worktree the run was started from (FL1.5), with the
    run branch checked out. Every task runs and commits there.
  - the records root: the main checkout root (RC2.1). State, live log and saved
    patches live in the run's record folder (temper_record.where_run): on Claude
    Code `temper-records/` in the git common dir, on Codex the root's `.temper/`.

CLI (run from inside the run checkout; every command prints JSON):
  temper_run.py init <run> --plan P [--gear G] [--timeout SECS] [--no-accept-gate] [--no-review-gate]
                (the accept gate, on by default: a task commit needs a passing
                `accept` on exactly that tree, BU3.3, and a final-review fix a
                passing `accept <run> final`, BU7.6, spikes excepted; the review
                gate, on by default: finish needs the last `reviewed` to cover
                HEAD with 0 open, trivial-tier tasks excepted, and a recorded
                builder and reviewer dispatch, BU6)
  temper_run.py next <run>                    the next task to start, or a stop
  temper_run.py start <run> <task>            start the task in the run checkout (no worktree)
  temper_run.py commit <run> <task|final|docs> --type T (--subject S | --subject-file F) --path P ...
                [--round R] [--fixes-run RUN] [--anyway WHY]
                                              --anyway (final only): the user chose to commit this fix
                                              although the full suite fails on it; a blocker on the PR
  temper_run.py accept <run> <task|final>     run the task's acceptance commands; final: the full test
                                              suite, as the approved base sets it (BU7.6)
  temper_run.py reviewed <run> <task> --round R
                                              the open count is that of the verdict disposed for HEAD
  temper_run.py finish <run> <task>           the task's last step: clean tree, commits, and a clean
                                              or acknowledged tamper scan of HEAD (BU6)
  temper_run.py restart <run> <task|final> [--reset-limits --ruling TEXT]
                                              re-run a task from the run tip (limits kept); final: drop
                                              an uncommitted final-review fix (saved as a patch)
  temper_run.py block <run> <task> (--summary S | --summary-file F)
  temper_run.py dispatch-failed <run> <task> [--kind timeout|stall|error]
  temper_run.py reviewer-unavailable <run> <task>
  temper_run.py resume <run> [--mode warm|cold]
  temper_run.py end <run> --outcome O [--pr N]
  temper_run.py status <run>
  temper_run.py run-start <run> --gear G --class C --harness H [--source S | --source-file F] [--spec P ...]
                [--harness-version V] [--catalog FILE]
                                              preflight, pin models, record run.start (BU2)
  temper_run.py test-harness [--run R --answer setup|acceptance-only [--wait SECS]]
                                              the no-test-harness question (BU0) and its answer
  temper_run.py tamper <run> <task|final> [--approval SHA]
  temper_run.py tamper-ack <run> <task|final> --ruling TEXT
                                              accept open tamper flags (a ruling), at final review or on a
                                              task without a reviewer; else `reviewed` with 0 open does
  temper_run.py dispose <run> <task|final|merge> --verdict FILE [--area GLOB ...] [--defer ID ...]
                [--reviewer main|security|second-family] [--merge SHA]
  temper_run.py final-round <run> [--failed suite|ci|audit|none ...] [--absent security|second-family ...]
                [--answer ship|cut|rethink|round --recommended ship|cut|rethink [--wait SECS]]
                                              the PR's final review rounds, what is open, how much the
                                              PR has grown, and the stop after round 2 (RV7); with
                                              --answer, records what the user chose for one round
  temper_run.py amend-plan <run> --plan P --ruling TEXT [--summary TEXT]
                                              re-pin the run's plan (the copy accept, next and
                                              start read) and record plan.amend and the ruling
  temper_run.py merge-scope <run> [--merge SHA]   after a follow-up's merge is reviewed: the run base
                                              moves to the merge commit (a ruling)
  temper_run.py cleanup [--apply] [--remote NAME] [--timeout SECS]
                                              at the start of a run (Claude Code): remove merged runs'
                                              checkouts and the branches temper made (FL1.7); dry run
                                              unless --apply; a gh failure skips it (exit 0)
  temper_run.py second-family <run> [--spec P ...] [--base SHA] [--timeout SECS]
                                              the second-family reviewer (RV10); "not run" is never a pass

The plan is pinned: init copies it into the run record (plan.md, with its
sha256 in state.json), and acceptance and scheduling read only that copy.

Config: temper.toml at the checkout root (docs_root, test_command, ci, explain,
[models.<harness>.<tier>], [reviewer] command/health/timeout, [brief]
word_budget/anti_patterns); see load_config.

Scripts never merge PRs and never edit harness settings (X3). Python 3
standard library only.
"""

import argparse
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import temper_plan  # noqa: E402
import temper_record  # noqa: E402

try:
    import fcntl
except ImportError:  # Windows: single orchestrator assumed
    fcntl = None

MAX_REVIEW_ROUNDS = 2          # BU4.1, per task
MAX_FINAL_ROUNDS = 2           # RV7, per PR: after these the user decides
MAX_DISPATCH_FAILURES = 2      # BU4.4: one fresh retry, then a blocker
DEFAULT_TIMEOUT = 30 * 60      # BU4.4

PENDING, RUNNING, FINISHED, BLOCKED = ("pending", "running", "finished", "blocked")
STATUSES = (PENDING, RUNNING, FINISHED, BLOCKED)
_OLD_LANDED = "landed"  # state written before lanes were removed: a landed task is a finished one
OPEN = (RUNNING,)  # finish is terminal: a finished task takes no more commits, scans or reviews
LIMIT_KEYS = ("rounds", "acc_fails", "dispatch_failures")


class RunError(Exception):
    """An error whose message names the fix (X2)."""


# --- git ---------------------------------------------------------------------

def _env(extra=None):
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_LITERAL_PATHSPECS"] = "1"  # a path is a path, never a glob
    env["GIT_EDITOR"] = "true"
    env["GIT_SEQUENCE_EDITOR"] = "true"
    if extra:
        env.update(extra)
    return env


def _text(data):
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else (data or "")


def _git(cwd, *args, check=True, input_bytes=None, env=None):
    """Run git with bytes in and out (diffs and patches stay byte-exact)."""
    if not os.path.isdir(cwd):
        raise RunError("directory %s is missing; re-create the run checkout there (`git worktree add %s "
                       "<run branch>`), then run `temper_run.py resume <run>`" % (cwd, cwd))
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, input=input_bytes,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_env(env))
    except FileNotFoundError:
        raise RunError("git is not installed or not on PATH; install git")
    if check and proc.returncode != 0:
        err = _text(proc.stderr or proc.stdout).strip().splitlines()
        raise RunError("`git %s` failed in %s: %s" % (" ".join(args[:4]), cwd, err[-1] if err else "no output"))
    return proc


def _out(cwd, *args, **kw):
    return _text(_git(cwd, *args, **kw).stdout).strip()


def _status(cwd):
    """Changed paths in a checkout: [(xy, path)], untracked files listed one by one."""
    items = _git(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout.split(b"\0")
    out, i = [], 0
    while i < len(items):
        entry = items[i]
        i += 1
        if len(entry) < 4:
            continue
        xy, path = entry[:2].decode("ascii", "replace"), os.fsdecode(entry[3:])
        out.append((xy, path))
        if xy[0] in "RC":  # rename/copy: the next item is the source path
            if i < len(items) and items[i]:
                out.append(("D ", os.fsdecode(items[i])))
            i += 1
    return out


def _is_clean(cwd):
    return not _status(cwd)


# Every diff a script reads or saves: plain, with a/ and b/ prefixes, whatever the
# user's config says (color.ui=always, diff.noprefix, an external diff driver).
DIFF_FLAGS = ("--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/")


def _is_ancestor(cwd, a, b):
    return _git(cwd, "merge-base", "--is-ancestor", a, b, check=False).returncode == 0


def _git_path(cwd, name):
    p = _out(cwd, "rev-parse", "--git-path", name)
    return p if os.path.isabs(p) else os.path.join(cwd, p)


def _current_branch(cwd):
    return _out(cwd, "symbolic-ref", "--short", "-q", "HEAD", check=False)


def _remote_head(cwd, remote):
    ref = _out(cwd, "symbolic-ref", "-q", "--short", "refs/remotes/%s/HEAD" % remote, check=False)
    return ref.split("/", 1)[1] if "/" in ref else (ref or None)


def _default_branches(cwd, branch=None):
    """Branch names a run must never use: origin's default (else main and master),
    init.defaultBranch, and the default of the remote the branch tracks."""
    out = set()
    origin = _remote_head(cwd, "origin")
    out |= {origin} if origin else {"main", "master"}
    init = _out(cwd, "config", "--get", "init.defaultBranch", check=False)
    if init:
        out.add(init)
    if branch:
        remote = _out(cwd, "config", "--get", "branch.%s.remote" % branch, check=False)
        if remote and remote != ".":
            head = _remote_head(cwd, remote)
            if head:
                out.add(head)
    return out


# --- state -------------------------------------------------------------------

def _root(cwd=None):
    try:
        return os.path.realpath(temper_record.main_root(cwd))
    except temper_record.RecordError as exc:
        raise RunError(str(exc))


def _toplevel(cwd):
    cwd = os.path.abspath(cwd or os.getcwd())
    if not os.path.isdir(cwd):
        raise RunError("directory %s is missing; run from inside the run's worktree" % cwd)
    top = _out(cwd, "rev-parse", "--show-toplevel", check=False)
    if not top:
        raise RunError("%s is not inside a git work tree; run from the run's worktree" % cwd)
    return os.path.realpath(top)


def _run_dir(root, run_id):
    try:
        return temper_record.run_dir(run_id, root)
    except temper_record.RecordError as exc:
        raise RunError(str(exc))


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def _save(st):
    _write_json(os.path.join(_run_dir(st["root"], st["run"]), "state.json"), st)


def _load(root, run_id):
    path = os.path.join(_run_dir(root, run_id), "state.json")
    try:
        with open(path, encoding="utf-8") as fh:
            st = json.load(fh)
    except FileNotFoundError:
        raise RunError("run %s has no state; start it with `temper_run.py init %s --plan <plan>`" % (run_id, run_id))
    except ValueError as exc:
        raise RunError("%s is not valid JSON (%s); restore it, or resume the run cold from the live log" % (path, exc))
    return _upgrade_state(st, path)


def _upgrade_state(st, path):
    """State written by a temper with parallel lanes: a `landed` task is finished.
    A task in any other old status (`reopened`, `replan`), or a finished, blocked or
    running task built in a lane worktree whose commits are not all on the run
    branch (its lane branch is not an ancestor of the run checkout's HEAD), can't be
    carried on: its work would silently drop out of the PR. It fails here with the
    fix instead."""
    fix = ("finish this run with the temper version that started it, or end it (`temper_run.py end %s "
           "--outcome abandoned`) and start a new run" % st.get("run"))
    checkout = st.get("checkout")
    for k, lane in sorted((st.get("tasks") or {}).items()):
        status = lane.get("status")
        if status == _OLD_LANDED:
            lane["status"] = FINISHED
        elif status not in STATUSES:
            raise RunError("%s: task %s has status %r from an older temper (parallel lanes); %s"
                           % (path, k, status, fix))
        elif (status in (RUNNING, FINISHED, BLOCKED) and lane.get("path") and checkout
              and os.path.realpath(lane["path"]) != os.path.realpath(checkout)
              and not _lane_on_run_branch(checkout, lane)):
            raise RunError("%s: task %s (%s) was built in the lane worktree %s, not the run checkout %s, and its "
                           "commits on %s are not on the run branch (an older temper's parallel lanes); %s"
                           % (path, k, status, lane["path"], checkout, lane.get("branch") or "its lane branch", fix))
    return st


def _lane_on_run_branch(checkout, lane):
    """True when an old lane's branch exists and every commit on it is in the run checkout's HEAD."""
    branch = lane.get("branch")
    if not branch or not os.path.isdir(checkout):
        return False
    tip = _git(checkout, "rev-parse", "-q", "--verify", "%s^{commit}" % branch, check=False)
    if tip.returncode != 0:
        return False
    return _is_ancestor(checkout, _text(tip.stdout).strip(), "HEAD")


@contextlib.contextmanager
def _locked(cwd, run_id):
    """Load state under an exclusive lock; save it on success or on a RunError.

    Never hold this lock while running acceptance commands or waiting on agents."""
    root = _root(cwd)
    d = _run_dir(root, run_id)
    fd = os.open(os.path.join(d, "state.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        st = _load(root, run_id)
        try:
            yield st
        except RunError:
            _save(st)
            raise
        _save(st)
    finally:
        os.close(fd)


def _ev(st, event, now=None):
    try:
        return temper_record.append_event(st["run"], event, cwd=st["root"], now=now)
    except temper_record.RecordError as exc:
        raise RunError(str(exc))


def _clip(text, n=100):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


PLAN_PIN = "plan.md"  # the run's pinned copy of its plan, in the run record


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _pin_path(st):
    return os.path.join(_run_dir(st["root"], st["run"]), PLAN_PIN)


def _plan(st):
    """The run's plan: the copy pinned at init (or by amend-plan), never the
    working-tree file, which a worker or a stray edit could change unseen."""
    path = os.path.join(st["checkout"], st["plan"])
    if st.get("plan_sha256"):
        path = _pin_path(st)
        fix = ("re-pin the approved plan with `temper_run.py amend-plan %s --plan %s --ruling <why>`"
               % (st["run"], st["plan"]))
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            raise RunError("the run's pinned plan %s cannot be read (%s); %s" % (path, exc.strerror or exc, fix))
        if _sha256(data) != st["plan_sha256"]:
            raise RunError("the run's pinned plan %s was changed outside temper (its sha256 no longer matches); %s"
                           % (path, fix))
    try:
        return temper_plan.parse(path)
    except temper_plan.PlanError as exc:
        raise RunError(str(exc))


def _read_plan(path, gear, rel):
    """(tasks, bytes) of a plan file that parses and lints (gear 1 may name no spec section)."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        tasks = temper_plan.parse(path)
        errors, _ = temper_plan.lint(tasks, data.decode("utf-8"))
    except (temper_plan.PlanError, OSError, UnicodeDecodeError) as exc:
        raise RunError(str(exc))
    if gear == 1:  # FL2: a gear 1 change delivers no spec section; its one-task plan may name none
        errors = [e for e in errors if not GEAR1_NO_SPEC_RE.match(e)]
    if errors:
        raise RunError("plan %s does not lint: %s; run `temper_plan.py lint %s` and fix it" % (rel, errors[0], rel))
    return tasks, data


def _pin_plan(st, data):
    """Copy the plan into the run record and remember its sha256."""
    path = _pin_path(st)
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)
    st["plan_sha256"] = _sha256(data)
    return st["plan_sha256"]


def _dropped_tasks(st, tasks):
    """Tasks already under way or done that a new plan no longer holds."""
    ids = {t["id"] for t in tasks}
    return sorted(int(k) for k, v in st["tasks"].items() if v["status"] != PENDING and int(k) not in ids)


def _task(st, n):
    key = str(int(n))
    if key not in st["tasks"]:
        raise RunError("task %s is not in plan %s; use a task number from the plan" % (n, st["plan"]))
    return st["tasks"][key]


def _plan_task(st, n):
    for t in _plan(st):
        if t["id"] == int(n):
            return t
    raise RunError("task %s is not in plan %s; use a task number from the plan" % (n, st["plan"]))


def _now(now):
    return time.time() if now is None else now


def _check_checkout(st):
    """Guard: the run checkout exists and has the run branch checked out.
    Runs before anything that resets, cleans, aborts, merges or commits there."""
    co = st["checkout"]
    br = _current_branch(co)
    if br != st["branch"]:
        raise RunError("the run checkout %s is on %r, not the run branch %r; run `git switch %s` there"
                       % (co, br or "detached HEAD", st["branch"], st["branch"]))


def _where(st, lane):
    """Where a task's work happens: always the run checkout (BU5.1)."""
    _check_checkout(st)
    return st["checkout"]


# --- init --------------------------------------------------------------------

GEAR1_NO_SPEC_RE = re.compile(r"^Task \d+: Spec has no \[spec#section\] reference")


def init_run(cwd, run_id, plan, gear=3, timeout=DEFAULT_TIMEOUT, now=None, tamper_gate=None, accept_gate=False,
             review_gate=None):
    """Create the run state. The run checkout is cwd's own worktree and branch;
    records stay at the main checkout root.

    tamper_gate: finish needs a tamper scan covering the task's HEAD (RV8, BU6.2).
    None (default) turns it on when the run was started with `run-start` (BU2,
    which precedes planning); pass True or False to choose explicitly.

    review_gate (BU6): finish needs a recorded dispatch of the task's builder and,
    for a task that is not trivial tier, one of a reviewer and a `reviewed` with
    0 open that covered the task's HEAD. None (default) turns it
    on when the run was started with `run-start`; the CLI turns it on unless
    --no-review-gate is given.

    accept_gate (BU3.3): a task commit needs a passing acceptance run on exactly
    the tree being committed (`accept` records the tree's hash), and so does a
    final-review fix (BU7.6), except in a spike. The CLI turns
    it on unless --no-accept-gate is given; the Python default is off."""
    root = _root(cwd)
    checkout = _toplevel(cwd)
    d = _run_dir(root, run_id)
    if os.path.exists(os.path.join(d, "state.json")):
        raise RunError("run %s already has state; continue it with `temper_run.py resume %s`" % (run_id, run_id))
    branch = _current_branch(checkout)
    if not branch:
        raise RunError("HEAD is detached at %s; check out the run branch there (git switch -c <branch>)" % checkout)
    if branch in _default_branches(checkout, branch):
        raise RunError("%s is on the default branch %r; every run gets its own branch and worktree (FL1.5): "
                       "run `git worktree add -b temper/pr-<run id> <path> %s` and start the run from <path>"
                       % (checkout, branch, branch))
    plan_abs = os.path.realpath(plan if os.path.isabs(plan) else os.path.join(checkout, plan))
    rel = os.path.relpath(plan_abs, checkout)
    if rel.startswith(".."):
        raise RunError("plan %s is outside the run checkout %s; pass a plan under docs/temper/plans/" % (plan, checkout))
    tasks, plan_data = _read_plan(plan_abs, gear, rel)
    if _git(root, "check-ignore", "-q", ".temper/", check=False,
            env={"GIT_LITERAL_PATHSPECS": "0"}).returncode != 0:
        raise RunError("`.temper/` is not ignored by git; add the line `.temper/` to .gitignore (setup does this). The run checkout "
                       "comes from origin/<default branch>, so commit and push setup's changes to the default "
                       "branch (via a PR), then make the run's branch and worktree again")
    if not _is_clean(checkout):
        raise RunError("the working tree at %s is not clean; commit or stash the changes, then re-run (BU7.5)" % checkout)
    base = _out(checkout, "rev-parse", "HEAD")
    st = {
        "run": run_id, "root": root, "checkout": checkout, "plan": rel, "branch": branch, "base": base,
        # config_base: the approved commit the run started from. temper.toml (reviewer, health,
        # brief settings) and `tamper final --approval` always use it, even after merge-scope
        # moves `base`.
        "config_base": base,
        "gear": gear, "timeout": timeout, "tasks": {},
        "stops": [],
        "tamper_gate": (os.path.exists(os.path.join(d, "models.json")) if tamper_gate is None
                        else bool(tamper_gate)),
        "review_gate": (os.path.exists(os.path.join(d, "models.json")) if review_gate is None
                        else bool(review_gate)),
        "accept_gate": bool(accept_gate),
        "klass": _run_class(root, run_id),
    }
    _pin_plan(st, plan_data)
    for t in tasks:
        st["tasks"][str(t["id"])] = _new_lane()
    _save(st)
    _ev(st, {"ev": "plan", "path": rel, "tasks": len(tasks)}, now)
    return {"run": run_id, "checkout": checkout, "branch": branch, "base": base,
            "note": None,
            "plan_sha256": st["plan_sha256"]}


def _events(root, run_id):
    """The run's live-log events, oldest first; unreadable lines are skipped."""
    evs = []
    try:
        with open(temper_record.live_path(run_id, root), encoding="utf-8") as fh:
            for line in fh:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    evs.append(ev)
    except (OSError, temper_record.RecordError):
        pass
    return evs


def _run_class(root, run_id):
    """The run's class (feature, bug, follow-up, spike) from its run.start event, if any."""
    return next((e.get("class") for e in _events(root, run_id) if e.get("ev") == "run.start"), None)


def amend_plan(cwd, run_id, plan, ruling, summary=None, now=None):
    """A plan amendment (BU3.7, FL9.2): re-pin the run's plan from `plan` and record
    `plan.amend` and the ruling. Until this runs, edits to the plan file change nothing."""
    if not (ruling or "").strip():
        raise RunError("amend-plan needs --ruling <why the plan changed> (it is recorded and shown in the PR)")
    with _locked(cwd, run_id) as st:
        checkout = st["checkout"]
        plan_abs = os.path.realpath(plan if os.path.isabs(plan) else os.path.join(checkout, plan))
        rel = os.path.relpath(plan_abs, checkout)
        if rel.startswith(".."):
            raise RunError("plan %s is outside the run checkout %s; pass the plan in the run checkout" % (plan, checkout))
        tasks, data = _read_plan(plan_abs, st.get("gear"), rel)
        if _git(checkout, "ls-files", "--error-unmatch", "--", rel, check=False).returncode == 0:
            committed = _git(checkout, "show", "HEAD:%s" % rel, check=False)
            if committed.returncode != 0 or committed.stdout != data:
                raise RunError("plan %s has changes that are not committed; commit the plan first (`git -C %s add -- "
                               "%s`, then commit it with the Temper-Run and Temper-Task: docs trailers), then "
                               "run amend-plan again" % (rel, checkout, rel))
        gone = _dropped_tasks(st, tasks)
        if gone:
            raise RunError("the amended plan drops task(s) %s, which already started or finished; keep them in the "
                           "plan and add new tasks for the change (FL9.2)" % ", ".join(map(str, gone)))
        old = st.get("plan_sha256")
        sha = _pin_plan(st, data)
        st["plan"] = rel
        for t in tasks:
            st["tasks"].setdefault(str(t["id"]), _new_lane())
        _ev(st, {"ev": "plan.amend", "path": rel, "summary": _clip(summary or ruling)}, now)
        _ev(st, {"ev": "ruling", "ruling": _clip("plan amended: %s" % ruling),
                 "summary": _clip("plan re-pinned (sha256 %s, was %s)" % (sha[:12], (old or "none")[:12]))}, now)
        return {"run": run_id, "plan": rel, "plan_sha256": sha, "previous": old, "tasks": len(tasks)}


def _adopt_committed_plan(st, now=None):
    """At resume: a plan edit committed on the run branch (HEAD:<plan>) but never
    re-pinned is adopted and recorded as a ruling only (seen in the PR). It is not an
    amendment: the final tamper scan still flags it. An uncommitted edit is never adopted."""
    if not st.get("plan_sha256"):
        return None
    co = st["checkout"]
    proc = _git(co, "show", "HEAD:%s" % st["plan"], check=False)
    if proc.returncode != 0 or _sha256(proc.stdout) == st["plan_sha256"]:
        return None
    d = _run_dir(st["root"], st["run"])
    cand = os.path.join(d, "plan-candidate.md")
    with open(cand, "wb") as fh:
        fh.write(proc.stdout)
    try:
        tasks, data = _read_plan(cand, st.get("gear"), st["plan"])
    finally:
        os.remove(cand)
    gone = _dropped_tasks(st, tasks)
    if gone:
        raise RunError("the plan committed on the run branch drops task(s) %s, which already started or finished; "
                       "restore them in %s, commit, and resume again" % (", ".join(map(str, gone)), st["plan"]))
    sha = _pin_plan(st, data)
    commit = _out(co, "log", "-1", "--format=%h", "--", st["plan"], check=False) or "HEAD"
    # A ruling only, never a plan.amend: the final tamper scan still flags the edit.
    _ev(st, {"ev": "ruling", "ruling": "plan re-pinned at resume from commit %s" % commit[:12],
             "summary": _clip("the plan committed on the run branch differs from the pinned copy (sha256 %s)"
                              % sha[:12])}, now)
    return sha


def _new_lane(attempt=1, keep=None):
    lane = {"status": PENDING, "attempt": attempt, "path": None, "branch": None, "start": None,
            "t_start": None, "t_end": None, "rounds": 0,
            "acc_fails": [], "acc_ok": None, "dispatch_failures": 0}
    if keep:
        for k in LIMIT_KEYS:
            lane[k] = keep.get(k, lane[k])
        if keep.get("cleared_blockers"):
            lane["cleared_blockers"] = list(keep["cleared_blockers"])
    return lane


# --- scheduling (BU5, BU4.3, FL7.3) ------------------------------------------

def _closure(tasks, roots):
    """Ids of tasks that depend, directly or not, on any id in roots."""
    out = set()
    changed = True
    while changed:
        changed = False
        for t in tasks:
            if t["id"] not in out and any(dd in roots or dd in out for dd in t["depends"]):
                out.add(t["id"])
                changed = True
    return out


def _sched(st):
    """Tasks run one at a time, in the run checkout (BU5.1): `start` holds the
    first task in plan order, not yet started, whose Depends are all finished and
    that is not behind an open blocker; empty while a task is running."""
    tasks = _plan(st)
    lanes = st["tasks"]
    for t in tasks:  # a plan amendment may add tasks
        lanes.setdefault(str(t["id"]), _new_lane())
    status = {t["id"]: lanes[str(t["id"])]["status"] for t in tasks}
    held = {i for i, s in status.items() if s == BLOCKED}
    waiting = _closure(tasks, held)
    running = [i for i, s in status.items() if s == RUNNING]
    start = []
    if not running:
        for t in tasks:
            if status[t["id"]] != PENDING or t["id"] in waiting:
                continue
            if all(status.get(d) == FINISHED for d in t["depends"]):
                start = [t["id"]]
                break
    return tasks, status, held, waiting, start, running


def _deps_closure(tasks, n):
    by = {t["id"]: t for t in tasks}
    out, todo = set(), list(by[n]["depends"]) if n in by else []
    while todo:
        x = todo.pop()
        if x not in out:
            out.add(x)
            todo.extend(by[x]["depends"] if x in by else [])
    return out


def next_tasks(cwd, run_id, now=None):
    """What may start now; a stop when only tasks behind an open blocker remain."""
    with _locked(cwd, run_id) as st:
        tasks, status, held, waiting, start, running = _sched(st)
        blocked = sorted(held)
        remaining = [t["id"] for t in tasks if status[t["id"]] not in (FINISHED, BLOCKED)]
        res = {"start": start, "running": sorted(running), "blocked": blocked, "stop": None,
               "done": not remaining}
        if not start and not running:
            behind = [t for t in tasks if t["id"] in waiting and status[t["id"]] not in (FINISHED, BLOCKED)]
            if behind:
                t = behind[0]
                on = sorted(dd for dd in _deps_closure(tasks, t["id"]) if status.get(dd) == BLOCKED)
                cond = "open blocker: task %d depends on blocked task %s" % (t["id"], ", ".join(map(str, on)))
                res["stop"] = {"condition": cond, "task": t["id"],
                               "recommended": "fix the blocker, or re-plan task %d" % t["id"]}
                if cond not in st["stops"]:
                    st["stops"].append(cond)
                    _ev(st, {"ev": "stop", "task": t["id"], "condition": _clip(cond),
                             "recommended": _clip(res["stop"]["recommended"])}, now)
        return res


# --- start (BU5.1) -----------------------------------------------------------

def start_task(cwd, run_id, task, now=None):
    """Start the task in the run checkout: no worktree, no branch (BU5.1)."""
    now = _now(now)
    with _locked(cwd, run_id) as st:
        n = int(task)
        lane = _task(st, n)
        _tasks, _status, _held, _waiting, start, running = _sched(st)
        if n not in start:
            raise RunError("task %d may not start now (next allows %s); run `temper_run.py next %s`"
                           % (n, start or "nothing", run_id))
        _check_checkout(st)
        co = st["checkout"]
        tip = _out(co, "rev-parse", "HEAD")
        if not _is_clean(co):
            raise RunError("the run checkout %s is not clean; run `temper_run.py resume %s` to save and clear it"
                           % (co, run_id))
        if lane["attempt"] > 1:  # its scans won't cover the earlier attempts' commits: final review judges those
            st["tamper_accepted"] = {}
        _still_accepted(st, tip)
        lane.update(path=co, branch=st["branch"], start=tip)
        lane.update(status=RUNNING, t_start=now, t_end=None)
        return {"task": n, "path": lane["path"], "branch": lane["branch"], "base": tip, "note": None}


def _task_commits(st, n, rng):
    """Short shas in rng on the run checkout carrying this run's Temper-Task n."""
    log = _out(st["checkout"], "log", "--format=%h|%(trailers:key=Temper-Run,valueonly,separator=%x2C)|"
               "%(trailers:key=Temper-Task,valueonly,separator=%x2C)", rng)
    out = []
    for line in log.splitlines():
        parts = line.split("|")
        if len(parts) == 3 and parts[1].strip() == st["run"] and parts[2].strip() == str(n):
            out.append(parts[0])
    return list(reversed(out))


def _commits_note(st, lane, n):
    """A task's commits already on the run branch (BU8.4): they stay; later tasks build on top."""
    if not lane.get("start"):
        return None, []
    shas = _task_commits(st, n, "%s..HEAD" % lane["start"])
    if not shas:
        return None, []
    return "commits %s stay on the run branch; later tasks build on top" % ",".join(shas), shas


def restart_task(cwd, run_id, task, reset_limits=False, ruling=None, now=None):
    """Save and clear the task's uncommitted edits in the run checkout and make the
    task pending again as a new attempt from the run tip; its commits stay on the
    run branch. Limits carry over unless the user ruled otherwise at a stop (FL7):
    reset_limits needs the ruling text, which is recorded. `final` drops an
    uncommitted final-review fix instead (BU7.6): its finding stays open."""
    if reset_limits and not (ruling and ruling.strip()):
        raise RunError("resetting limits needs the user's decision; pass --ruling '<what the user decided>' (FL7)")
    with _locked(cwd, run_id) as st:
        if str(task) == "final":
            _check_checkout(st)
            running = sorted(int(k) for k, v in st["tasks"].items() if v["status"] == RUNNING)
            if running:
                raise RunError("task %d is running in the run checkout; finish or block it before dropping a "
                               "final-review fix" % running[0])
            saved = _salvage(st, st["checkout"], "final", now)
            st.get("final_accept", {}).update(_new_acceptance())
            if ruling:
                _ev(st, {"ev": "ruling", "ruling": "final-review fix dropped", "summary": _clip(ruling)}, now)
            return {"task": "final", "saved": saved}
        n = int(task)
        lane = _task(st, n)
        if lane["status"] == FINISHED:
            raise RunError("task %d has finished; fix it with a new task instead (FL9.2)" % n)
        other = sorted(int(k) for k, v in st["tasks"].items() if v["status"] == RUNNING and int(k) != n)
        if other:
            # the checkout's uncommitted edits are the running task's work, never this task's
            raise RunError("task %d is running in the run checkout; finish it (`temper_run.py finish %s %d`) or "
                           "block it (`temper_run.py block %s %d --summary <why>`) before restarting task %d"
                           % (other[0], run_id, other[0], run_id, other[0], n))
        saved = None
        if lane.get("start"):
            _check_checkout(st)
            saved = _salvage(st, st["checkout"], "task-%d" % n, now)
        note, shas = _commits_note(st, lane, n)
        if note:
            st["tasks"][str(n)]["commits_on_branch"] = shas
            _ev(st, {"ev": "ruling", "task": n, "ruling": "restart after commits on the run branch",
                     "summary": _clip("task %d restarts; %s" % (n, note))}, now)
        new = _new_lane(lane["attempt"] + 1, keep=None if reset_limits else lane)
        new["events_before"] = len(_events(st["root"], run_id))  # finish wants the new attempt's dispatches
        # a blocker this restart clears no longer belongs in the PR (temper_pr reads this list)
        cleared = list(lane.get("cleared_blockers") or [])
        if lane["status"] == BLOCKED and lane.get("blocker"):
            cleared.append(lane["blocker"])
        if cleared:
            new["cleared_blockers"] = cleared
        st["tasks"][str(n)] = new
        if reset_limits:
            _ev(st, {"ev": "ruling", "task": n, "ruling": "limits reset for task %d" % n,
                     "summary": _clip(ruling)}, now)
        return {"task": n, "attempt": lane["attempt"] + 1, "saved": saved, "commits_on_branch": shas,
                "limits_reset": bool(reset_limits)}


# --- commits (BU7) -----------------------------------------------------------

def _tree_hash(cwd):
    """The tree object of a checkout's whole working tree, untracked files included
    (ignored files excluded), built in a temporary index so the real index is untouched."""
    fd, idx = tempfile.mkstemp(prefix="temper-index-")
    os.close(fd)
    os.unlink(idx)  # git creates it
    try:
        env = {"GIT_INDEX_FILE": idx}
        _git(cwd, "read-tree", "HEAD", env=env)
        _git(cwd, "add", "-A", "--", ".", env=dict(env, GIT_LITERAL_PATHSPECS="0"))
        return _out(cwd, "write-tree", env=env)
    finally:
        if os.path.exists(idx):
            os.unlink(idx)


def _check_paths(cwd, paths):
    if not paths:
        raise RunError("no paths given; pass each changed file with --path (never `git add -A`, BU7.4)")
    clean = []
    for p in paths:
        q = p.replace("\\", "/").strip()
        while q.startswith("./"):
            q = q[2:]
        if not q or q in (".", "..") or q.startswith(":") or q.startswith("/") or q.startswith("../") \
                or "/../" in q or q == "*":
            raise RunError("path %r is not an explicit file path inside the repo; list each file instead" % p)
        if os.path.isdir(os.path.join(cwd, q)):
            raise RunError("path %r is a directory; list the files in it one by one (BU7.4)" % p)
        clean.append(q)
    return clean


def commit_message(kind, subject, task, round_=None):
    subject = " ".join(str(subject).split())
    if not subject:
        raise RunError("commit subject is empty; pass --subject with the task goal")
    if not re.fullmatch(r"[a-z][a-z0-9-]*", kind or ""):
        raise RunError("commit type %r is not a conventional type; use feat, fix, docs, test, refactor or chore" % kind)
    if isinstance(task, int):
        suffix = " (task %d, round %d)" % (task, round_) if round_ else " (task %d)" % task
    else:
        suffix = ""
    return "%s: %s%s" % (kind, subject, suffix)


def _parse_task_tag(task):
    if str(task) in ("final", "docs"):
        return str(task)
    try:
        n = int(task)
    except (TypeError, ValueError):
        raise RunError("task %r is not a task number, 'final' or 'docs'" % task)
    if n < 1:
        raise RunError("task numbers start at 1; pass the plan's task number")
    return n


def _hooks(cwd):
    """Names of commit hooks that would run here."""
    hooks_path = _out(cwd, "config", "--get", "core.hooksPath", check=False)
    d = os.path.join(cwd, hooks_path) if hooks_path and not os.path.isabs(hooks_path) else hooks_path
    d = d or _git_path(cwd, "hooks")
    names = ("pre-commit", "prepare-commit-msg", "commit-msg", "post-commit")
    return [h for h in names if os.access(os.path.join(d, h), os.X_OK)]


def commit_task(cwd, run_id, task, kind, subject, paths, round_=None, fixes_run=None, now=None, anyway=None):
    """Commit exactly the listed paths with Temper-Run and Temper-Task trailers.

    anyway: the user's decision to commit a final-review fix although the full suite
    fails on exactly this tree (BU7.6); the failing suite becomes a blocker on the PR."""
    with _locked(cwd, run_id) as st:
        tag = _parse_task_tag(task)
        if anyway is not None and (tag != "final" or not anyway.strip()):
            raise RunError("--anyway takes the user's reason for committing a final-review fix with the full suite "
                           "failing; pass it only as `commit %s final --anyway '<what the user decided>'`" % run_id)
        if isinstance(tag, int):
            lane = _task(st, tag)
            if lane["status"] not in OPEN:
                raise RunError("task %d is not running (status %s); start it with `temper_run.py start %s %d`"
                               % (tag, lane["status"], run_id, tag))
            where = _where(st, lane)
        else:
            _check_checkout(st)
            where = st["checkout"]
        if tag == "final":  # RV7: after round 2, each further round needs the user's yes
            final = final_state(st)
            if final["rounds"] >= MAX_FINAL_ROUNDS and final["answer"] in (None, "ship"):
                raise RunError("the PR has had %d final review rounds, so another fix needs the user's yes; %s, "
                               "then commit" % (final["rounds"], ASK_FIX % run_id))
        paths = _check_paths(where, paths)
        if tag == "docs" and st.get("tamper_gate"):
            # Doc-sync lands after final review: docs only, under the approved docs_root. On for
            # runs started with run-start (like the tamper gate); render checks it too.
            root_dir = load_config(where, base=_config_base(st))["docs_root"]
            outside = [p for p in paths if not p.startswith(root_dir + "/")]
            if outside:
                raise RunError("a docs commit takes only files under %s/ (docs_root at the run's approved base); "
                               "%s is outside it: commit it as `temper_run.py commit %s final --type <type> ...` "
                               "before the final review, or leave it out" % (root_dir, ", ".join(outside[:5]), run_id))
        changed = {p for _, p in _status(where)}
        missing = [p for p in paths if p not in changed]
        if missing:
            raise RunError("no changes to commit at %s; drop them from --path or check the worker's edits"
                           % ", ".join(missing))
        extra = sorted(changed - set(paths))
        if extra:
            raise RunError("changed files not listed: %s; add each with --path, or have the worker revert them "
                           "(the tree must be clean after every commit, BU7.5)" % ", ".join(extra[:10]))
        if fixes_run is not None and not temper_record.RUN_ID_RE.fullmatch(str(fixes_run)):
            raise RunError("--fixes-run %r is not a run id (<yyyymmdd>-<slug>-<4 hex>)" % fixes_run)
        tested = None
        # what must have passed: a task's acceptance (BU3.3), the full suite for a final-review fix (BU7.6)
        acc = lane if isinstance(tag, int) else st.setdefault("final_accept", _new_acceptance()) if tag == "final" else {}
        if anyway is not None:
            tested = acc.get("fail_tree")
            if not tested or _tree_hash(where) != tested:
                raise RunError("--anyway needs the last full-suite run to have failed on exactly this tree; run "
                               "`temper_run.py accept %s final` first" % run_id)
        elif st.get("accept_gate") and (isinstance(tag, int) or (tag == "final" and st.get("klass") != "spike")):
            tested = acc.get("acc_tree") if acc.get("acc_ok") else None
            if not tested:
                raise RunError("task %s has no passing acceptance run for this tree; run `temper_run.py accept "
                               "%s %s` and commit only after it passes" % (tag, run_id, tag))
            if _tree_hash(where) != tested:
                raise RunError("task %s's tree changed since its last passing acceptance run; run "
                               "`temper_run.py accept %s %s` again, then commit" % (tag, run_id, tag))
        msg = commit_message(kind, subject, tag, round_)
        msg += "\n\nTemper-Run: %s\nTemper-Task: %s\n" % (st["run"], tag)
        if fixes_run:
            msg += "Fixes-Run: %s\n" % fixes_run
        before = _out(where, "rev-parse", "HEAD")
        _git(where, "add", "--", *paths)
        proc = _git(where, "commit", "-q", "-F", "-", "--", *paths, check=False, input_bytes=msg.encode("utf-8"))
        sha = _out(where, "rev-parse", "HEAD")
        hooks = _hooks(where)
        if sha == before:
            _git(where, "reset", "-q", "--", *paths, check=False)  # leave the index as it was
            err = _text(proc.stderr or proc.stdout).strip().splitlines()
            raise RunError("commit failed in %s (%s)%s; fix what the hook reports, then commit again"
                           % (where, err[-1] if err else "no output",
                              "; hook(s) ran: %s" % ", ".join(hooks) if hooks else ""))
        event = {"ev": "commit", "sha": sha}
        if isinstance(tag, int):
            event["task"] = tag
            committed = _out(where, "rev-parse", "HEAD^{tree}")
            if tested is None or committed != tested:
                lane["acc_ok"] = None  # a new commit needs acceptance again
        _ev(st, event, now)
        if tag == "final":
            committed = _out(where, "rev-parse", "HEAD^{tree}")
            if anyway is not None:
                _suite_blocker(st, acc, sha, anyway, now)
            elif tested is not None and committed == tested:
                _suite_passes(st, acc)
            acc["acc_fails"] = []  # the next fix gets its own two tries
        if tested is not None and committed != tested:
            raise RunError("commit %s does not hold the tree acceptance ran on (a hook changed it?); run "
                           "`temper_run.py accept %s %s` again before review" % (sha[:12], run_id, tag))
        if not _is_clean(where):
            dirty = sorted(p for _, p in _status(where))
            raise RunError("commit %s was made, but the tree at %s is not clean afterwards (%s)%s; have the worker "
                           "commit or revert those files (BU7.5)"
                           % (sha[:12], where, ", ".join(dirty[:5]),
                              "; hook(s) %s rewrote files" % ", ".join(hooks) if hooks else ""))
        return {"sha": sha, "message": msg}


# --- acceptance and limits (BU3.3, BU4) --------------------------------------

_TMP = os.path.realpath(tempfile.gettempdir())


def failure_signature(command, code, output):
    """A stable signature of a failure: command, exit code and the output tail
    with durations, addresses, long numbers and temp paths normalised."""
    lines = [ln.rstrip() for ln in (output or "").splitlines() if ln.strip()][-40:]
    text = "\n".join(lines)
    for pat, rep in ((re.escape(_TMP) + r"[^\s'\":]*", "<tmp>"), (r"/(private/)?(var|tmp)/[^\s'\":]*", "<tmp>"),
                     (r"0x[0-9a-fA-F]+", "0x"), (r"\b[0-9a-f]{12,}\b", "<hex>"),
                     (r"\d+\.\d+", "N.N"), (r"\d{4,}", "N")):
        text = re.sub(pat, rep, text)
    return hashlib.sha256(("%s\0%s\0%s" % (command, code, text)).encode("utf-8")).hexdigest()[:16]


def _run_cmd(cmd, cwd, timeout):
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, timeout=timeout)
        code, out = proc.returncode, _text(proc.stdout)
    except subprocess.TimeoutExpired as exc:
        code, out = 124, _text(exc.output) + "\n[temper] timed out after %ds" % timeout
    return code, out, round(time.time() - t0, 3)


def _new_acceptance():
    """The full suite's results on final-review fixes (BU7.6), kept as a task's are."""
    return {"acc_ok": None, "acc_tree": None, "fail_tree": None, "acc_fails": []}


def _suite_blocker(st, acc, sha, why, now=None):
    """The user chose to commit a fix with the suite failing: a ruling, and a blocker on the PR."""
    _ev(st, {"ev": "ruling", "ruling": "final-review fix committed with the full suite failing",
             "summary": _clip(why)}, now)
    blocker = _clip("%s fails: %s" % (FINAL_CHECKS["suite"], acc["acc_fails"][-1]["cmd"]))
    _ev(st, {"ev": "blocker", "summary": blocker}, now)
    acc.setdefault("blockers", []).append(blocker)
    acc["committed_failing"] = sha


def _suite_passes(st, acc):
    """The full suite passes on what is committed: its blockers no longer belong in the PR."""
    st.setdefault("cleared_blockers", []).extend(acc.pop("blockers", []))


def _final_snapshot(st):
    """The full suite, from the approved base: test_command, else every task's acceptance
    commands. Never the `ci` entries, which may be file paths (BU7.6)."""
    _check_checkout(st)
    cwd = st["checkout"]
    cmd = load_config(cwd, base=_config_base(st))["test_command"].strip()
    cmds = [cmd] if cmd else list(dict.fromkeys(c for t in _plan(st) for c in t["acceptance"]))
    return {"task": "final", "cmds": cmds, "cwd": cwd, "head": _out(cwd, "rev-parse", "HEAD"),
            "tree": _tree_hash(cwd), "timeout": st.get("timeout") or DEFAULT_TIMEOUT}


def _acc_snapshot(st, n):
    if n == "final":
        return _final_snapshot(st)
    lane = _task(st, n)
    if lane["status"] not in OPEN:
        raise RunError("task %d is not running (status %s); start it with `temper_run.py start %s %d`"
                       % (n, lane["status"], st["run"], n))
    t = _plan_task(st, n)
    if not t["acceptance"]:
        raise RunError("task %d has no acceptance commands; add them to the plan's fenced Acceptance block" % n)
    cwd = _where(st, lane)
    return {"task": n, "cmds": t["acceptance"], "cwd": cwd, "attempt": lane["attempt"],
            "head": _out(cwd, "rev-parse", "HEAD"), "tree": _tree_hash(cwd),
            "status": lane["status"], "timeout": st.get("timeout") or DEFAULT_TIMEOUT}


def _acc_execute(snap):
    total, failed = 0.0, None
    for cmd in snap["cmds"]:
        code, out, dur = _run_cmd(cmd, snap["cwd"], snap["timeout"])
        total += dur
        if code != 0:
            failed = (cmd, code, out)
            break
    return total, failed


def _acc_record(st, snap, total, failed, now=None):
    n = snap["task"]
    final = n == "final"
    lane = st.setdefault("final_accept", _new_acceptance()) if final else _task(st, n)
    if not final and (lane["attempt"] != snap["attempt"] or lane["status"] not in OPEN):
        raise RunError("task %d changed while acceptance ran (now %s, attempt %d); run "
                       "`temper_run.py accept %s %d` again" % (n, lane["status"], lane["attempt"], st["run"], n))
    head = _out(snap["cwd"], "rev-parse", "HEAD") if os.path.isdir(snap["cwd"]) else None
    if head != snap["head"]:
        return {"task": n, "ok": False, "discarded": True, "exit": None, "command": None, "output": "",
                "blocker": None, "note": "a commit was made while acceptance ran; the result is stale and was "
                                         "discarded; run `temper_run.py accept %s %s` again" % (st["run"], n)}
    if _tree_hash(snap["cwd"]) != snap["tree"]:
        # the tree changed while the commands ran: the result is for no single tree, so no pass
        lane["acc_ok"] = False
        lane["acc_tree"] = lane["fail_tree"] = None
        return {"task": n, "ok": False, "discarded": True, "exit": None, "command": None, "output": "",
                "blocker": None, "note": "the task's files changed while acceptance ran (a command or another "
                                         "process edited them); the result was discarded; leave the files alone "
                                         "and run `temper_run.py accept %s %s` again" % (st["run"], n)}
    code = failed[1] if failed else 0
    _ev(st, dict({"ev": "acceptance", "exit": code, "duration": round(total, 3),
                  "env_failure": code in (126, 127)}, **({} if final else {"task": n})), now)
    res = {"task": n, "ok": failed is None, "exit": code, "command": failed[0] if failed else None,
           "output": failed[2][-4000:] if failed else "", "blocker": None}
    lane["acc_ok"] = failed is None
    lane["acc_tree"] = snap["tree"] if lane["acc_ok"] else None
    lane["fail_tree"] = None if lane["acc_ok"] else snap["tree"]
    res["tree"] = snap["tree"]
    if final:
        res["stop"] = None
        if lane["acc_ok"] and _is_clean(snap["cwd"]):
            _suite_passes(st, lane)
    if failed:
        sig = failure_signature(*failed)
        seen = any(f["cmd"] == failed[0] and f["sig"] == sig for f in lane["acc_fails"])
        lane["acc_fails"].append({"cmd": failed[0], "sig": sig})
        if seen and final:  # BU7.6: the user decides; recommend the commit when the suite failed without it too
            before = (st.get("final_failed") or {}).get("suite"), lane.get("committed_failing")
            res["stop"] = {"condition": _clip("the full suite fails twice the same way on a final-review fix: %s"
                                              % failed[0]), "options": ["commit", "drop"],
                           "recommended": "commit" if _to_review(st) in before else "drop"}
        elif seen:  # BU4.2: the same failure as any earlier one of this command
            res["blocker"] = _block(st, n, "acceptance not converging: %s" % failed[0], now)
    return res


def run_acceptance(cwd, run_id, task, now=None):
    """Run the task's acceptance commands where its work is, without holding the
    state lock; the same command failing the same way twice is an open blocker.
    `final`: the full suite on a final-review fix, where it is a stop (BU7.6)."""
    n = _parse_task_tag(task)
    if n == "docs":
        raise RunError("a docs commit needs no acceptance run; pass a task number or 'final'")
    with _locked(cwd, run_id) as st:
        snap = _acc_snapshot(st, n)
    total, failed = _acc_execute(snap)
    with _locked(cwd, run_id) as st:
        return _acc_record(st, snap, total, failed, now)


def _require_running(st, n, what):
    """Guard for block and dispatch-failed: only a running task can become blocked."""
    lane = _task(st, n)
    if lane["status"] != RUNNING:
        if lane["status"] == FINISHED:
            raise RunError("task %d is finished; nothing to %s (fix it with a new task instead, FL9.2)" % (n, what))
        raise RunError("task %d is %s, not running; nothing to %s (start it with `temper_run.py start %s %d`)"
                       % (n, lane["status"], what, st["run"], n))
    return lane


def _block(st, n, summary, now=None):
    lane = _task(st, n)
    note, shas = _commits_note(st, lane, n)
    lane["status"] = BLOCKED
    if shas:
        lane["commits_on_branch"] = shas
        summary = "%s; %s" % (note, summary)
    lane["blocker"] = _clip(summary)
    _ev(st, {"ev": "blocker", "task": n, "summary": lane["blocker"]}, now)
    return lane["blocker"]


def block_task(cwd, run_id, task, summary, now=None):
    with _locked(cwd, run_id) as st:
        _require_running(st, int(task), "block")
        return {"task": int(task), "blocker": _block(st, int(task), summary, now)}


def reviewed(cwd, run_id, task, round_, now=None):
    """Record a review round; after round 2 an open real defect is a blocker (BU4.1). The
    open count is that of the verdict disposed for HEAD (BU6.2); repeating a call changes nothing.
    With nothing open, that commit's open tamper flags are accepted (RV8.4), unless a finding
    that matters has unverified evidence: it may be about one of them."""
    with _locked(cwd, run_id) as st:
        n = int(task)
        lane = _task(st, n)
        head = _out(st["checkout"], "rev-parse", "HEAD")
        disposed = lane.get("disposed") or {}
        backs = disposed.get("result")
        if backs and backs["round"] == round_ and disposed["head"] == head and lane["status"] in (RUNNING, BLOCKED):
            return backs
        if lane["status"] not in OPEN:
            raise RunError("task %d is not running (status %s); start it with `temper_run.py start %s %d`"
                           % (n, lane["status"], run_id, n))
        if round_ < 1:
            raise RunError("review rounds start at 1; pass --round 1 for the first review")
        why = ("no valid verdict was disposed for task %d since its last one" % n if not disposed else
               "the last verdict disposed for task %d covered %s, not the current HEAD %s"
               % (n, disposed["head"][:12], head[:12]) if disposed["head"] != head else
               "the last verdict disposed for task %d already backs round %d" % (n, backs["round"]) if backs else None)
        if why:
            raise RunError("%s; have the reviewer review %s, dispose its verdict (`temper_run.py dispose %s %d "
                           "--verdict <file>`), then run this again" % (why, head[:12], run_id, n))
        open_defects = disposed["open"]
        lane["rounds"] = max(lane["rounds"], round_)
        # what this review covered: finish compares it with the task's HEAD (BU6.1)
        lane["review"] = {"head": head, "open": open_defects, "round": round_}
        res = {"task": n, "round": round_, "open": open_defects, "blocker": None,
               "fix_round": open_defects > 0 and round_ < MAX_REVIEW_ROUNDS}
        if open_defects > 0 and round_ >= MAX_REVIEW_ROUNDS:
            res["blocker"] = _block(st, n, "review cap: %d real defect(s) open after %d rounds"
                                    % (open_defects, round_), now)
        res["status"] = lane["status"]
        tam = lane.get("tamper") or {}
        if not open_defects and not disposed.get("unverified") and tam.get("open") and tam["head"] == head:
            _accept_flags(st, n, tam, "tamper review: accepted by the task review", now)
        disposed["result"] = res
        return res


def dispatch_failed(cwd, run_id, task, kind="timeout", now=None):
    """A timed-out or stalled worker gets one fresh retry; a second failure is a blocker (BU4.4)."""
    with _locked(cwd, run_id) as st:
        n = int(task)
        lane = _require_running(st, n, "retry")
        lane["dispatch_failures"] += 1
        action = "retry" if lane["dispatch_failures"] < MAX_DISPATCH_FAILURES else "blocked"
        # role and outcome use the export allowlist's tokens (temper_record ROLES, OUTCOMES_ATTEMPT)
        _ev(st, {"ev": "dispatch", "task": n, "role": "builder", "attempt": lane["dispatch_failures"],
                 "outcome": kind}, now)
        if action == "blocked":
            return {"task": n, "action": action, "blocker": _block(st, n, "worker %s twice" % kind, now)}
        return {"task": n, "action": action}


def reviewer_unavailable(cwd, run_id, task, now=None):
    """No independent reviewer can start: stop (BU4.5, FL7.3). Never a pass."""
    with _locked(cwd, run_id) as st:
        cond = "no independent reviewer can start for task %d" % int(task)
        rec = "check the reviewer agent and model, then resume"
        _ev(st, {"ev": "stop", "task": int(task), "condition": cond, "recommended": rec}, now)
        st["stops"].append(cond)
        return {"stop": {"condition": cond, "task": int(task), "recommended": rec}}


def finish_task(cwd, run_id, task, now=None):
    """A task's last step (BU6): the run checkout is clean, the task has commits, and
    its latest commit has a tamper scan with no flag open (RV8). With the
    tamper gate on, a scan is required; an open or stale scan always refuses. With
    the review gate on, a task that is not trivial tier needs its last `reviewed`
    to cover HEAD with 0 open (BU6.1), and the agents that did the work need a
    recorded `dispatch` (BU6.3).
    Records `finish`; a finished task stays finished."""
    now = _now(now)
    with _locked(cwd, run_id) as st:
        n = int(task)
        lane = _task(st, n)
        if lane["status"] != RUNNING:
            raise RunError("task %d is %s, not running; nothing to finish" % (n, lane["status"]))
        where = _where(st, lane)
        if not _is_clean(where):
            raise RunError("the run checkout %s has uncommitted changes; commit them with `temper_run.py commit` "
                           "first" % where)
        head = _out(where, "rev-parse", "HEAD")
        if head == lane["start"]:
            raise RunError("task %d has no commits; commit the worker's changes with `temper_run.py commit` first" % n)
        tam = lane.get("tamper") or {}
        scan = "`temper_run.py tamper %s %d`" % (run_id, n)
        if st.get("tamper_gate") and not tam:
            raise RunError("task %d was never tamper-scanned; run %s before finishing" % (n, scan))
        if tam and tam.get("head") != head:
            raise RunError("task %d has commits after its last tamper scan (scanned %s, now %s); run %s again"
                           % (n, str(tam.get("head"))[:12], head[:12], scan))
        if tam.get("open"):
            accept = (_REVIEW_FLAGS if _needs_review(st, n) else
                      "or accept it with `temper_run.py tamper-ack {0} {1} --ruling <why>`").format(run_id, n)
            raise RunError("task %d has open tamper flags (%s); have the worker revert the edit and run %s again, %s"
                           % (n, ", ".join("%s %s" % (f["kind"], f["path"]) for f in tam.get("flags", [])[:3]),
                              scan, accept))
        if _needs_review(st, n):
            rev = lane.get("review")
            again = ("review the task (a fresh reviewer, or the same one resumed on the new commits), dispose "
                     "the verdict, then run `temper_run.py reviewed %s %d --round <r>`" % (run_id, n))
            if not rev:
                raise RunError("task %d was never reviewed; %s before finishing" % (n, again))
            if rev.get("head") != head:
                raise RunError("task %d has commits after its last review (reviewed %s, now %s); %s"
                               % (n, str(rev.get("head"))[:12], head[:12], again))
            if rev.get("open"):
                raise RunError("task %d's last review (round %s) has %d real defect(s) open; fix them, commit, "
                               "tamper-scan, then %s" % (n, rev.get("round"), rev["open"], again))
            if "disposed" in lane and not (lane["disposed"] or {}).get("result"):
                raise RunError("task %d has a later verdict than its last recorded review; %s" % (n, again))
        if st.get("review_gate"):
            _check_dispatches(st, lane, n)
        lane.update(status=FINISHED, t_end=now)
        _ev(st, {"ev": "finish", "task": n}, now)
        return {"task": n, "status": FINISHED, "sha": head}


def _needs_review(st, n):
    """True when the task can't finish without a reviewer (BU6.2)."""
    return bool(st.get("review_gate")) and _plan_task(st, n).get("tier") != "trivial"


NOT_REPORTED = ("timeout", "stall", "error", "fail", "failed")  # dispatch outcomes with no work to show for them


def _check_dispatches(st, lane, n):
    """Refuse (naming the event) a task whose builder, or reviewer when its tier needs one, is
    missing from the record of this attempt (BU6.3)."""
    reported = {e.get("role") for e in _events(st["root"], st["run"])[lane.get("events_before", 0):]
                if e.get("ev") == "dispatch" and e.get("task") == n and e.get("outcome") not in NOT_REPORTED}
    for role in ("builder",) if _plan_task(st, n).get("tier") == "trivial" else ("builder", "reviewer"):
        if role not in reported:
            raise RunError("task %d has no recorded dispatch of a %s that reported; write {\"ev\":\"dispatch\","
                           "\"task\":%d,\"role\":\"%s\",\"tier\":\"<tier>\",\"model\":\"<model>\",\"effort\":\"<effort>\","
                           "\"attempt\":1,\"resumed\":false,\"duration\":<seconds>,\"outcome\":\"ok\"} to a file, append it with "
                           "`temper_record.py append %s - < <file>`, then finish again" % (n, role, n, role, st["run"]))


# --- warm resume (BU8) -------------------------------------------------------

def _salvage(st, where, label, now):
    """Save uncommitted edits in `where` as a byte-exact patch under the run record,
    verify it applies to HEAD, and only then clear them."""
    entries = _status(where)
    if not entries:
        return None
    paths = sorted({p for _, p in entries})
    untracked = [p for xy, p in entries if xy == "??"]
    d = os.path.join(_run_dir(st["root"], st["run"]), "salvage")
    os.makedirs(d, exist_ok=True)
    fd, tmp_index = tempfile.mkstemp(prefix="temper-index-")
    os.close(fd)
    os.remove(tmp_index)
    env = {"GIT_INDEX_FILE": tmp_index}
    out = os.path.join(d, "%s-%d.patch" % (label, int(_now(now) * 1000)))
    try:
        _git(where, "read-tree", "HEAD", env=env)
        _git(where, "add", "--", *paths, env=env)
        patch = _git(where, "diff", *DIFF_FLAGS, "--cached", "--binary", "HEAD", env=env).stdout
        with open(out, "wb") as fh:
            fh.write(patch)
        with open(out, "rb") as fh:
            if fh.read() != patch:
                raise RunError("saved patch %s does not match the edits; nothing cleared; check disk space" % out)
        _git(where, "read-tree", "HEAD", env=env)
        check = _git(where, "apply", "--check", "--cached", "--binary", out, check=False, env=env)
        if check.returncode != 0:
            raise RunError("saved patch %s does not apply to HEAD (%s); nothing cleared; save the edits in %s by hand"
                           % (out, _text(check.stderr).strip()[:120], where))
    finally:
        if os.path.exists(tmp_index):
            os.remove(tmp_index)
    _git(where, "reset", "-q", "--hard", "HEAD")
    if untracked:
        _git(where, "clean", "-f", "-q", "--", *untracked)
    if not _is_clean(where):
        raise RunError("could not clear %s after saving %s; inspect `git status` there" % (where, out))
    rel = os.path.relpath(out, st["root"])
    if rel == os.pardir or rel.startswith(os.pardir + os.sep):  # a record folder outside the root (separate git dir)
        rel = out
    # The recorded summary never holds an absolute path (the returned one is for the terminal).
    _ev(st, {"ev": "ruling", "ruling": "uncommitted edits saved and cleared",
             "summary": _clip("%d file(s) saved to %s" % (len(paths), temper_record.show_path(out, st["root"])))},
        now)
    return rel


def resume(cwd, run_id, mode=None, now=None):
    """Recover a stopped or crashed run (BU8): save and clear uncommitted edits in the
    run checkout, abort a half-done merge or cherry-pick, keep finished tasks finished;
    a running task resumes from its last commit."""
    with _locked(cwd, run_id) as st:
        co = st["checkout"]
        live = os.path.exists(temper_record.live_path(run_id, st["root"]))
        mode = mode or ("warm" if live else "cold")
        if mode not in ("warm", "cold"):
            raise RunError("resume mode must be warm or cold")
        _check_checkout(st)  # never abort or reset anything on a branch that is not the run branch
        saved, merge = [], None
        # Save what is in progress first (a merge's conflict resolutions included), then abort.
        merge_head = _git_path(co, "MERGE_HEAD")
        if os.path.exists(merge_head):
            with open(merge_head, encoding="utf-8", errors="replace") as fh:
                heads = fh.read().split()
            p = _salvage(st, co, "merge", now)
            if p:
                saved.append(p)
            merge = {"heads": heads, "saved": p,
                     "fix": "redo the merge (`git -C %s merge %s`), then restore the saved resolution with "
                            "`git -C %s apply --3way %s` (or have a worker resolve it again)"
                            % (co, " ".join(h[:12] for h in heads) or "<branch>", co,
                               os.path.join(st["root"], p) if p else "<patch>")}
        else:
            p = _salvage(st, co, "checkout", now)
            if p:
                saved.append(p)
        if os.path.exists(_git_path(co, "CHERRY_PICK_HEAD")) or os.path.isdir(_git_path(co, "sequencer")):
            _git(co, "cherry-pick", "--abort", check=False)
        if os.path.exists(_git_path(co, "MERGE_HEAD")):
            _git(co, "merge", "--abort", check=False)
        p = _salvage(st, co, "checkout", now)  # anything an abort left behind
        if p:
            saved.append(p)
        _adopt_committed_plan(st, now)
        resumed = []
        for t in _plan(st):
            lane = st["tasks"].setdefault(str(t["id"]), _new_lane())
            if lane["status"] == RUNNING:
                resumed.append(t["id"])  # from its last commit: its commits stay on the run branch
        finished = sorted(int(k) for k, v in st["tasks"].items() if v["status"] == FINISHED)
        summary = "%s; %d finished, %d resumed, %d saved patch(es)" % (
            "live log" if live else "state", len(finished), len(resumed), len(saved))
        _ev(st, {"ev": "resume", "mode": mode, "from": _clip(summary)}, now)
    return {"mode": mode, "finished": finished, "resume": resumed, "saved": saved, "merge": merge}


# --- run end ------------------------------------------------------------------

def _start_time(run_path):
    try:
        with open(os.path.join(run_path, "start"), encoding="utf-8") as fh:
            return float(fh.read().strip())
    except (OSError, ValueError):
        return os.path.getmtime(run_path)


def end_run(cwd, run_id, outcome, pr=None, now=None):
    """Append run.end with the run's totals."""
    with _locked(cwd, run_id) as st:
        root = st["root"]
        event = {"ev": "run.end", "outcome": _clip(outcome)}
        if pr is not None:
            event["pr"] = int(pr)
        mb = _merge_base(st) if os.path.isdir(st["checkout"]) else None
        if mb:
            event["merge_base"] = mb
        totals = _run_totals(root, run_id, now)
        event.update(totals)
        _ev(st, event, now)
        st["ended"] = outcome
        return {"outcome": outcome, "merge_base": mb, "totals": totals}


def _run_totals(root, run_id, now=None):
    """RC4/RC7 totals the live log can give: wall time, stops, rulings, deferrals,
    and tokens when dispatches reported them."""
    evs = _events(root, run_id)
    count = lambda name: sum(1 for e in evs if e.get("ev") == name)  # noqa: E731
    wall = _now(now) - _start_time(_run_dir(root, run_id))
    times = [e["t"] for e in evs if isinstance(e.get("t"), (int, float)) and not isinstance(e.get("t"), bool)]
    wall = max([wall] + times) if wall >= 0 else max(times or [0])
    # a deferral is counted once: a staged one and the issue later filed for it are the same deferral
    staged = {e.get("summary") for e in evs if e.get("ev") == "defer" and e.get("kind") == "staged"}
    filed = [e for e in evs if e.get("ev") == "defer" and e.get("kind") != "staged"]
    deferrals = len(staged) + sum(1 for e in filed if e.get("summary") not in staged)
    out = {"wall": round(max(0.0, wall), 3), "stops": count("stop"), "rulings": count("ruling"),
           "deferrals": deferrals}
    disp = [e for e in evs if e.get("ev") == "dispatch"]
    if any("tokens_in" in e or "tokens_out" in e for e in disp):
        out["tokens"] = int(sum((e.get("tokens_in") or 0) + (e.get("tokens_out") or 0) for e in disp))
    return out


def status(cwd, run_id):
    """The run's state. test_command, ci and explain come from temper.toml at the
    approved base (config_base), never from the branch under review; merge_base is
    where the default branch and the run branch meet (the security file is read there)."""
    st = _load(_root(cwd), run_id)
    cfg, mb = {}, None
    if os.path.isdir(st["checkout"]):
        cfg = load_config(st["checkout"], base=_config_base(st))
        mb = _merge_base(st)
    return {"run": run_id, "checkout": st["checkout"], "branch": st["branch"], "base": st["base"],
            "merge_base": mb, "test_command": cfg.get("test_command"), "ci": cfg.get("ci"),
            "explain": cfg.get("explain"), "docs_root": cfg.get("docs_root"),
            "plan_sha256": st.get("plan_sha256"),
            "config_base": _config_base(st), "plan": st["plan"], "gear": st.get("gear"),
            "review_gate": bool(st.get("review_gate")),
            "tasks": {k: {"status": v["status"], "path": v.get("path"), "branch": v.get("branch"),
                          "attempt": v["attempt"], "rounds": v["rounds"], "acc_fails": len(v["acc_fails"]),
                          "dispatch_failures": v["dispatch_failures"],
                          "blocker": v.get("blocker"), "commits_on_branch": v.get("commits_on_branch", [])}
                      for k, v in st["tasks"].items()},
            }


def _merge_base(st, remote=None, commit="HEAD"):
    """merge-base(<remote>/<default branch>, commit) in the run checkout: the remote's
    default (its HEAD, else main or master), else a local default branch. None when
    there is no default branch to meet."""
    co = st["checkout"]
    remotes = [remote] if remote else []
    tracked = _out(co, "config", "--get", "branch.%s.remote" % st["branch"], check=False)
    if tracked and tracked != ".":
        remotes.append(tracked)
    remotes.append("origin")
    refs = []
    for r in dict.fromkeys(remotes):
        head = _remote_head(co, r)
        refs += ["refs/remotes/%s/%s" % (r, n) for n in ([head] if head else ["main", "master"])]
    refs += ["refs/heads/%s" % n for n in sorted(_default_branches(co)) if n != st["branch"]]
    for ref in refs:
        if _git(co, "rev-parse", "--verify", "-q", ref + "^{commit}", check=False).returncode == 0:
            mb = _out(co, "merge-base", ref, commit, check=False)
            if mb:
                return mb
    return None


def merge_base(cwd, run_id, remote=None):
    """merge-base(<remote>/<default>, HEAD) for a run (see _merge_base)."""
    return _merge_base(_load(_root(cwd), run_id), remote)


# --- config (temper.toml) ----------------------------------------------------

CONFIG_FILE = "temper.toml"
DEFAULT_DOCS_ROOT = "docs/temper"
REVIEWER_TIMEOUT = 15 * 60     # second-family reviewer, seconds (RV10)
EXPLAIN_OPTIONS = ("ask", "always", "never")


def load_config(cwd=None, base=None):
    """Read the committed temper.toml at the checkout root; defaults when it is absent.

    With `base` (a commit), read it as it was at that commit (`git show
    <base>:temper.toml`), like the security file: a run's own changes can't
    redefine its reviewer, timeouts or brief settings.

    Keys: docs_root, test_command, ci (setup writes these); explain (ask, always or
    never); [models.<harness>.<tier>]
    (temper_models.py reads them); [reviewer] command, health, timeout (the
    second-family reviewer, RV10); [brief] word_budget, anti_patterns."""
    top = _toplevel(cwd)
    path = os.path.join(top, CONFIG_FILE)
    raw = None
    if base:
        proc = _git(top, "show", "%s:%s" % (base, CONFIG_FILE), check=False)
        if proc.returncode == 0:
            raw = proc.stdout
        elif _git(top, "rev-parse", "--verify", "--quiet", "%s^{commit}" % base, check=False).returncode != 0:
            raise RunError("base %s is not a commit in %s; pass the run's base commit" % (base, top))
        path = "%s:%s" % (base[:12], CONFIG_FILE)
    elif os.path.exists(path):
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError as exc:
            raise RunError("cannot read %s (%s); check its permissions" % (path, exc))
    data = {}
    if raw is not None:
        try:
            import tomllib
        except ImportError:
            raise RunError("reading %s needs Python 3.11 or newer (tomllib); run temper with python3.11+" % path)
        try:
            data = tomllib.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise RunError("%s is not valid TOML (%s); fix it, or re-run setup to rewrite it" % (path, exc))

    def want(table, key, kind, where, default):
        value = table.get(key, default)
        ok = isinstance(value, kind) and not isinstance(value, bool)
        if ok and kind is int and value <= 0:
            ok = False
        if not ok:
            raise RunError("%s: %s must be %s; fix it in %s"
                           % (path, where, {str: "a string", int: "a positive integer", list: "a list"}[kind], path))
        return value

    def table(name):
        value = data.get(name, {})
        if not isinstance(value, dict):
            raise RunError("%s: %s must be a table; write it as [%s] in %s" % (path, name, name, path))
        return value

    rev, brief = table("reviewer"), table("brief")
    cfg = {
        "path": path if raw is not None else None,
        "base": base,
        "root": top,
        "docs_root": want(data, "docs_root", str, "docs_root", DEFAULT_DOCS_ROOT).strip("/") or DEFAULT_DOCS_ROOT,
        "test_command": want(data, "test_command", str, "test_command", ""),
        "ci": want(data, "ci", list, "ci", []),
        "explain": want(data, "explain", str, "explain", "ask").strip(),
        "reviewer": {
            "command": want(rev, "command", str, "[reviewer] command", "").strip(),
            "health": want(rev, "health", str, "[reviewer] health", "").strip(),
            "timeout": want(rev, "timeout", int, "[reviewer] timeout", REVIEWER_TIMEOUT),
        },
        "brief": dict(brief),
        "has_models": "models" in data,
        "raw": raw,
    }
    if not all(isinstance(c, str) for c in cfg["ci"]):
        raise RunError("%s: ci must be a list of strings; fix it in %s" % (path, path))
    if cfg["explain"] not in EXPLAIN_OPTIONS:
        raise RunError("%s: explain must be one of %s; fix it in %s" % (path, ", ".join(EXPLAIN_OPTIONS), path))
    return cfg


# --- run start (BU2) ---------------------------------------------------------

HARNESS_EVENT = {"claude-code": "claude", "codex": "codex"}


def _default_preflight(repo, reviewer_cmd, reviewer_health, harness=None):
    import temper_preflight
    return temper_preflight.run_preflight(repo, reviewer_cmd=reviewer_cmd or None,
                                          reviewer_health=reviewer_health or None, harness=harness)


def start_run(cwd, run_id, gear, klass, harness, source=None, specs=(), harness_version=None,
              catalog=None, preflight=None, now=None):
    """Run start (BU2): preflight, pin the tier models, record `run.start`.

    Preflight failures that stop the run (HA5) are recorded as a stop; noted
    failures (the `.claude/worktrees/` ignore rule on Claude Code) come back as
    `notes`, each a fix, and work continues; a second-family reviewer that did
    not respond is recorded "not run" when the final review asks for it. `preflight` is injectable so tests never touch the network.
    The `plan` event follows from `init` once the plan exists."""
    import temper_models
    if harness not in HARNESS_EVENT:
        raise RunError("unknown harness %r; pass --harness claude-code or --harness codex" % harness)
    top = _toplevel(cwd)
    head = _out(top, "rev-parse", "HEAD", check=False)
    cfg = load_config(cwd, base=head or None)   # the committed config at the run's start
    root = _root(cwd)
    d = _run_dir(root, run_id)
    if preflight is None:
        def preflight(repo, reviewer_cmd, reviewer_health):
            return _default_preflight(repo, reviewer_cmd, reviewer_health, harness=harness)
    pre = preflight(top, cfg["reviewer"]["command"], cfg["reviewer"]["health"])
    model_cfg = None
    if cfg["has_models"]:
        model_cfg = os.path.join(d, CONFIG_FILE)  # a copy of the committed config, for temper_models.py
        with open(model_cfg, "wb") as fh:
            fh.write(cfg["raw"])
    try:
        models = temper_models.resolve(harness, catalog=catalog, config=model_cfg)
    except temper_models.ModelError as exc:
        raise RunError(str(exc).replace(model_cfg or "\0", "temper.toml"))
    _write_json(os.path.join(d, "models.json"), {"harness": harness, "models": models})
    _write_json(os.path.join(d, "preflight.json"),
                {"probes": [{"name": p["name"], "status": p["status"]} for p in pre.get("probes", [])],
                 "reviewer_run": bool(pre.get("reviewer_run")),
                 "stop": bool(pre.get("stop"))})
    st = {"run": run_id, "root": root}
    base = head
    event = {"ev": "run.start", "gear": int(gear), "class": klass, "harness": HARNESS_EVENT[harness],
             "models": {t: _clip("%s %s" % (m["model"], m["effort"])) for t, m in models.items()},
             "preflight": _clip(pre.get("summary", ""))}
    if base:
        event["base"] = base
    if source:
        event["source"] = _clip(source)
    if specs:
        event["specs"] = [str(s)[:300] for s in specs]
    if harness_version:
        event["harness_version"] = _clip(harness_version)
    _ev(st, event, now)
    stop = None
    if pre.get("stop"):
        fixes = pre.get("stop_fixes") or ["see `temper_preflight.py --repo %s`" % top]
        stop = {"condition": "environment broken: preflight failed", "recommended": fixes[0], "fixes": fixes}
        _ev(st, {"ev": "stop", "condition": stop["condition"], "recommended": _clip(fixes[0])}, now)
    for name in pre.get("alerts", []):  # HA5: gh or push failing: alert, work continues locally
        _ev(st, {"ev": "alert", "kind": "preflight",
                 "summary": _clip("preflight: %s failed; issues are staged and the push and PR commands "
                                  "are given at the end" % name)}, now)
    if pre.get("stale_base"):
        _ev(st, {"ev": "alert", "kind": "preflight",
                 "summary": "preflight: fetch from the remote failed; the base may be stale"}, now)
    return {"run": run_id, "models": models, "preflight": pre.get("summary", ""), "stop": stop,
            "notes": list(pre.get("notes", [])), "alerts": list(pre.get("alerts", [])),
            "stale_base": bool(pre.get("stale_base")), "reviewer_run": bool(pre.get("reviewer_run"))}


def run_base(cwd, run_id):
    """The run's base commit (from its state); merge-scope can move it."""
    return _load(_root(cwd), run_id)["base"]


def _config_base(st):
    """The approved commit the run started from: where temper.toml is read, never moved."""
    return st.get("config_base") or st["base"]


def config_base(cwd, run_id):
    """The commit a run reads temper.toml from (its original, approved base)."""
    return _config_base(_load(_root(cwd), run_id))


def pinned_models(cwd, run_id):
    """The models pinned at run start (BU2.2)."""
    path = os.path.join(_run_dir(_root(cwd), run_id), "models.json")
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise RunError("run %s has no pinned models; run `temper_run.py run-start %s` first" % (run_id, run_id))
    except ValueError as exc:
        raise RunError("%s is not valid JSON (%s); re-run `temper_run.py run-start %s`" % (path, exc, run_id))


# --- no test harness (BU0) ---------------------------------------------------

TEST_HARNESS_OPTIONS = ("setup", "acceptance-only")
TEST_HARNESS_QUESTION = (
    "This project has no tests temper can run. Should temper first set up a minimal test harness "
    "(recommended), or proceed with the plan's acceptance commands only?")


def test_harness_check(cwd=None, which=shutil.which):
    """Whether the project has runnable tests; when it has none, the BU0 question."""
    cfg = load_config(cwd)
    command, reason = cfg["test_command"].strip(), None
    if not command:
        import temper_setup
        command = temper_setup.detect_test_command(cfg["root"])
    if not command:
        reason = "no test command in %s and none detected" % CONFIG_FILE
    else:
        try:
            first = shlex.split(command)[0]
        except (ValueError, IndexError):
            first = ""
        if command.startswith("npm test") and _npm_placeholder(cfg["root"]):
            reason = "package.json's test script is npm's placeholder (no test specified)"
        elif not first or not (which(first) or os.path.isfile(os.path.join(cfg["root"], first))):
            reason = "test command `%s` cannot run: %s not found" % (command, first or "empty command")
    res = {"runnable": reason is None, "command": command or None, "reason": reason, "question": None}
    if reason:
        res["question"] = {"text": TEST_HARNESS_QUESTION, "options": list(TEST_HARNESS_OPTIONS),
                           "recommended": TEST_HARNESS_OPTIONS[0]}
    return res


def _npm_placeholder(top):
    try:
        with open(os.path.join(top, "package.json"), encoding="utf-8") as fh:
            script = (json.load(fh).get("scripts") or {}).get("test", "")
    except (OSError, ValueError, AttributeError):
        return False
    return "no test specified" in str(script)


def record_test_harness_answer(cwd, run_id, answer, wait=None, now=None):
    """Record the BU0 answer: a `question` event; acceptance-only is also a ruling."""
    if answer not in TEST_HARNESS_OPTIONS:
        raise RunError("answer %r is not one of %s; pass --answer setup or --answer acceptance-only"
                       % (answer, ", ".join(TEST_HARNESS_OPTIONS)))
    st = {"run": run_id, "root": _root(cwd)}
    _run_dir(st["root"], run_id)
    event = {"ev": "question", "phase": "test-harness", "recommended": TEST_HARNESS_OPTIONS[0],
             "answer": answer, "matched": answer == TEST_HARNESS_OPTIONS[0]}
    if wait is not None:
        event["wait"] = max(0.0, float(wait))
    _ev(st, event, now)
    if answer == "acceptance-only":
        _ev(st, {"ev": "ruling", "ruling": "no test harness: acceptance commands only",
                 "summary": "user chose to proceed without a test harness (BU0)"}, now)
    return {"answer": answer, "recorded": True}


# --- tamper scan and disposition in the task loop (BU3.3, BU3.5) ------------

def _review_target(st, task):
    """(tag, repo dir, task start, run base) for a task number or 'final'."""
    if str(task) == "final":
        _check_checkout(st)
        return "final", st["checkout"], st["base"], st["base"]
    n = int(task)
    lane = _task(st, n)
    if lane["status"] not in OPEN:
        raise RunError("task %d is not running (status %s); start it with `temper_run.py start %s %d`"
                       % (n, lane["status"], st["run"], n))
    return n, _where(st, lane), lane["start"], st["base"]


# How open flags close on a task with a reviewer (RV8.4); {0} is the run, {1} the task.
_REVIEW_FLAGS = ("or have the task's reviewer judge it: give the reviewer the open flags, then `temper_run.py dispose "
                 "{0} {1} --verdict <file>` and `temper_run.py reviewed {0} {1} --round <r>` (with nothing open, it "
                 "accepts them, unless a finding that matters has unverified evidence: resume the reviewer for a "
                 "corrected quote, then dispose and record that verdict)")


def _still_accepted(st, commit):
    """{path: flags accepted}. An acceptance whose file is at another version at `commit` is
    forgotten for good (RV8.5)."""
    import temper_tamper
    memory = st.get("tamper_accepted", {})
    for path in [p for p, a in memory.items() if a["blob"] != temper_tamper.blob_at(st["checkout"], commit, p)]:
        del memory[path]
    return {path: list(a["flags"]) for path, a in memory.items()}


def _accept_flags(st, tag, tam, ruling, now=None):
    """Accept a scan's open flags, with the version of each flagged file (RV8.5), and record the ruling."""
    import temper_tamper
    memory = st.setdefault("tamper_accepted", {})
    for f in tam["flags"]:
        blob = temper_tamper.blob_at(st["checkout"], tam["head"], f["path"])
        if memory.get(f["path"], {}).get("blob") != blob:
            memory[f["path"]] = {"blob": blob, "flags": []}
        memory[f["path"]]["flags"].append([f["kind"], f.get("detail")])
    tam["open"] = False
    event = {"ev": "ruling", "ruling": _clip(ruling),
             "summary": _clip("accepted tamper flags: %s" % ", ".join(sorted({f["kind"] for f in tam["flags"]})))}
    if tag != "final":
        event["task"] = tag
    _ev(st, event, now)


def tamper_check(cwd, run_id, task, approval=None, now=None):
    """Tamper-scan a task's committed diff (or the whole change, for 'final').

    Tamper flags don't go through disposition. An open flag on a task blocks
    finishing it until a re-scan has none open: the edit was reverted, or the
    flag accepted (RV8.4). `flags` holds the open ones, `accepted` those
    accepted before in a file unchanged since. Every scan of a task, and a final
    scan with a flag to report or clear, is recorded as a `tamper` event (kind
    `clean` when none is open)."""
    import temper_tamper
    with _locked(cwd, run_id) as st:
        tag, where, start, _base = _review_target(st, task)
        root = st["root"]
        head = _out(where, "rev-parse", "HEAD")
        if tag == "final":
            # spec edits are checked from the original approved base, never from a base
            # merge-scope moved: an approval later than it is clamped back to it.
            orig = _config_base(st)
            if approval is None or not _is_ancestor(where, approval, orig):
                approval = orig
    try:
        amend = temper_tamper.load_amendments(run_id, root)
        res = temper_tamper.scan(where, start, head, approval=approval, amendments=amend)
    except temper_tamper.TamperError as exc:
        raise RunError(str(exc))
    with _locked(cwd, run_id) as st:
        left, flags, accepted = _still_accepted(st, head), [], []
        for f in res["flags"]:
            known, flag = left.get(f["path"], []), [f["kind"], f["detail"]]
            if flag in known:
                known.remove(flag)  # one acceptance covers one of several equal flags
                accepted.append(f)
            else:
                flags.append(f)
        holder = st.setdefault("tamper_final", {}) if tag == "final" else _task(st, tag)
        prior = holder.get("tamper") or {}
        holder["tamper"] = {"open": bool(flags), "head": head, "flags": flags}
        if flags or (tag != "final") or prior.get("open"):
            event = {"ev": "tamper", "kind": _clip(",".join(sorted({f["kind"] for f in flags})) or "clean"),
                     "paths": sorted({f["path"][:300] for f in flags})}
            if tag != "final":
                event["task"] = tag
            _ev(st, event, now)
    return {"task": tag, "open": bool(flags), "flags": flags, "accepted": accepted, "spec_changes": res["spec_changes"]}


def tamper_ack(cwd, run_id, task, ruling, now=None):
    """Accept open tamper flags at final review, or on a task without a reviewer (RV8.4), as a ruling."""
    if not (ruling or "").strip():
        raise RunError("tamper-ack needs --ruling <why the flagged edit is legitimate>")
    with _locked(cwd, run_id) as st:
        if str(task) == "final":
            running = [k for k, v in st["tasks"].items() if v["status"] == RUNNING]
            if running:  # its flags are its reviewer's to accept
                raise RunError("task %s is still running; finish it (`temper_run.py finish %s %s`) or block it "
                               "(`temper_run.py block %s %s --summary <why>`), scan `final` again, then accept"
                               % (running[0], run_id, running[0], run_id, running[0]))
            holder, tag = st.setdefault("tamper_final", {}), "final"
        else:
            tag = int(task)
            holder = _task(st, tag)
            if _needs_review(st, tag):
                raise RunError("task %d has a reviewer, so its tamper flags aren't yours to accept; have the worker "
                               "revert the edit, %s" % (tag, _REVIEW_FLAGS.format(run_id, tag)))
        tam = holder.get("tamper") or {}
        if not tam.get("open"):
            raise RunError("task %s has no open tamper flags; run `temper_run.py tamper %s %s` first"
                           % (tag, run_id, tag))
        _accept_flags(st, tag, tam, "tamper ack: %s" % ruling, now)
        return {"task": tag, "acked": True}


def plan_area(st):
    """The plan's area: every task's Files, as globs (RV4)."""
    area = []
    for t in _plan(st):
        for f in t["files"]:
            if f not in area:
                area.append(f)
    return area


FINAL_REVIEWERS = ("main", "security", "second-family")


def _merge_commit(where, merge=None):
    """(sha, first parent) of a merge commit: `merge`, or the checkout's HEAD."""
    sha = _out(where, "rev-parse", "--verify", "%s^{commit}" % (merge or "HEAD"), check=False)
    if not sha:
        raise RunError("%s is not a commit; pass the merge commit with --merge <sha>" % (merge or "HEAD"))
    parents = _out(where, "rev-list", "--parents", "-n", "1", sha).split()[1:]
    if len(parents) < 2:
        raise RunError("%s is not a merge commit; commit the merge of the default branch first, or pass "
                       "--merge <sha>" % sha[:12])
    return sha, parents[0]


def dispose_review(cwd, run_id, task, verdict, area=None, defer=(), now=None, reviewer=None, merge=None):
    """Dispose a reviewer verdict through temper_dispose (RV3, RV4) and record it.

    Round state lives under the run: `dispose-<task>.json` for a task,
    `dispose-final-<reviewer>.json` for each final reviewer (main, security,
    second-family; default main), so one reviewer's verdict never resolves
    another's findings, and `dispose-merge.json` for the review of a follow-up's
    merge of the default branch (task `merge`; base: the merge's first parent).
    Each finding is added to `findings.jsonl` there for the PR body. Records the
    `verdict` event, an `alert` per human-action finding, a `ruling` per fix in
    older code inside the plan's area, a staged `defer` per deferral, and a
    `stop` on a real fork. `verdict` is the verdict, or the path of its file. A task's
    last disposition (its HEAD and open count) is kept for `reviewed`; an invalid
    verdict leaves none. With the tamper gate on, a task's HEAD must be scanned first (RV8.4)."""
    import temper_dispose
    if reviewer is not None and str(task) != "final":
        raise RunError("--reviewer is for final review; drop it, or pass task `final`")
    if merge is not None and str(task) != "merge":
        raise RunError("--merge is for the merge review; pass task `merge`")
    if reviewer is not None and reviewer not in FINAL_REVIEWERS:
        raise RunError("unknown final reviewer %r; pass --reviewer %s" % (reviewer, "|".join(FINAL_REVIEWERS)))
    with _locked(cwd, run_id) as st:
        if str(task) == "merge":
            _check_checkout(st)
            tag, where = "merge", st["checkout"]
            merge_sha, base = _merge_commit(where, merge)
            start = base
            state_name = "dispose-merge.json"
            if not area:
                raise RunError("the merge review needs the files it covered; pass --area <file> for each "
                               "conflicted file")
            mparents = _out(where, "rev-list", "--parents", "-n", "1", merge_sha).split()[1:]
            changed = set(_merge_extra_paths(where, merge_sha, mparents))
            for a in area:
                if any(ch in a for ch in "*?[]!\\") or a != a.strip():
                    raise RunError("--area %r is not a literal path; a merge review names each file it "
                                   "covered, with no glob characters" % a)
                if a not in changed:
                    raise RunError("--area %s is not a file the merge changed beyond a clean auto-merge (%s); "
                                   "pass only the files the merge resolved or edited"
                                   % (a, ", ".join(sorted(changed)[:5]) or "none"))
        else:
            tag, where, start, base = _review_target(st, task)
            if tag != "final":
                lane = _task(st, tag)
                if st.get("tamper_gate") and (lane.get("tamper") or {}).get("head") != _out(where, "rev-parse", "HEAD"):
                    raise RunError("task %d's latest commit has no tamper scan; run `temper_run.py tamper %s %d`, then "
                                   "resume the reviewer with the open flags and dispose its new verdict"
                                   % (tag, run_id, tag))
                lane["disposed"] = None  # until this verdict proves valid
            state_name = ("dispose-final-%s.json" % (reviewer or "main")) if tag == "final" else \
                "dispose-%s.json" % tag
            if st.get("klass") == "follow-up":
                # A follow-up's PR already holds earlier runs' changes: they are this PR's code,
                # never "older code", so disposition runs against the default branch's merge-base.
                base = _merge_base(st) or base
        head = _out(where, "rev-parse", "HEAD")
        root = st["root"]
        area = list(area) if area is not None else plan_area(st)
    if isinstance(verdict, str):
        verdict = _read_verdict(verdict)
    d = _run_dir(root, run_id)
    state_path = os.path.join(d, state_name)
    if tag == "merge" and os.path.exists(state_path):
        try:
            with open(state_path, encoding="utf-8") as fh:
                prior = (json.load(fh) or {}).get("merge") or {}
        except (OSError, ValueError):
            prior = {}
        if prior.get("sha") and prior["sha"] != merge_sha:
            raise RunError("%s reviews merge %s, not %s; a follow-up run reviews one merge (start a new run "
                           "for another)" % (state_name, prior["sha"][:12], merge_sha[:12]))
    try:
        out = temper_dispose.dispose(verdict, where, base, area=area,
                                     state_path=state_path, defer=list(defer), since=start)
    except temper_dispose.DisposeError as exc:
        raise RunError(str(exc))
    if tag == "merge":  # merge-scope checks the reviewed merge, its parents and its area
        with open(state_path, encoding="utf-8") as fh:
            mstate = json.load(fh)
        parents = _out(where, "rev-list", "--parents", "-n", "1", merge_sha).split()[1:]
        mstate["merge"] = {"sha": merge_sha, "parents": parents, "area": sorted(set(area))}
        _write_json(state_path, mstate)
    rec = {"run": run_id, "root": root}
    task_field = {} if tag in ("final", "merge") else {"task": tag}
    findings = [{"id": _clip(r["id"]), "location": str(r["location"])[:300], "evidence_ok": r["evidence_ok"],
                 "where": r["where"], "effect": r["effect"], "severity": r["severity"],
                 "outcome": r["outcome"], "summary": _clip(r["summary"])} for r in out["dispositions"]]
    _ev(rec, dict({"ev": "verdict", "findings": findings}, **task_field), now)
    with open(os.path.join(d, "findings.jsonl"), "a", encoding="utf-8") as fh:
        for r in out["dispositions"]:
            fh.write(json.dumps({"task": tag, "reviewer": reviewer or ("main" if tag == "final" else None),
                                 "round": out["round"], "id": r["id"], "location": r["location"],
                                 "summary": _clip(r["summary"]), "effect": r["effect"], "severity": r["severity"],
                                 "matters": r["matters"], "reason": _clip(r["reason"]),
                                 "outcome": r["outcome"], "alert": r["disposition"] == temper_dispose.ALERT,
                                 "unverified": r["unverified"], "security": r["security"],
                                 "security_outside_plan": r["security_outside_plan"]}, sort_keys=True) + "\n")
    for r in out["dispositions"]:
        if r["disposition"] == temper_dispose.ALERT:
            _ev(rec, dict({"ev": "alert", "kind": "reviewer", "summary": _clip(r["summary"])}, **task_field), now)
        if r["outcome"] == temper_dispose.DEFER:  # FL12: staged until filed; filing records kind issue
            _ev(rec, dict({"ev": "defer", "kind": "staged", "summary": _clip(r["summary"])}, **task_field), now)
        if r["outcome"] == temper_dispose.FIX_RULING:
            _ev(rec, dict({"ev": "ruling", "ruling": _clip("fix older code in the plan's area: %s" % r["location"]),
                           "summary": _clip(r["summary"])}, **task_field), now)
    stop = None
    if out["stop"]:
        fork = next(r for r in out["dispositions"] if r["stop"])
        stop = {"condition": _clip("real fork: security fix changes relied behaviour (%s)" % fork["location"]),
                "recommended": "decide whether to change the relied-on behaviour"}
        _ev(rec, dict({"ev": "stop", "condition": stop["condition"], "recommended": stop["recommended"]},
                      **task_field), now)
    if tag == "final":  # the HEAD this reviewer's verdict covers; render checks it (FL13)
        with _locked(cwd, run_id) as st:
            st["final_heads"] = _final_heads(st) + [head]
            st.setdefault("final_reviews", {})[reviewer or "main"] = {"head": head, "round": out["round"]}
    fix = [r for r in out["dispositions"] if r["outcome"] in (temper_dispose.FIX, temper_dispose.FIX_RULING)]
    out["fix_list"] = [{"id": r["id"], "location": r["location"], "summary": r["summary"]} for r in fix]
    out["open"] = len(fix)
    out["stop"] = stop
    if task_field:  # an open real fork holds the task too, until it is fixed or the user keeps it (`block`)
        out["open"] = sum(r["outcome"] in MERGE_BLOCKING for r in out["dispositions"])
        with _locked(cwd, run_id) as st:
            _task(st, tag)["disposed"] = {"head": head, "open": out["open"], "unverified": any(
                r["unverified"] and (r["security"] or r["matters"] != "no") for r in out["dispositions"])}
    return out


# --- final review rounds, counted per PR (RV7) --------------------------------

ASK_FIX = ("show the user what `temper_run.py final-round %s` reports, and record what they choose with "
           "`--answer ship|cut|rethink|round --recommended <choice>`")
FINAL_CHECKS = {"suite": "the full test suite", "ci": "a CI command", "audit": "the dependency audit"}
CHECK_KEY = "check:"  # open items that are not findings


def _final_heads(st):
    """The commits a run's final reviewers covered, oldest first: a round each, once repeats
    are dropped. State from before `final_heads` has only the last one; a stand-in is added for each earlier round."""
    if "final_heads" in st:
        return st["final_heads"]
    last = max((st.get("final_reviews") or {}).values(), key=lambda r: r["round"], default=None)
    return ["%s round %d" % (st["run"], n) for n in range(1, last["round"])] + [last["head"]] if last else []


def _to_review(st):
    """The newest commit that needs a final review: doc-sync's `docs` commits don't."""
    return _out(st["checkout"], "-c", "log.showSignature=false", "log", "-1", "--format=%H", "--invert-grep",
                "--grep=^Temper-Task: docs$")


NO_BASE = "any earlier run (no default branch to compare with)"


def pr_runs(st):
    """Every run on the PR, this one included: those a Temper-Run trailer on its commits names."""
    trailers = _out(st["checkout"], "-c", "log.showSignature=false", "log", "--reverse",
                    "--format=%(trailers:key=Temper-Run,valueonly)", "%s..HEAD" % (_merge_base(st) or _config_base(st)))
    return list(dict.fromkeys(trailers.split() + [st["run"]]))


def final_state(st):
    """The PR's final review so far, over this run and every run named by a Temper-Run
    trailer on its commits: `heads` and `rounds`; `uncounted` runs (no record here);
    `waiting` final reviewers that have not covered the latest commit, and `absent` ones
    recorded as unable to run on it (never a pass: what they left open stays open); what is `open`
    and needs a fix or the user's decision, as {key: text}; and the user's `answer`, if it
    covers all of that (its `keys`). A `ship` also covers only the `latest` commit."""
    co, root, run_id = st["checkout"], st["root"], st["run"]
    heads, uncounted = [], [] if _merge_base(st) else [NO_BASE]
    for rid in pr_runs(st):
        try:
            other = st
            if rid != run_id:
                with open(os.path.join(temper_record.run_dir(rid, root), "state.json"), encoding="utf-8") as fh:
                    other = json.load(fh)
            heads += _final_heads(other)
        except (temper_record.RecordError, OSError, ValueError):
            uncounted.append(rid)
    heads = list(dict.fromkeys(heads))
    latest, waiting, absent, open_ = _to_review(st), [], [], {}
    for name in FINAL_REVIEWERS:
        path = os.path.join(_run_dir(root, run_id), "dispose-final-%s.json" % name)
        state = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    state = json.load(fh)
            except (OSError, ValueError) as exc:
                raise RunError("cannot read %s (%s); delete it and dispose that reviewer's verdict again" % (path, exc))
        covered = ((st.get("final_reviews") or {}).get(name) or {}).get("head")
        if not (covered and _is_ancestor(co, latest, covered)):
            if (st.get("final_absent") or {}).get(name) == latest:
                absent.append(name)
            elif state or (name == "main" and st.get("gear") != 1):
                waiting.append(name)
        open_.update({fid: "%s (%s)" % (e["summary"], e["location"]) for fid, e in state.get("findings", {}).items()
                      if e["status"] == "open" and e.get("outcome") in MERGE_BLOCKING})
    for check, head in (st.get("final_failed") or {}).items():
        if head == latest:
            open_["%s%s@%s" % (CHECK_KEY, check, head)] = "%s fails" % FINAL_CHECKS[check]
    tamper = (st.get("tamper_final") or {}).get("tamper") or {}
    if tamper.get("open") and _is_ancestor(co, latest, tamper["head"]):
        open_["%stamper@%s" % (CHECK_KEY, latest)] = "the final tamper scan has open flags"
    said = st.get("final_answer") or {}
    keys = [*open_, *("absent:%s@%s" % (name, latest) for name in absent)]
    covers = (said.get("rounds") == len(heads) and set(keys) <= set(said.get("open", []))
              and (said["answer"] != "ship" or said.get("commit") == latest))
    return {"heads": heads, "rounds": len(heads), "uncounted": uncounted, "waiting": waiting, "absent": absent,
            "latest": latest, "keys": keys, "open": open_, "answer": said["answer"] if covers else None}


def _pr_lines(st, head):
    """Lines the PR adds and removes at `head`, against the default branch it had merged by
    then; None when that commit isn't known here."""
    co = st["checkout"]
    if _git(co, "rev-parse", "-q", "--verify", "%s^{commit}" % head, check=False).returncode != 0:
        return None
    rows = [line.split("\t") for line in
            _out(co, "diff", "--numstat", "-M", *DIFF_FLAGS, _merge_base(st, commit=head) or _config_base(st),
                 head).splitlines()]
    return {"added": sum(int(r[0]) for r in rows if r[0] != "-"),
            "removed": sum(int(r[1]) for r in rows if r[1] != "-")}


def final_round(cwd, run_id, failed=(), answer=None, recommended=None, wait=None, now=None, absent=()):
    """Report RV7's round limit for the PR, or record the user's answer to its stop.

    failed: final checks that failed on this commit (`none`: they pass now); the tamper
    scan's flags are read from the run. absent: reviewers that can't run on this commit, so
    the stop doesn't wait for them. An answer covers what is open now and the current
    round count, so the next review's findings ask again. `ship` makes what is open blockers."""
    with _locked(cwd, run_id) as st:
        _check_checkout(st)
        if failed:
            st["final_failed"] = {c: _to_review(st) for c in failed if c != "none"}
        if absent:
            st["final_absent"] = dict(st.get("final_absent") or {}, **{name: _to_review(st) for name in absent})
        final = final_state(st)
        rounds, open_ = final["rounds"], final["open"]
        now_lines, first = _pr_lines(st, "HEAD"), _pr_lines(st, final["heads"][0]) if rounds else None
        show = lambda g: "+%(added)d -%(removed)d" % g if g else "not known"  # noqa: E731
        condition = _clip("final review: %d round(s), %d to fix; PR lines %s, at first review %s"
                          % (rounds, len(open_), show(now_lines), show(first)))
        if answer:
            if final["waiting"]:
                raise RunError("the %s final reviewer(s) have not reported on the latest commit; dispose their "
                               "verdicts (`temper_run.py dispose %s final --reviewer ...`), or name one that can't run "
                               "with --absent, then ask the user"
                               % (", ".join(final["waiting"]), run_id))
            if not recommended:
                raise RunError("--answer needs --recommended ship|cut|rethink: the choice you recommended")
            if not open_ and rounds < MAX_FINAL_ROUNDS:
                raise RunError("there is nothing to ask: nothing needs a fix after %d round(s); drop --answer" % rounds)
            missing = ["the %s final reviewer could not run on the latest commit" % name for name in final["absent"]]
            for text in [*open_.values(), *missing] if answer == "ship" else ():
                _ev(st, {"ev": "blocker", "summary": _clip(text)}, now)
            event = {"ev": "stop", "condition": condition, "recommended": recommended, "answer": answer,
                     "matched": answer == recommended}
            _ev(st, event if wait is None else dict(event, wait=wait), now)
            st["final_answer"] = {"answer": answer, "rounds": rounds, "commit": final["latest"], "open": final["keys"]}
            final["answer"] = answer
        stop = None
        if open_ and rounds >= MAX_FINAL_ROUNDS and not final["waiting"] and not final["answer"]:
            stop = {"condition": condition, "options": ["ship", "cut", "rethink"]}
        return {"rounds": rounds, "open": list(open_.values()), "waiting": final["waiting"], "absent": final["absent"],
                "uncounted": final["uncounted"], "growth": {"now": now_lines, "first_review": first},
                "answer": final["answer"], "stop": stop}


MERGE_BLOCKING = ("fix", "fix-ruling", "fork")  # open findings that keep the merge unreviewed


def _merge_extra_paths(where, sha, parents):
    """Paths where a merge's tree differs from a clean auto-merge of its parents
    (`git merge-tree --write-tree`): conflict resolutions and anything else the
    merge commit introduced."""
    proc = _git(where, "merge-tree", "--write-tree", "--no-messages", parents[0], parents[1], check=False)
    if proc.returncode not in (0, 1):
        raise RunError("`git merge-tree --write-tree` failed in %s; it needs git 2.38 or later" % where)
    auto = _text(proc.stdout).split("\n", 1)[0].strip()
    diff = _out(where, "diff", "--name-only", "--no-renames", auto, sha)
    return sorted(p for p in diff.splitlines() if p)


def merge_scope(cwd, run_id, merge=None, now=None):
    """After a follow-up merged the default branch (FL11.4) and that merge's review
    was disposed, move the run's base to the merge commit, so final review,
    `tamper final` and final dispose cover only the run's own work since it. A ruling.

    Refuses unless: the merge's first parent is the current run base (so no committed
    work is skipped: a follow-up merges before its tasks); the merge introduced
    nothing beyond a clean auto-merge outside the reviewed --area files; and
    dispose-merge.json reviewed this merge and has no open real defect."""
    with _locked(cwd, run_id) as st:
        _check_checkout(st)
        where = st["checkout"]
        sha, parent1 = _merge_commit(where, merge)
        if not _is_ancestor(where, sha, "HEAD"):
            raise RunError("merge %s is not on the run branch; pass a merge commit from `git log`" % sha[:12])
        if parent1 != st["base"]:
            raise RunError("merge %s's first parent %s is not the run base %s, so moving the base would skip "
                           "work no merge review covered; merge the default branch before any task work, in "
                           "a new follow-up run" % (sha[:12], parent1[:12], st["base"][:12]))
        path = os.path.join(_run_dir(st["root"], run_id), "dispose-merge.json")
        try:
            with open(path, encoding="utf-8") as fh:
                mstate = json.load(fh)
        except FileNotFoundError:
            raise RunError("the merge's review has not been disposed; run `temper_run.py dispose %s merge "
                           "--verdict <file> --area <file>` first" % run_id)
        except ValueError as exc:
            raise RunError("%s is not valid JSON (%s); dispose the merge review again" % (path, exc))
        info = mstate.get("merge") or {}
        if info.get("sha") != sha:
            raise RunError("dispose-merge.json reviewed merge %s, not %s; review and dispose this merge with "
                           "`temper_run.py dispose %s merge --merge %s ...`"
                           % ((info.get("sha") or "none")[:12], sha[:12], run_id, sha[:12]))
        open_ = sorted(fid for fid, e in (mstate.get("findings") or {}).items()
                       if isinstance(e, dict) and e.get("status") == "open" and e.get("outcome") in MERGE_BLOCKING)
        if open_:
            raise RunError("the merge review still has %d open finding(s) (%s); fix them and dispose a "
                           "verification review of the merge first" % (len(open_), ", ".join(open_[:3])))
        parents = _out(where, "rev-list", "--parents", "-n", "1", sha).split()[1:]
        area = set(info.get("area") or [])
        extra = [p for p in _merge_extra_paths(where, sha, parents) if p not in area]  # exact paths only
        if extra:
            raise RunError("merge %s changes %s beyond a clean auto-merge, outside the reviewed area; review "
                           "those files too (dispose the merge again with an --area for each)"
                           % (sha[:12], ", ".join(extra[:5])))
        old = st["base"]
        st.setdefault("config_base", old)  # temper.toml stays read from the approved base
        st["base"] = sha
        _ev(st, {"ev": "ruling", "ruling": _clip("run base moved to merge %s" % sha[:12]),
                 "summary": _clip("final review covers only this run's work since the merge (was %s)"
                                  % old[:12])}, now)
        return {"run": run_id, "base": sha, "previous_base": old, "config_base": _config_base(st)}


# --- second-family reviewer (RV10) -------------------------------------------

NOT_RUN, RAN = "not run", "ran"


def _not_run(rec, reason, duration, task_field, now):
    """Record a second-family reviewer that did not review (RV10). `duration` is None
    when it never started (no `duration` key); the time it ran when it started and
    then failed."""
    reason = _clip(reason, 80)
    event = {"ev": "dispatch", "role": "second-family", "outcome": _clip("not run: %s" % reason)}
    if duration is not None:
        event["duration"] = round(duration, 3)
    _ev(rec, dict(event, **task_field), now)
    return {"status": NOT_RUN, "reason": reason, "verdict": None}


def _run_group(argv, cwd, env, timeout):
    """Run argv in its own process group with no stdin; on timeout kill the whole
    group (children included), then raise TimeoutExpired."""
    kw = {}
    if os.name == "posix":
        kw["start_new_session"] = True
    else:
        kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, **kw)
    try:
        out, _err = proc.communicate(timeout=timeout)
        return proc.returncode, out
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            import signal
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
        else:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            proc.kill()
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        raise


def run_specs(st):
    """The spec files the run's plan delivers ([spec#section] refs), as repo paths."""
    cfg = load_config(st["checkout"], base=_config_base(st))
    out = []
    for t in _plan(st):
        for ref in t["spec_refs"]:
            path = "%s/specs/%s.md" % (cfg["docs_root"], ref.split("#", 1)[0])
            if path not in out and os.path.isfile(os.path.join(st["checkout"], path)):
                out.append(path)
    return out


def second_family_review(cwd, run_id, specs=(), base=None, head="HEAD", task="final", timeout=None, now=None):
    """Run the configured second-family reviewer ([reviewer] command in temper.toml,
    read from the run's base commit so the change can't redefine its own reviewer).

    The command gets no prompts (stdin is /dev/null) and a timeout; on timeout its
    whole process group is killed. It finds the diff and the specs in files named
    by $TEMPER_DIFF_FILE and $TEMPER_SPECS_FILE (or the `{diff}` and `{specs}`
    placeholders in the command) and prints a verdict (schemas/verdict.json, path
    in $TEMPER_VERDICT_SCHEMA) on stdout. Specs default to those the run's plan
    delivers. No command, no response at preflight, a timeout, a non-zero exit,
    no output or an invalid verdict: recorded "not run", never a pass."""
    import temper_dispose
    root = _root(cwd)
    d = _run_dir(root, run_id)
    try:
        st = _load(root, run_id)
    except RunError:
        st = None
    if base is None:
        if st is None:
            raise RunError("no base for the second-family review; pass --base <sha> (the run's base commit)")
        base = st["base"]
    cfg = load_config(cwd, base=_config_base(st) if st else base)
    top = cfg["root"]
    rec = {"run": run_id, "root": root}
    task_field = {} if str(task) == "final" else {"task": int(task)}
    command = cfg["reviewer"]["command"]
    if not command:
        return _not_run(rec, "not configured ([reviewer] command in %s)" % CONFIG_FILE, None, task_field, now)
    try:
        with open(os.path.join(d, "preflight.json"), encoding="utf-8") as fh:
            if json.load(fh).get("reviewer_run") is False:
                return _not_run(rec, "did not respond at preflight", None, task_field, now)
    except (OSError, ValueError):
        pass
    if not specs and st is not None:
        specs = run_specs(st)
    diff = _text(_git(top, "diff", *DIFF_FLAGS, "%s...%s" % (base, head)).stdout)
    tmp = tempfile.mkdtemp(prefix="temper-second-family-")
    t0 = time.time()
    try:
        diff_file, specs_file = os.path.join(tmp, "change.diff"), os.path.join(tmp, "specs.md")
        with open(diff_file, "w", encoding="utf-8") as fh:
            fh.write(diff)
        with open(specs_file, "w", encoding="utf-8") as fh:
            for sp in specs:
                p = _checkout_file(top, sp)
                try:
                    with open(p, encoding="utf-8") as sf:
                        fh.write("<!-- spec: %s -->\n%s\n" % (os.path.relpath(p, top), sf.read()))
                except OSError as exc:
                    raise RunError("cannot read spec %s (%s); pass specs that exist in the run checkout" % (sp, exc))
        try:
            argv = [a.replace("{diff}", diff_file).replace("{specs}", specs_file) for a in shlex.split(command)]
        except ValueError as exc:
            return _not_run(rec, "bad command (%s)" % exc, None, task_field, now)
        if not argv:
            return _not_run(rec, "empty command", None, task_field, now)
        env = dict(os.environ, TEMPER_DIFF_FILE=diff_file, TEMPER_SPECS_FILE=specs_file,
                   TEMPER_VERDICT_SCHEMA=temper_dispose.SCHEMA_PATH, TEMPER_RUN=run_id)
        limit = timeout or cfg["reviewer"]["timeout"]
        try:
            code, out = _run_group(argv, top, env, limit)
        except subprocess.TimeoutExpired:
            return _not_run(rec, "timed out after %ds" % limit, time.time() - t0, task_field, now)
        except OSError as exc:
            return _not_run(rec, "could not start %s (%s)" % (argv[0], exc.strerror or exc),
                            None, task_field, now)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    dur = time.time() - t0
    if code != 0:
        return _not_run(rec, "exit %d" % code, dur, task_field, now)
    text = _text(out).strip()
    if not text:
        return _not_run(rec, "returned no verdict", dur, task_field, now)
    try:
        verdict = json.loads(text)
    except ValueError:
        return _not_run(rec, "output is not JSON", dur, task_field, now)
    try:
        errors = temper_dispose.validate_verdict(verdict)
    except temper_dispose.DisposeError as exc:
        raise RunError(str(exc))
    if errors:
        return _not_run(rec, "invalid verdict: %s" % errors[0], dur, task_field, now)
    _ev(rec, dict({"ev": "dispatch", "role": "second-family", "duration": round(dur, 3),
                   "outcome": "ran: %d finding(s)" % len(verdict["findings"])}, **task_field), now)
    return {"status": RAN, "reason": None, "verdict": verdict}


def _checkout_file(top, path):
    """A spec path checked to be a regular file inside the checkout `top`: no `..` out
    of it, no symlink anywhere on the way. Returns the absolute path."""
    fix = "pass a spec file inside the run checkout %s, by its path in the repo" % top
    lex = os.path.normpath(path if os.path.isabs(path) else os.path.join(top, path))
    rel = os.path.relpath(lex, top)
    if rel == "." or rel.startswith(".." + os.sep) or rel == ".." or os.path.isabs(rel):
        raise RunError("spec %s is outside the run checkout; %s" % (path, fix))
    cur = top
    for part in rel.split(os.sep):
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            raise RunError("spec %s goes through a symlink (%s); symlinks are refused; %s"
                           % (path, os.path.relpath(cur, top), fix))
    real = os.path.realpath(lex)
    if not real.startswith(top.rstrip(os.sep) + os.sep) or not os.path.isfile(real):
        raise RunError("spec %s is not a file inside the run checkout; %s" % (path, fix))
    return real


def _read_verdict(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except OSError as exc:
        raise RunError("cannot read verdict %s (%s); pass the reviewer's verdict file with --verdict" % (path, exc))
    except ValueError as exc:
        raise RunError("verdict %s is not JSON (%s); resume the reviewer once with this error (RV2.5)" % (path, exc))


# --- cleanup of merged runs (FL1.7) -------------------------------------------

GH_TIMEOUT = 20
NET_TIMEOUT = 30
LOCAL_GIT_TIMEOUT = 60


def _q(argv):
    return " ".join(shlex.quote(str(a)) for a in argv)


def _run_tool(argv, cwd, timeout):
    """Run argv with no stdin and no prompts; (rc, stdout, stderr). A missing
    binary or a timeout comes back as a failing code, never raises."""
    env = _env({"GH_PROMPT_DISABLED": "1", "GIT_ASKPASS": shutil.which("false") or "/usr/bin/false"})
    try:
        proc = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True, timeout=timeout, env=env)
    except FileNotFoundError:
        return 127, "", "%s not found; install it" % argv[0]
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after %ds" % timeout
    return proc.returncode, proc.stdout, proc.stderr


def _last_line(text):
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    return lines[-1] if lines else ""


def _cleanup_candidates(root):
    """temper's own run checkouts that still exist: a folder in one of the
    checkout dirs named for a run id with a record in either record folder."""
    runs = temper_record.list_runs(root)
    found = []
    for parts in temper_record.CHECKOUT_DIRS:
        base = os.path.join(root, *parts)
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        real_base = os.path.realpath(base)
        for name in names:
            path = os.path.join(real_base, name)
            # a folder there, never a symlink: one named for a run could point at any worktree
            if (temper_record.RUN_ID_RE.fullmatch(name) and not os.path.islink(path) and os.path.isdir(path)
                    and name in runs):
                found.append((name, path))
    return found


def _worktree_branch(path):
    """(is its own worktree, checked-out branch or None)."""
    rc, top, _ = _run_tool(["git", "-C", path, "rev-parse", "--show-toplevel"], path, LOCAL_GIT_TIMEOUT)
    if rc != 0 or os.path.realpath(top.strip()) != path:
        return False, None
    rc, out, _ = _run_tool(["git", "-C", path, "symbolic-ref", "--short", "-q", "HEAD"], path, LOCAL_GIT_TIMEOUT)
    return True, ((out.strip() or None) if rc == 0 else None)


def _live_runs_by_branch(root):
    """{branch: [run ids]} for runs with a live log (active or stopped), and the
    live runs whose branch can't be told."""
    runs = temper_record.list_runs(root)
    by_branch, unknown = {}, []
    for name, rdir in runs.items():
        if not os.path.exists(os.path.join(rdir, "live.jsonl")):
            continue
        branch = None
        try:
            with open(os.path.join(rdir, "state.json"), encoding="utf-8") as fh:
                branch = json.load(fh).get("branch")
        except (OSError, ValueError, AttributeError):
            branch = None
        if not branch:
            for path in temper_record.run_checkouts(root, name):
                if os.path.isdir(path):
                    ok, branch = _worktree_branch(os.path.realpath(path))
                    if ok and branch:
                        break
                    branch = None
        if branch:
            by_branch.setdefault(branch, []).append(name)
        else:
            unknown.append(name)
    return by_branch, unknown


def _pr_for_branch(root, branch, gh, timeout):
    """(pr dict or None, error or None). Only PRs from this repository count, never
    a fork's. The newest open PR wins; else the newest merged one; else the
    newest closed one."""
    argv = ["gh", "pr", "list", "--head", branch, "--state", "all",
            "--json", "number,state,headRefOid,url,isCrossRepository", "--limit", "20"]
    rc, out, err = gh(argv, root, timeout)
    if rc != 0:
        return None, "`%s` failed: %s" % (_q(argv), _last_line(err) or "exit %d" % rc)
    try:
        prs = json.loads(out or "[]")
        if not isinstance(prs, list):
            raise ValueError("not a list")
    except ValueError as exc:
        return None, "`%s` printed unreadable JSON (%s)" % (_q(argv), exc)
    # `--head` matches any PR with that head branch name, forks included: an outsider's
    # fork PR named like this branch is never this checkout's
    prs = [pr for pr in prs if isinstance(pr, dict) and pr.get("isCrossRepository") is not True]
    for want in ("OPEN", "MERGED", "CLOSED"):
        for pr in prs:
            if str(pr.get("state", "")).upper() == want:
                return pr, None
    return None, None


def _inside(path, here):
    return here == path or here.startswith(path + os.sep)


def cleanup(cwd=None, apply=False, remote="origin", here=(), gh=None, git=None, timeout=GH_TIMEOUT):
    """Clean up merged runs' checkouts and branches (FL1.7). Dry run unless
    `apply`. Only temper's own run checkouts are looked at; `gh` is asked, with a
    time limit, about the PR for the branch checked out in each; any gh failure
    skips the whole cleanup (the run continues). `here` are folders that must
    never be removed (the caller's cwd). `gh` and `git` are injectable:
    callables (argv, cwd, timeout) -> (rc, stdout, stderr)."""
    gh = gh or _run_tool
    git = git or _run_tool
    root = _root(cwd)
    here = [os.path.realpath(h) for h in here if h]
    result = {"root": root, "apply": bool(apply), "skipped": False, "message": None,
              "checkouts": [], "commands": [], "failed": [], "summary": []}
    candidates = []
    for run_id, path in _cleanup_candidates(root):
        own, branch = _worktree_branch(path)
        item = {"run": run_id, "path": path, "branch": branch, "pr": None, "state": None,
                "removed": [], "kept": [], "commands": []}
        if not own:
            item.update(state="not-a-worktree", action="leave",
                        reason="%s is not a git worktree of its own; left alone" % path)
        elif not branch:
            item.update(state="no-branch", action="leave", reason="no branch is checked out there; left alone")
        candidates.append(item)
    for item in candidates:
        if "action" in item:
            continue
        pr, err = _pr_for_branch(root, item["branch"], gh, timeout)
        if err:
            result.update(skipped=True, checkouts=[], message=(
                "cleanup skipped: %s. Nothing was removed; the run continues. Fix: check that gh works "
                "(`gh api user`; under a sandbox allow `gh *` to run outside it), then cleanup runs again "
                "at the next run start" % err))
            return result
        if pr is None:
            item.update(state="none", action="leave", reason="no PR for %s; left alone" % item["branch"])
            continue
        item["pr"] = pr.get("number")
        item["state"] = str(pr.get("state", "")).lower()
        item["head"] = pr.get("headRefOid")
        if item["state"] != "merged":
            item.update(action="leave", reason="PR #%s is %s; left alone" % (item["pr"], item["state"]))
    live, unknown = _live_runs_by_branch(root)
    for item in candidates:
        if "action" not in item:
            _cleanup_one(root, item, live, unknown, here, apply, remote, git)
        result["checkouts"].append(item)
        result["commands"] += [c["cmd"] for c in item["commands"]]
        result["failed"] += [{"cmd": c["cmd"], "error": c["error"]} for c in item["commands"] if c.get("error")]
        result["summary"].append(_cleanup_line(item, apply))
    return result


def _write_refused(paths):
    """The first of `paths` git couldn't write, with the error, else None. A folder is tried
    with a throwaway file, a file by opening it; both are left as they were."""
    for path in paths:
        try:
            if os.path.isdir(path):
                fd, probe = tempfile.mkstemp(prefix="temper-probe-", dir=path)
                os.close(fd)
                os.unlink(probe)
            else:
                os.close(os.open(path, os.O_WRONLY | os.O_APPEND))
        except OSError as exc:
            return "%s can't be written here (%s)" % (path, exc.strerror or exc)
    return None


def _cleanup_one(root, item, live, unknown, here, apply, remote, git):
    path, branch, run_id = item["path"], item["branch"], item["run"]
    blocking = live.get(branch, []) + unknown
    if blocking:
        item.update(action="keep", reason="PR #%s is merged, but run(s) %s have a live log and may be on %s"
                    % (item["pr"], ", ".join(blocking), branch),
                    fix="resume or abandon those runs (`temper_run.py end <run> --outcome abandoned`, then "
                        "`temper_record.py compact <run>`); cleanup runs again at the next run start")
        item["kept"] += [path, branch]
        return
    item["action"] = "clean"
    first_failure = []  # the first step that failed; every later step waits on it
    refused = None  # what git couldn't write, found before anything is touched

    def step(argv, what):
        """Run one removal. Once a step fails, the later ones are not run but are
        still listed in order (each with its error), so the caller can run them
        after the failed one succeeds: a run whose checkout is gone is never
        looked at again."""
        entry = {"cmd": _q(argv), "ran": False, "ok": None, "error": None}
        item["commands"].append(entry)
        if refused:
            entry["error"] = ("not run: %s, so nothing of this run checkout was touched; run its commands in order, "
                              "each through the harness's own approval: %s" % (refused, entry["cmd"]))
            item["kept"].append(what)
            return False
        if first_failure:
            entry["error"] = ("not run: `%s` failed first; run this after it succeeds: %s"
                              % (first_failure[0], entry["cmd"]))
            item["kept"].append(what)
            return False
        if not apply:
            item["removed"].append(what)
            return True
        entry["ran"] = True
        rc, _, err = git(argv, root, NET_TIMEOUT if "push" in argv else LOCAL_GIT_TIMEOUT)
        entry["ok"] = rc == 0
        if rc != 0:
            entry["error"] = "%s (run it yourself: %s)" % (_last_line(err) or "exit %d" % rc, entry["cmd"])
            item["kept"].append(what)
            first_failure.append(entry["cmd"])
            return False
        item["removed"].append(what)
        return True

    # the branch goes only when temper made it, and only at the PR's merged head
    head = item.get("head")
    m = re.fullmatch(r"temper/pr-(.+)", branch)
    made = bool(m and temper_record.RUN_ID_RE.fullmatch(m.group(1))
                and temper_record.find_run(m.group(1), root) is not None)
    rc, tip, err = git(["git", "-C", root, "rev-parse", "--verify", "-q", "refs/heads/%s" % branch], root,
                       LOCAL_GIT_TIMEOUT)
    tip = tip.strip() if rc == 0 else ""

    # 1. the checkout
    attempted = False
    if any(_inside(path, h) for h in here):
        item["kept"].append(path)
        item["fix"] = ("%s is the current folder; leave it (ExitWorktree with keep, or `/cd %s`), then remove "
                       "it with `%s`" % (path, shlex.quote(root), _q(["git", "-C", root, "worktree", "remove", path])))
    else:
        rc, out, err = git(["git", "-C", path, "status", "--porcelain", "--untracked-files=all"], root,
                           LOCAL_GIT_TIMEOUT)
        if rc != 0:
            item["kept"].append(path)
            item["fix"] = "`%s` failed (%s); check that folder, then remove it yourself" % (
                _q(["git", "-C", path, "status"]), _last_line(err) or "exit %d" % rc)
        elif out.strip():
            item["kept"].append(path)
            item["fix"] = ("%s has uncommitted changes; commit or discard them, or keep it. To remove it: "
                           "`%s`" % (path, _q(["git", "-C", root, "worktree", "remove", path])))
        else:
            attempted = True
            if apply:  # git deletes the files first: a refused write would leave a half-removed checkout
                gitdir = _out(path, "rev-parse", "--absolute-git-dir")  # <common git dir>/worktrees/<name>
                entries = os.path.dirname(gitdir)
                config = os.path.join(os.path.dirname(entries), "config")
                refused = _write_refused([gitdir, entries] + ([config] if made and head and tip == head else []))
            step(["git", "-C", root, "worktree", "remove", path], path)
    # 2. the branch
    if not made:
        item["kept"].append(branch)
        item["branch_note"] = "%s was not made by temper; never deleted" % branch
        return
    if not head:
        item["kept"].append(branch)
        item["branch_note"] = "gh gave no head commit for PR #%s; %s kept" % (item["pr"], branch)
        return
    if tip and tip != head:
        item["kept"].append(branch)
        item["branch_note"] = ("%s has commits after PR #%s's merged head %s; kept. Delete it yourself if they "
                               "aren't needed: `%s`" % (branch, item["pr"], head[:12],
                                                         _q(["git", "-C", root, "branch", "-D", branch])))
        return
    if tip:
        if not attempted:  # the checkout is kept (uncommitted changes, current folder): so is its branch
            item["kept"].append(branch)
            item["branch_note"] = "%s is still checked out at %s; kept with it" % (branch, path)
            return
        # forced: a squash merge leaves the commit off the default branch
        step(["git", "-C", root, "branch", "-D", branch], branch)
    # 3. the remote branch, only when its tip there is that commit too
    argv = ["git", "-C", root, "ls-remote", "--heads", remote, "refs/heads/%s" % branch]
    push = ["git", "-C", root, "push", "--force-with-lease=refs/heads/%s:%s" % (branch, head), remote,
            "--delete", branch]
    rc, out, err = git(argv, root, NET_TIMEOUT)
    if rc != 0:
        item["commands"].append({"cmd": _q(argv), "ran": True, "ok": False,
                                 "error": "%s (run it yourself: %s)" % (_last_line(err) or "exit %d" % rc, _q(argv))})
        if not first_failure:
            first_failure.append(_q(argv))
        # still listed, so the retry deletes it: the checkout may be gone, and cleanup would
        # never look at this run again. The lease refuses it unless the remote tip is the PR's head.
        step(push, "%s/%s" % (remote, branch))
        return
    rtip = out.split()[0] if out.split() else ""
    if not rtip:
        return  # already gone on the remote
    if rtip != head:
        item["kept"].append("%s/%s" % (remote, branch))
        item["remote_note"] = ("%s/%s has commits after PR #%s's merged head; kept" % (remote, branch, item["pr"]))
        return
    # the lease makes the push refuse if the remote tip moved since ls-remote
    step(push, "%s/%s" % (remote, branch))


def _cleanup_line(item, apply):
    """One line per run checkout: what was (or would be) removed, and what was kept."""
    head = "%s (%s)" % (item["run"], item.get("branch") or "no branch")
    if item.get("action") != "clean":
        return "%s: %s" % (head, item.get("reason", "left alone"))
    parts = []
    if item["removed"]:
        parts.append("%s %s" % ("removed" if apply else "would remove", ", ".join(item["removed"])))
    if item["kept"]:
        parts.append("kept %s" % ", ".join(item["kept"]))
    return "%s: %s" % (head, "; ".join(parts) or "nothing to do")


# --- CLI ---------------------------------------------------------------------

def _read_text_file(path, flag):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise RunError("cannot read %s %s (%s); write the text to that file (UTF-8) first" % (flag, path, exc))


def _task_or_final(text):
    return text if text == "final" else int(text)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="temper_run.py", description="temper orchestrator core (build BU4-BU8)")
    ap.add_argument("--repo", default=None, help="a path inside the run checkout (default: cwd)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init")
    p.add_argument("run")
    p.add_argument("--plan", required=True)
    p.add_argument("--gear", type=int, default=3, choices=(1, 2, 3))
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    p.add_argument("--no-accept-gate", action="store_true",
                   help="allow task commits without a passing acceptance run on the same tree (BU3.3)")
    p.add_argument("--no-review-gate", action="store_true",
                   help="let finish skip the check that the last review covered HEAD with 0 open (BU6.1)")
    for name in ("next", "status"):
        sub.add_parser(name).add_argument("run")
    for name in ("start", "accept", "finish", "restart", "reviewer-unavailable"):
        q = sub.add_parser(name)
        q.add_argument("run")
        q.add_argument("task", type=_task_or_final if name in ("accept", "restart") else int)
        if name == "restart":
            q.add_argument("--reset-limits", action="store_true")
            q.add_argument("--ruling", default=None)
    p = sub.add_parser("commit")
    p.add_argument("run")
    p.add_argument("task")
    p.add_argument("--type", required=True)
    p.add_argument("--subject", default=None)
    p.add_argument("--subject-file", default=None,
                   help="read the subject from this file (for text from a review or an issue)")
    p.add_argument("--path", action="append", default=[])
    p.add_argument("--round", type=int, default=None)
    p.add_argument("--fixes-run", default=None)
    p.add_argument("--anyway", default=None, metavar="WHY",
                   help="final only: the user's reason for committing this fix although the full suite fails on it")
    p = sub.add_parser("reviewed")
    p.add_argument("run")
    p.add_argument("task", type=int)
    p.add_argument("--round", type=int, required=True)
    p = sub.add_parser("block")
    p.add_argument("run")
    p.add_argument("task", type=int)
    p = p.add_mutually_exclusive_group(required=True)
    p.add_argument("--summary")
    p.add_argument("--summary-file", help="read the summary from this file (a reviewer's text)")
    p = sub.add_parser("dispatch-failed")
    p.add_argument("run")
    p.add_argument("task", type=int)
    p.add_argument("--kind", default="timeout", choices=("timeout", "stall", "error"))
    p = sub.add_parser("resume")
    p.add_argument("run")
    p.add_argument("--mode", choices=("warm", "cold"), default=None)
    p = sub.add_parser("end")
    p.add_argument("run")
    p.add_argument("--outcome", required=True)
    p.add_argument("--pr", type=int, default=None)
    p = sub.add_parser("run-start")
    p.add_argument("run")
    p.add_argument("--gear", type=int, required=True, choices=(1, 2, 3))
    p.add_argument("--class", dest="klass", required=True, choices=("feature", "bug", "follow-up", "spike"))
    p.add_argument("--harness", required=True, choices=tuple(HARNESS_EVENT))
    p.add_argument("--source", default=None)
    p.add_argument("--source-file", default=None,
                   help="read the source (issue #, PR # or request) from this file; untrusted text never goes inline")
    p.add_argument("--spec", action="append", default=[])
    p.add_argument("--harness-version", default=None)
    p.add_argument("--catalog", default=None)
    p = sub.add_parser("test-harness")
    p.add_argument("--run", default=None)
    p.add_argument("--answer", default=None, choices=TEST_HARNESS_OPTIONS)
    p.add_argument("--wait", type=float, default=None)
    p = sub.add_parser("tamper")
    p.add_argument("run")
    p.add_argument("task")
    p.add_argument("--approval", default=None)
    p = sub.add_parser("tamper-ack")
    p.add_argument("run")
    p.add_argument("task")
    p.add_argument("--ruling", required=True)
    p = sub.add_parser("dispose")
    p.add_argument("run")
    p.add_argument("task")
    p.add_argument("--verdict", required=True)
    p.add_argument("--area", action="append", default=None)
    p.add_argument("--defer", action="append", default=[])
    p.add_argument("--reviewer", default=None, choices=FINAL_REVIEWERS,
                   help="final review only: whose verdict this is (default main); each keeps its own state")
    p.add_argument("--merge", default=None, help="task merge only: the merge commit (default HEAD)")
    p = sub.add_parser("final-round")
    p.add_argument("run")
    p.add_argument("--failed", action="append", default=[], choices=(*FINAL_CHECKS, "none"),
                   help="a final check that failed on this commit (repeatable); none: they all pass now")
    p.add_argument("--absent", action="append", default=[], choices=FINAL_REVIEWERS[1:])
    p.add_argument("--answer", default=None, choices=("ship", "cut", "rethink", "round"))
    p.add_argument("--recommended", default=None, choices=("ship", "cut", "rethink"))
    p.add_argument("--wait", type=float, default=None)
    p = sub.add_parser("amend-plan")
    p.add_argument("run")
    p.add_argument("--plan", required=True)
    p.add_argument("--ruling", required=True, help="why the plan changed (recorded; shown in the PR)")
    p.add_argument("--summary", default=None, help="what changed (the plan.amend summary; default: the ruling)")
    p = sub.add_parser("merge-scope")
    p.add_argument("run")
    p.add_argument("--merge", default=None, help="the merge commit (default HEAD)")
    p = sub.add_parser("cleanup")
    p.add_argument("--apply", action="store_true", help="act; without it, only say what would be done")
    p.add_argument("--remote", default="origin")
    p.add_argument("--timeout", type=int, default=GH_TIMEOUT, help="time limit for each gh call (seconds)")
    p = sub.add_parser("second-family")
    p.add_argument("run")
    p.add_argument("--spec", action="append", default=[])
    p.add_argument("--base", default=None)
    p.add_argument("--timeout", type=int, default=None)
    a = ap.parse_args(argv)
    cwd = a.repo or os.getcwd()
    c = a.cmd
    try:
        if c == "init":
            r = init_run(cwd, a.run, a.plan, a.gear, a.timeout,
                         accept_gate=not a.no_accept_gate, review_gate=not a.no_review_gate)
        elif c == "next":
            r = next_tasks(cwd, a.run)
        elif c == "start":
            r = start_task(cwd, a.run, a.task)
        elif c == "commit":
            subject = a.subject
            if a.subject_file:
                if a.subject is not None:
                    raise RunError("pass --subject or --subject-file, not both")
                subject = _read_text_file(a.subject_file, "--subject-file")
            if subject is None:
                raise RunError("commit needs a subject; pass --subject TEXT or --subject-file FILE")
            r = commit_task(cwd, a.run, a.task, a.type, subject, a.path, a.round, a.fixes_run, anyway=a.anyway)
        elif c == "accept":
            r = run_acceptance(cwd, a.run, a.task)
        elif c == "reviewed":
            r = reviewed(cwd, a.run, a.task, a.round)
        elif c == "block":
            summary = _read_text_file(a.summary_file, "--summary-file") if a.summary_file else a.summary
            r = block_task(cwd, a.run, a.task, summary)
        elif c == "finish":
            r = finish_task(cwd, a.run, a.task)
        elif c == "restart":
            r = restart_task(cwd, a.run, a.task, a.reset_limits, a.ruling)
        elif c == "dispatch-failed":
            r = dispatch_failed(cwd, a.run, a.task, a.kind)
        elif c == "reviewer-unavailable":
            r = reviewer_unavailable(cwd, a.run, a.task)
        elif c == "resume":
            r = resume(cwd, a.run, a.mode)
        elif c == "end":
            r = end_run(cwd, a.run, a.outcome, a.pr)
        elif c == "status":
            r = status(cwd, a.run)
        elif c == "run-start":
            source = a.source
            if a.source_file:
                if a.source is not None:
                    raise RunError("pass --source or --source-file, not both")
                source = _read_text_file(a.source_file, "--source-file")
            r = start_run(cwd, a.run, a.gear, a.klass, a.harness, source, a.spec, a.harness_version, a.catalog)
        elif c == "amend-plan":
            r = amend_plan(cwd, a.run, a.plan, a.ruling, a.summary)
        elif c == "test-harness":
            if a.answer:
                if not a.run:
                    raise RunError("--answer needs --run <run id>; pass the run the question belongs to")
                r = record_test_harness_answer(cwd, a.run, a.answer, a.wait)
            else:
                r = test_harness_check(cwd)
        elif c == "tamper":
            r = tamper_check(cwd, a.run, a.task, a.approval)
        elif c == "tamper-ack":
            r = tamper_ack(cwd, a.run, a.task, a.ruling)
        elif c == "dispose":
            r = dispose_review(cwd, a.run, a.task, a.verdict, a.area, a.defer,
                               reviewer=a.reviewer, merge=a.merge)
        elif c == "final-round":
            r = final_round(cwd, a.run, a.failed, a.answer, a.recommended, a.wait, absent=a.absent)
        elif c == "merge-scope":
            r = merge_scope(cwd, a.run, a.merge)
        elif c == "cleanup":
            r = cleanup(cwd, apply=a.apply, remote=a.remote, here=(os.getcwd(), a.repo), timeout=a.timeout)
        elif c == "second-family":
            r = second_family_review(cwd, a.run, a.spec, a.base, timeout=a.timeout)
        else:
            raise RunError("unknown command %r; see `temper_run.py --help`" % c)
    except RunError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    except OSError as exc:  # a refused write in a run's record names the folder and its fix (RC2.1)
        msg = temper_record.record_write_error(exc, cwd)
        if msg is None:
            raise
        print("error: %s" % msg, file=sys.stderr)
        return 2
    print(json.dumps(r, indent=1, sort_keys=True))
    if c == "accept" and not r.get("ok"):
        return 1
    if c == "run-start" and r.get("stop"):
        return 1
    if c == "tamper" and r.get("open"):
        return 1
    if c in ("next", "final-round") and r.get("stop"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
