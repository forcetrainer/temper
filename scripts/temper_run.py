#!/usr/bin/env python3
"""temper_run: the git and state side of the orchestrator (build BU4-BU8, flow FL7).

Run state, commits with trailers and explicit paths, lanes as worktrees made
from the run tip, landing in plan order with a patch-id check, limits (review
cap, non-converging acceptance, dispatch retries, open blockers), the lanes
speedup rule, redirect holds and warm resume.

Two places matter:
  - the run checkout: the worktree the run was started from (FL1.5), with the
    run branch checked out. Lanes land there.
  - the records root: the main checkout root (RC2.1). State, live log, saved
    patches and lane worktrees live under its `.temper/`.

CLI (run from inside the run checkout; every command prints JSON):
  temper_run.py init <run> --plan P [--lanes N] [--gear G] [--hotspot GLOB ...]
                [--no-worktrees REASON] [--timeout SECS]
  temper_run.py next <run>                    tasks that may start now, or a stop
  temper_run.py start <run> <task>            create the lane (worktree from the run tip)
  temper_run.py commit <run> <task|final|docs> --type T --subject S --path P ...
                [--round R] [--fixes-run RUN]
  temper_run.py accept <run> <task>           run the task's acceptance commands
  temper_run.py reviewed <run> <task> --round R --open K
  temper_run.py finish <run> <task>           mark the lane ready to land
  temper_run.py land <run>                    land finished lanes in plan order
  temper_run.py restart <run> <task> [--reset-limits --ruling TEXT]
                                              re-run a task from the run tip (limits kept)
  temper_run.py block <run> <task> --summary S
  temper_run.py dispatch-failed <run> <task> [--kind timeout|stall|error]
  temper_run.py reviewer-unavailable <run> <task>
  temper_run.py hold <run> [--task N ...]     redirect (FL9.2): nothing new starts or lands
  temper_run.py release <run> [--task N ...]
  temper_run.py resume <run> [--mode warm|cold]
  temper_run.py end <run> --outcome O [--pr N]
  temper_run.py status <run>
  temper_run.py lanes-on                      turn lanes back on after the speedup rule
  temper_run.py lanes-announced               the PR body has told the user

Scripts never merge PRs and never edit harness settings (X3). Python 3
standard library only.
"""

import argparse
import contextlib
import hashlib
import json
import os
import re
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

MAX_REVIEW_ROUNDS = 2          # BU4.1
MAX_DISPATCH_FAILURES = 2      # BU4.4: one fresh retry, then a blocker
DEFAULT_TIMEOUT = 30 * 60      # BU4.4
SPEEDUP_WINDOW = 10            # BU6.4
SPEEDUP_FLOOR = 1.15
SETTINGS_FILE = "lanes.json"   # .temper/lanes.json: the automatic lanes setting

PENDING, RUNNING, FINISHED, LANDED, BLOCKED, REPLAN, REOPENED = (
    "pending", "running", "finished", "landed", "blocked", "replan", "reopened")
OPEN = (RUNNING, FINISHED, REOPENED)
LIMIT_KEYS = ("rounds", "acc_fails", "dispatch_failures")


class RunError(Exception):
    """An error whose message names the fix (X2)."""


class WorktreeUnavailable(RunError):
    """`git worktree add` failed; the run falls back to serial lanes (BU5.4)."""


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
        raise RunError("directory %s is missing; run `temper_run.py resume <run>` to re-create or drop the lane" % cwd)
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


def _patch_id(cwd, a, b):
    """git patch-id --stable of the diff a..b ('' for an empty diff)."""
    diff = _git(cwd, "diff", "--binary", a, b).stdout
    if not diff.strip():
        return ""
    out = _text(_git(cwd, "patch-id", "--stable", input_bytes=diff).stdout).split()
    return out[0] if out else ""


def _branch_exists(cwd, name):
    return _git(cwd, "rev-parse", "--verify", "-q", "refs/heads/" + name, check=False).returncode == 0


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
        d = temper_record.run_dir(run_id, root)
    except temper_record.RecordError as exc:
        raise RunError(str(exc))
    if not os.path.isdir(d):
        raise RunError("no run %s under %s; create it with `temper_record.py new <slug>`" % (run_id, os.path.dirname(d)))
    return d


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
            return json.load(fh)
    except FileNotFoundError:
        raise RunError("run %s has no state; start it with `temper_run.py init %s --plan <plan>`" % (run_id, run_id))
    except ValueError as exc:
        raise RunError("%s is not valid JSON (%s); restore it, or resume the run cold from the live log" % (path, exc))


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


def _plan(st):
    try:
        return temper_plan.parse(os.path.join(st["checkout"], st["plan"]))
    except temper_plan.PlanError as exc:
        raise RunError(str(exc))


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


def _check_lane(st, lane):
    """Guard: a lane worktree exists and has its lane branch checked out."""
    path = lane.get("path")
    if not path or not os.path.isdir(path):
        raise RunError("lane directory %s is missing; run `temper_run.py resume %s`" % (path, st["run"]))
    br = _current_branch(path)
    if br != lane["branch"]:
        raise RunError("lane %s is on %r, not %r; run `git switch %s` there"
                       % (path, br or "detached HEAD", lane["branch"], lane["branch"]))


def _serial_lane(st, lane):
    return lane.get("path") == st["checkout"]


def _where(st, lane):
    """Where a task's work happens: its worktree, or the run checkout (serial, reopened)."""
    if lane["status"] == REOPENED or _serial_lane(st, lane):
        _check_checkout(st)
        return st["checkout"]
    _check_lane(st, lane)
    return lane["path"]


# --- settings (BU6.4) --------------------------------------------------------

def _settings_path(root):
    return os.path.join(root, ".temper", SETTINGS_FILE)


def lane_setting(cwd=None):
    """The automatic lanes setting for this repo ({} when none)."""
    path = _settings_path(_root(cwd))
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except ValueError:
        raise RunError("%s is not valid JSON; delete it to reset the automatic lanes setting" % path)


def lanes_on(cwd=None, now=None):
    """Turn lanes back on; runs before now no longer count for the speedup rule."""
    root = _root(cwd)
    os.makedirs(os.path.join(root, ".temper"), exist_ok=True)
    data = {"lanes_on_since": _now(now)}
    _write_json(_settings_path(root), data)
    return data


def lanes_announced(cwd=None):
    """Consume the announce flag once a PR body has said lanes were set to 1."""
    root = _root(cwd)
    data = lane_setting(root)
    if data.get("announce"):
        data["announce"] = False
        _write_json(_settings_path(root), data)
    return data


def effective_lanes(st):
    if st.get("serial"):
        return 1
    return max(1, int(st["lanes"]))


# --- init --------------------------------------------------------------------

def init_run(cwd, run_id, plan, lanes=3, gear=3, hotspots=(), no_worktrees=None,
             timeout=DEFAULT_TIMEOUT, now=None):
    """Create the run state. The run checkout is cwd's own worktree and branch;
    records stay at the main checkout root."""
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
                       "run `git worktree add -b temper/<slug> <path> %s` and start the run from <path>"
                       % (checkout, branch, branch))
    plan_abs = os.path.realpath(plan if os.path.isabs(plan) else os.path.join(checkout, plan))
    rel = os.path.relpath(plan_abs, checkout)
    if rel.startswith(".."):
        raise RunError("plan %s is outside the run checkout %s; pass a plan under docs/temper/plans/" % (plan, checkout))
    try:
        tasks = temper_plan.parse(plan_abs)
        with open(plan_abs, encoding="utf-8") as fh:
            errors, _ = temper_plan.lint(tasks, fh.read())
    except (temper_plan.PlanError, OSError) as exc:
        raise RunError(str(exc))
    if errors:
        raise RunError("plan %s does not lint: %s; run `temper_plan.py lint %s` and fix it" % (rel, errors[0], rel))
    if lanes < 1:
        raise RunError("lanes must be at least 1; pass --lanes 1 for serial")
    if _git(root, "check-ignore", "-q", ".temper/", check=False,
            env={"GIT_LITERAL_PATHSPECS": "0"}).returncode != 0:
        raise RunError("`.temper/` is not ignored by git; add the line `.temper/` to .gitignore (setup does this)")
    if not _is_clean(checkout):
        raise RunError("the working tree at %s is not clean; commit or stash the changes, then re-run (BU7.5)" % checkout)
    base = _out(checkout, "rev-parse", "HEAD")
    setting = lane_setting(root)
    note = None
    st = {
        "run": run_id, "root": root, "checkout": checkout, "plan": rel, "branch": branch, "base": base,
        "gear": gear, "lanes": lanes, "hotspots": list(hotspots), "timeout": timeout,
        "serial": None, "hold": False, "tasks": {}, "build_start": None, "build_end": None,
        "stops": [], "max_parallel": 0,
    }
    for t in tasks:
        st["tasks"][str(t["id"])] = _new_lane()
    if setting.get("lanes") == 1 and lanes > 1:
        st["lanes"] = 1
        note = ("lanes set to 1 automatically by run %s (%s); turn them back on with `temper_run.py lanes-on`"
                % (setting.get("set_by", "?"), setting.get("reason", "low speedup")))
    _save(st)
    _ev(st, {"ev": "plan", "path": rel, "tasks": len(tasks), "lanes": st["lanes"]}, now)
    if note:
        _ev(st, {"ev": "ruling", "ruling": "lanes: 1 (set automatically)",
                 "summary": _clip("set by run %s: median speedup below %.2fx; lanes-on restores"
                                  % (setting.get("set_by", "?"), SPEEDUP_FLOOR))}, now)
    if no_worktrees:
        _go_serial(st, no_worktrees, now)
        _save(st)
    return {"run": run_id, "checkout": checkout, "branch": branch, "base": base,
            "lanes": effective_lanes(st), "serial": st["serial"], "note": note}


def _new_lane(attempt=1, keep=None):
    lane = {"status": PENDING, "attempt": attempt, "path": None, "branch": None, "start": None,
            "t_start": None, "t_end": None, "reviewed_patch_id": None, "rounds": 0,
            "acc_fails": [], "acc_ok": None, "dispatch_failures": 0, "re_review": False, "held": False}
    if keep:
        for k in LIMIT_KEYS:
            lane[k] = keep.get(k, lane[k])
    return lane


def _go_serial(st, reason, now=None):
    if st.get("serial"):
        return
    st["serial"] = _clip(reason, 100)
    _ev(st, {"ev": "ruling", "ruling": "lanes serial: worktrees unavailable",
             "summary": _clip("serial lanes (BU5.4): " + reason)}, now)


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
    tasks = _plan(st)
    lanes = st["tasks"]
    for t in tasks:  # a plan amendment may add tasks
        lanes.setdefault(str(t["id"]), _new_lane())
    ids = {t["id"] for t in tasks}
    status = {t["id"]: lanes[str(t["id"])]["status"] for t in tasks}
    held = {i for i, s in status.items() if s in (BLOCKED, REPLAN)}
    waiting = _closure(tasks, held)
    # A reopened task is not landed: its dependents wait, but it holds no lane.
    usable = [t for t in tasks if t["id"] not in held and t["id"] not in waiting and status[t["id"]] != REOPENED]
    landed = [i for i, s in status.items() if s == LANDED and i in ids]
    running = [i for i, s in status.items() if s in (RUNNING, FINISHED)]
    if st.get("hold"):
        start = []
    else:
        try:
            start = temper_plan.schedule(usable, landed, running, effective_lanes(st), st.get("hotspots", ()))
        except temper_plan.PlanError as exc:
            raise RunError(str(exc))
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
        blocked = sorted(i for i in held if status[i] == BLOCKED)
        replan = sorted(i for i in held if status[i] == REPLAN)
        reopened = sorted(i for i, s in status.items() if s == REOPENED)
        remaining = [t["id"] for t in tasks if status[t["id"]] not in (LANDED, BLOCKED)]
        res = {"start": start, "running": sorted(running), "reopened": reopened, "blocked": blocked,
               "replan": replan, "hold": bool(st.get("hold")), "stop": None, "done": not remaining}
        if not start and not running and not replan and not reopened and not st.get("hold"):
            behind = [t for t in tasks if t["id"] in waiting and status[t["id"]] not in (LANDED, BLOCKED)]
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


# --- lanes (BU5.3, BU5.4) ----------------------------------------------------

def _lane_name(n, attempt):
    return "task-%s" % n if attempt == 1 else "task-%s.%d" % (n, attempt)


def _lanes_root(st):
    return os.path.join(st["root"], ".temper", "lanes", st["run"])


def start_task(cwd, run_id, task, now=None):
    """Create the task's lane: a worktree from the run branch's current tip.

    Falls back to serial (the task runs in the run checkout) when worktrees are
    unavailable and nothing else is running."""
    now = _now(now)
    with _locked(cwd, run_id) as st:
        n = int(task)
        lane = _task(st, n)
        _tasks, _status, _held, _waiting, start, running = _sched(st)
        if n not in start:
            raise RunError("task %d may not start now (scheduler allows %s); run `temper_run.py next %s`"
                           % (n, start or "nothing", run_id))
        _check_checkout(st)
        co = st["checkout"]
        tip = _out(co, "rev-parse", "HEAD")
        note = None
        if not st.get("serial"):
            name = _lane_name(n, lane["attempt"])
            path = os.path.join(_lanes_root(st), name)
            branch = "temper/%s/%s" % (st["run"], name)
            if _branch_exists(co, branch):
                raise RunError("branch %s already exists; run `temper_run.py resume %s` to clear orphan lanes"
                               % (branch, run_id))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            proc = _git(co, "worktree", "add", "-q", "-b", branch, path, tip, check=False)
            if proc.returncode != 0:
                err = _text(proc.stderr).strip().splitlines()
                why = err[-1] if err else "?"
                _git(co, "worktree", "prune", check=False)
                if _branch_exists(co, branch) and not os.path.isdir(path):
                    _git(co, "branch", "-D", branch, check=False)
                fix = ("allow `git worktree add` and `git worktree remove` for this session (under the "
                       "Claude Code sandbox they must run outside it, harness HA6), then re-run setup")
                _go_serial(st, "git worktree add failed: %s" % why, now)
                if running:
                    raise WorktreeUnavailable(
                        "cannot create a worktree for task %d (%s); %s. Lanes are now serial (BU5.4): "
                        "task %d starts after the running lanes land" % (n, why, fix, n))
                note = "worktrees unavailable, running serially in the run checkout; to restore lanes, " + fix
            else:
                lane.update(path=path, branch=branch, start=tip)
        if st.get("serial"):
            if not _is_clean(co):
                raise RunError("the run checkout %s is not clean; run `temper_run.py resume %s` to save and clear it"
                               % (co, run_id))
            lane.update(path=co, branch=st["branch"], start=tip)
        lane.update(status=RUNNING, t_start=now, t_end=None, reviewed_patch_id=None, re_review=False)
        st["max_parallel"] = max(st.get("max_parallel", 0), len(running) + 1)
        if st.get("build_start") is None:
            st["build_start"] = now
        return {"task": n, "path": lane["path"], "branch": lane["branch"], "base": tip,
                "serial": bool(st.get("serial")), "note": note}


def _remove_lane(st, lane, drop_branch=True):
    """Best-effort removal of a lane's worktree (and branch, when it holds no
    unlanded commits); returns a note naming the fix on failure."""
    path, branch, co = lane.get("path"), lane.get("branch"), st["checkout"]
    if not path or path == co:
        return None
    note = None
    if os.path.isdir(path):
        proc = _git(co, "worktree", "remove", "--force", path, check=False)
        if proc.returncode != 0:
            note = "could not remove worktree %s; run `git worktree remove --force %s` outside the sandbox" % (path, path)
    _git(co, "worktree", "prune", check=False)
    if drop_branch and branch and branch != st["branch"] and _branch_exists(co, branch) and note is None \
            and _is_ancestor(co, branch, "HEAD"):
        _git(co, "branch", "-D", branch, check=False)  # only when every commit is on the run branch
    return note


def _retire_branch(st, lane, n):
    """Keep a dropped attempt's commits reachable: a lane branch with commits not
    on the run branch is renamed temper/<run>/task-<n>-attempt-<k> (never deleted).
    Returns (new name or None, short shas)."""
    co, branch = st["checkout"], lane.get("branch")
    if not branch or branch == st["branch"] or not _branch_exists(co, branch):
        return None, []
    shas = _out(co, "rev-list", "--abbrev-commit", "--reverse", "HEAD..%s" % branch).split()
    if not shas:
        _git(co, "branch", "-D", branch, check=False)
        return None, []
    new = "temper/%s/task-%d-attempt-%d" % (st["run"], n, lane["attempt"])
    proc = _git(co, "branch", "-m", branch, new, check=False)  # -m: never overwrite another branch
    if proc.returncode != 0:
        err = (_text(proc.stderr).strip().splitlines() or ["no output"])[-1]
        raise RunError("cannot keep task %d's commits (%s) on %s: %s; rename or remove that branch "
                       "(`git branch -m %s <other name>`), then retry" % (n, ",".join(shas), new, err, new))
    return new, shas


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


def _serial_commits_note(st, lane, n):
    """For a serial task: its commits already on the run branch (BU8, item 8)."""
    if not _serial_lane(st, lane) or not lane.get("start"):
        return None, []
    shas = _task_commits(st, n, "%s..HEAD" % lane["start"])
    if not shas:
        return None, []
    return "commits %s stay on the run branch; later tasks build on top" % ",".join(shas), shas


def restart_task(cwd, run_id, task, reset_limits=False, ruling=None, now=None):
    """Save and clear the lane's uncommitted edits, drop the lane (its commits stay
    reachable on an attempt branch), and make the task pending again as a new
    attempt from the run tip. Limits carry over unless the user ruled otherwise
    at a stop (FL7): reset_limits needs the ruling text, which is recorded."""
    if reset_limits and not (ruling and ruling.strip()):
        raise RunError("resetting limits needs the user's decision; pass --ruling '<what the user decided>' (FL7)")
    with _locked(cwd, run_id) as st:
        n = int(task)
        lane = _task(st, n)
        if lane["status"] in (LANDED, REOPENED):
            raise RunError("task %d has landed; fix it with a new task instead (FL9.2)" % n)
        saved = None
        if lane.get("path") and os.path.isdir(lane["path"]):
            if _serial_lane(st, lane):
                _check_checkout(st)
            else:
                _check_lane(st, lane)
            saved = _salvage(st, lane["path"], "task-%d" % n, now)
        note, shas = _serial_commits_note(st, lane, n)
        if note:
            st["tasks"][str(n)]["commits_on_branch"] = shas
            _ev(st, {"ev": "ruling", "task": n, "ruling": "restart after commits on the run branch",
                     "summary": _clip("task %d restarts; %s" % (n, note))}, now)
        cleanup = _remove_lane(st, lane, drop_branch=False)
        kept, kept_shas = _retire_branch(st, lane, n) if cleanup is None else (lane.get("branch"), [])
        if kept_shas:
            _ev(st, {"ev": "ruling", "task": n, "ruling": "attempt %d kept on %s" % (lane["attempt"], _clip(kept, 60)),
                     "summary": _clip("restart; commits %s kept" % ",".join(kept_shas))}, now)
        st["tasks"][str(n)] = _new_lane(lane["attempt"] + 1, keep=None if reset_limits else lane)
        if reset_limits:
            _ev(st, {"ev": "ruling", "task": n, "ruling": "limits reset for task %d" % n,
                     "summary": _clip(ruling)}, now)
        return {"task": n, "attempt": lane["attempt"] + 1, "saved": saved, "cleanup": cleanup,
                "commits_on_branch": shas, "kept_branch": kept if kept_shas else None, "kept_shas": kept_shas,
                "limits_reset": bool(reset_limits)}


def hold(cwd, run_id, tasks=None, now=None):
    """Redirect (FL9.2): nothing new starts; held lanes may finish but never land."""
    with _locked(cwd, run_id) as st:
        if tasks:
            for n in tasks:
                _task(st, n)["held"] = True
        else:
            st["hold"] = True
            for lane in st["tasks"].values():
                if lane["status"] in (RUNNING, FINISHED):
                    lane["held"] = True
        _ev(st, {"ev": "redirect", "classification": "spec change"}, now)
        return {"hold": st["hold"], "held": sorted(int(k) for k, v in st["tasks"].items() if v.get("held"))}


def release(cwd, run_id, tasks=None):
    with _locked(cwd, run_id) as st:
        targets = [str(int(n)) for n in tasks] if tasks else list(st["tasks"])
        for k in targets:
            st["tasks"][k]["held"] = False
        if not tasks:
            st["hold"] = False
        return {"hold": st["hold"], "held": sorted(int(k) for k, v in st["tasks"].items() if v.get("held"))}


# --- commits (BU7) -----------------------------------------------------------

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


def commit_task(cwd, run_id, task, kind, subject, paths, round_=None, fixes_run=None, now=None):
    """Commit exactly the listed paths with Temper-Run and Temper-Task trailers."""
    with _locked(cwd, run_id) as st:
        tag = _parse_task_tag(task)
        if isinstance(tag, int):
            lane = _task(st, tag)
            if lane["status"] not in OPEN:
                raise RunError("task %d has no open lane (status %s); start it with `temper_run.py start %s %d`"
                               % (tag, lane["status"], run_id, tag))
            where = _where(st, lane)
        else:
            _check_checkout(st)
            where = st["checkout"]
        paths = _check_paths(where, paths)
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
            lane["acc_ok"] = None  # a new commit needs acceptance again
        _ev(st, event, now)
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


def _acc_snapshot(st, n):
    lane = _task(st, n)
    if lane["status"] not in OPEN:
        raise RunError("task %d has no open lane (status %s)" % (n, lane["status"]))
    t = _plan_task(st, n)
    if not t["acceptance"]:
        raise RunError("task %d has no acceptance commands; add them to the plan's fenced Acceptance block" % n)
    cwd = _where(st, lane)
    return {"task": n, "cmds": t["acceptance"], "cwd": cwd, "attempt": lane["attempt"],
            "head": _out(cwd, "rev-parse", "HEAD"),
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
    lane = _task(st, n)
    if lane["attempt"] != snap["attempt"] or lane["status"] not in OPEN:
        raise RunError("task %d's lane changed while acceptance ran (now %s, attempt %d); run "
                       "`temper_run.py accept %s %d` again" % (n, lane["status"], lane["attempt"], st["run"], n))
    head = _out(snap["cwd"], "rev-parse", "HEAD") if os.path.isdir(snap["cwd"]) else None
    if head != snap["head"]:
        return {"task": n, "ok": False, "discarded": True, "exit": None, "command": None, "output": "",
                "blocker": None, "note": "a commit landed while acceptance ran; the result is stale and was "
                                         "discarded; run `temper_run.py accept %s %d` again" % (st["run"], n)}
    code = failed[1] if failed else 0
    _ev(st, {"ev": "acceptance", "task": n, "exit": code, "duration": round(total, 3),
             "env_failure": code in (126, 127)}, now)
    res = {"task": n, "ok": failed is None, "exit": code, "command": failed[0] if failed else None,
           "output": failed[2][-4000:] if failed else "", "blocker": None}
    lane["acc_ok"] = failed is None
    if failed:
        sig = failure_signature(*failed)
        seen = any(f["cmd"] == failed[0] and f["sig"] == sig for f in lane["acc_fails"])
        lane["acc_fails"].append({"cmd": failed[0], "sig": sig})
        if seen:  # BU4.2: the same failure as any earlier one of this command
            res["blocker"] = _block(st, n, "acceptance not converging: %s" % failed[0], now)
    return res


def run_acceptance(cwd, run_id, task, now=None):
    """Run the task's acceptance commands where its work is, without holding the
    state lock; the same command failing the same way twice is an open blocker."""
    n = int(task)
    with _locked(cwd, run_id) as st:
        snap = _acc_snapshot(st, n)
    total, failed = _acc_execute(snap)
    with _locked(cwd, run_id) as st:
        return _acc_record(st, snap, total, failed, now)


def _block(st, n, summary, now=None):
    lane = _task(st, n)
    note, shas = _serial_commits_note(st, lane, n)
    lane["status"] = BLOCKED
    if shas:
        lane["commits_on_branch"] = shas
        summary = "%s; %s" % (note, summary)
    lane["blocker"] = _clip(summary)
    _ev(st, {"ev": "blocker", "task": n, "summary": lane["blocker"]}, now)
    return lane["blocker"]


def block_task(cwd, run_id, task, summary, now=None):
    with _locked(cwd, run_id) as st:
        return {"task": int(task), "blocker": _block(st, int(task), summary, now)}


def reviewed(cwd, run_id, task, round_, open_defects, now=None):
    """Store the reviewed diff's patch-id; after round 2 an open real defect is a
    blocker (BU4.1). A reopened task is accepted again here (BU6.3)."""
    with _locked(cwd, run_id) as st:
        n = int(task)
        lane = _task(st, n)
        if lane["status"] not in OPEN:
            raise RunError("task %d has no open lane (status %s)" % (n, lane["status"]))
        if round_ < 1:
            raise RunError("review rounds start at 1; pass --round 1 for the first review")
        lane["rounds"] = max(lane["rounds"], round_)
        res = {"task": n, "round": round_, "open": open_defects, "blocker": None,
               "fix_round": open_defects > 0 and round_ < MAX_REVIEW_ROUNDS, "status": lane["status"]}
        if lane["status"] == REOPENED:
            lane["re_review"] = open_defects > 0
        else:
            where = _where(st, lane)
            lane["reviewed_patch_id"] = _patch_id(where, lane["start"], "HEAD")
            lane["re_review"] = False
        if open_defects > 0 and round_ >= MAX_REVIEW_ROUNDS:
            res["blocker"] = _block(st, n, "review cap: %d real defect(s) open after %d rounds"
                                    % (open_defects, round_), now)
        elif lane["status"] == REOPENED and open_defects == 0:
            if lane.get("acc_ok"):
                lane["status"] = LANDED
            else:
                res["note"] = "acceptance has not passed since the task reopened; run `temper_run.py accept`"
        res["status"] = lane["status"]
        return res


def dispatch_failed(cwd, run_id, task, kind="timeout", now=None):
    """A timed-out or stalled worker gets one fresh retry; a second failure is a blocker (BU4.4)."""
    with _locked(cwd, run_id) as st:
        n = int(task)
        lane = _task(st, n)
        lane["dispatch_failures"] += 1
        action = "retry" if lane["dispatch_failures"] < MAX_DISPATCH_FAILURES else "blocked"
        _ev(st, {"ev": "dispatch", "task": n, "role": "worker", "attempt": lane["dispatch_failures"],
                 "outcome": "%s, %s" % (kind, "retrying" if action == "retry" else "blocker")}, now)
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
    """Mark the lane done (review passed, or trivial tier) and ready to land."""
    with _locked(cwd, run_id) as st:
        n = int(task)
        lane = _task(st, n)
        if lane["status"] != RUNNING:
            raise RunError("task %d is %s, not running; nothing to finish" % (n, lane["status"]))
        where = _where(st, lane)
        if not _is_clean(where):
            raise RunError("lane %s has uncommitted changes; commit them with `temper_run.py commit` first" % where)
        if _out(where, "rev-parse", "HEAD") == lane["start"]:
            raise RunError("task %d has no commits; commit the worker's changes with `temper_run.py commit` first" % n)
        if not lane["reviewed_patch_id"]:  # trivial tier: the committed diff is the baseline
            lane["reviewed_patch_id"] = _patch_id(where, lane["start"], "HEAD")
        lane.update(status=FINISHED, t_end=_now(now))
        return {"task": n, "status": FINISHED}


# --- landing (BU6) -----------------------------------------------------------

def _changed_files(cwd, base, include_worktree=False):
    files = set(os.fsdecode(x) for x in _git(cwd, "diff", "--name-only", "-z", base, "HEAD").stdout.split(b"\0"))
    if include_worktree:
        files |= {p for _, p in _status(cwd)}
    return {f for f in files if f}


def _land(st, now=None):
    now = _now(now)
    order = [t["id"] for t in _plan(st)]
    co = st["checkout"]
    results = []
    if st.get("hold"):
        return results
    finished = [n for n in order
                if st["tasks"].get(str(n), {}).get("status") == FINISHED and not st["tasks"][str(n)].get("held")]
    if not finished:
        return results
    reopened = sorted(int(k) for k, v in st["tasks"].items() if v["status"] == REOPENED)
    if reopened:  # its acceptance and re-review run on the run tip: nothing moves it meanwhile
        return [{"task": finished[0], "landed": False, "waiting": "task %d reopened" % reopened[0]}]
    _check_checkout(st)
    if not _is_clean(co):
        raise RunError("the run checkout %s is not clean; run `temper_run.py resume %s` to save and clear it"
                       % (co, st["run"]))
    for n in finished:
        lane = st["tasks"][str(n)]
        serial = _serial_lane(st, lane)
        rebase = []
        if not serial:
            _check_lane(st, lane)
            mine = _changed_files(lane["path"], lane["start"])
            wait_for = None
            for m in order:  # BU6.2: files actually changed, against lanes still running
                other = st["tasks"].get(str(m), {})
                if m == n or other.get("status") != RUNNING or _serial_lane(st, other) \
                        or not other.get("path") or not os.path.isdir(other["path"]):
                    continue
                if mine & _changed_files(other["path"], other["start"], include_worktree=True):
                    if order.index(m) < order.index(n):
                        wait_for = m
                        break
                    rebase.append({"task": m, "action": "rebase",
                                   "reason": "changed files overlap task %d, which lands first" % n})
            if wait_for is not None:
                results.append({"task": n, "landed": False, "waiting_for": wait_for,
                                "reason": "changed files overlap running task %d" % wait_for})
                break  # plan order: later finished lanes wait too
        before = _out(co, "rev-parse", "HEAD")
        diff_head = None
        if serial:
            base = lane["start"]
        elif not (lane.get("land_base") and _is_ancestor(co, lane["land_base"], before)) and \
                _is_ancestor(co, lane["branch"], before):
            # Already on the tip as-is (fast-forwarded, then a crash before the state was
            # saved): the landed diff is exactly the lane's own commits.
            base, diff_head = lane["start"], _out(co, "rev-parse", lane["branch"])
        else:
            if not lane.get("land_base") or not _is_ancestor(co, lane["land_base"], before):
                lane["land_base"] = before
                _save(st)
            base = lane["land_base"]
            # BU6.2 re-base: replay the lane on the tip; commits already there are skipped.
            proc = _git(lane["path"], "rebase", "-q", before, check=False)
            if proc.returncode != 0:
                conflict = os.path.isdir(_git_path(lane["path"], "rebase-merge")) or \
                    os.path.isdir(_git_path(lane["path"], "rebase-apply"))
                why = (_text(proc.stderr or proc.stdout).strip().splitlines() or ["no output"])[-1]
                if conflict:
                    _git(lane["path"], "rebase", "--abort", check=False)
                if not conflict or _current_branch(lane["path"]) != lane["branch"]:
                    # Not a conflict (dirty tree, hook, index lock ...): keep everything, stop.
                    if _current_branch(lane["path"]) == lane["branch"]:
                        saved = _salvage(st, lane["path"], "task-%d" % n, now)
                    else:
                        saved = None
                    raise RunError("task %d could not be re-based onto the run tip, and not because of a conflict "
                                   "(%s)%s; fix that in %s, then run `temper_run.py land %s` again"
                                   % (n, why, "; stray edits saved to %s" % saved if saved else "",
                                      lane["path"], st["run"]))
                saved = _salvage(st, lane["path"], "task-%d" % n, now)  # untracked files survive the abort
                cleanup = _remove_lane(st, lane, drop_branch=False)
                kept, kept_shas = _retire_branch(st, lane, n) if cleanup is None else (lane["branch"], [])
                st["tasks"][str(n)] = _new_lane(lane["attempt"] + 1, keep=lane)
                _ev(st, {"ev": "ruling", "task": n, "ruling": "re-base conflict: re-run from run tip",
                         "summary": _clip("task %d re-runs (limits kept); commits %s kept on %s"
                                          % (n, ",".join(kept_shas) or "-", kept))}, now)
                _save(st)
                results.append({"task": n, "landed": False, "conflict": True, "action": "rerun",
                                "cleanup": cleanup, "rebase": rebase, "kept_branch": kept, "kept_shas": kept_shas,
                                "saved": saved})
                continue
            _git(co, "merge", "-q", "--ff-only", lane["branch"])
        after = _out(co, "rev-parse", "HEAD")
        match = _patch_id(co, base, diff_head or after) == lane["reviewed_patch_id"]
        res = {"task": n, "landed": True, "sha": after, "patch_id_match": match, "re_review": not match,
               "rebase": rebase}
        lane.update(landed_sha=after, re_review=not match, landed_base=base, land_base=None)
        if match:
            lane["status"] = LANDED
        else:
            # BU6.3: the base moved and changed the result. The task reopens on the run
            # branch; acceptance re-runs and the changed hunks get a re-review.
            lane.update(status=REOPENED, acc_ok=None)
            res.update(reopened=True, review_range="%s..%s" % (base, after))
        _ev(st, {"ev": "land", "task": n, "lane": _clip(lane["branch"]), "patch_id_match": match,
                 "re_review": not match}, now)
        st["build_end"] = now
        if not serial:
            res["cleanup"] = _remove_lane(st, lane)
        _save(st)
        results.append(res)
        if not match:
            break  # the reopened task's acceptance and re-review need a still tip
    return results


def _post_land(cwd, run_id, results, now=None):
    """Re-run acceptance for reopened tasks, outside the state lock."""
    for r in results:
        if r.get("reopened"):
            acc = run_acceptance(cwd, run_id, r["task"], now)
            r["acceptance"] = {k: acc[k] for k in ("ok", "exit", "command", "blocker")}
    return results


def land(cwd, run_id, now=None):
    """Land finished lanes one at a time, in plan order, as linear commits on the run tip."""
    with _locked(cwd, run_id) as st:
        results = _land(st, now)
    return {"landed": _post_land(cwd, run_id, results, now)}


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
        patch = _git(where, "diff", "--cached", "--binary", "HEAD", env=env).stdout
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
    _ev(st, {"ev": "ruling", "ruling": "uncommitted edits saved and cleared",
             "summary": _clip("%d file(s) saved to %s" % (len(paths), rel))}, now)
    return rel


def _worktrees(co):
    out, cur = [], {}
    for line in _out(co, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            cur = {"path": os.path.realpath(line[9:])}
            out.append(cur)
        elif line.startswith("branch "):
            cur["branch"] = line[7:].replace("refs/heads/", "", 1)
    return out


def _clean_orphans(st, now):
    """Remove lane worktrees and branches of this run that the state does not know
    (a crash right after `git worktree add`). Edits in them are saved first."""
    co = st["checkout"]
    known = OPEN + (BLOCKED, REPLAN)
    active_paths = {os.path.realpath(v["path"]) for v in st["tasks"].values()
                    if v["status"] in known and v.get("path")}
    active_branches = {v["branch"] for v in st["tasks"].values() if v["status"] in known and v.get("branch")}
    prefix = os.path.realpath(_lanes_root(st)) + os.sep
    removed, saved = [], []
    for wt in _worktrees(co):
        if wt["path"].startswith(prefix) and wt["path"] not in active_paths:
            if os.path.isdir(wt["path"]):
                p = _salvage(st, wt["path"], "orphan-" + os.path.basename(wt["path"]), now)
                if p:
                    saved.append(p)
            _git(co, "worktree", "remove", "--force", wt["path"], check=False)
            removed.append(wt["path"])
    _git(co, "worktree", "prune", check=False)
    pre = "temper/%s/" % st["run"]
    for b in _out(co, "for-each-ref", "--format=%(refname:short)", "refs/heads/" + pre).splitlines():
        if b.startswith(pre) and b not in active_branches and _is_ancestor(co, b, "HEAD"):
            _git(co, "branch", "-D", b, check=False)
            removed.append(b)
    return removed, saved


def resume(cwd, run_id, mode=None, now=None):
    """Recover a stopped or crashed run (BU8): abort an interrupted landing, save
    and clear uncommitted edits, keep landed tasks, re-land valid lane commits."""
    with _locked(cwd, run_id) as st:
        co = st["checkout"]
        live = os.path.exists(temper_record.live_path(run_id, st["root"]))
        mode = mode or ("warm" if live else "cold")
        if mode not in ("warm", "cold"):
            raise RunError("resume mode must be warm or cold")
        _check_checkout(st)  # never abort or reset anything on a branch that is not the run branch
        if os.path.exists(_git_path(co, "CHERRY_PICK_HEAD")) or os.path.isdir(_git_path(co, "sequencer")):
            _git(co, "cherry-pick", "--abort", check=False)  # a partial landing is undone, then re-landed
        if os.path.exists(_git_path(co, "MERGE_HEAD")):
            _git(co, "merge", "--abort", check=False)
        _git(co, "worktree", "prune", check=False)
        saved = []
        removed, s = _clean_orphans(st, now)
        saved += s
        p = _salvage(st, co, "checkout", now)
        if p:
            saved.append(p)
        tasks = _plan(st)
        by_id = {t["id"]: t for t in tasks}
        relanded, replanned, resumed = [], [], []
        for t in tasks:
            n = t["id"]
            lane = st["tasks"].setdefault(str(n), _new_lane())
            if lane["status"] not in (RUNNING, FINISHED):
                continue
            if not _serial_lane(st, lane):
                if not _branch_exists(co, lane["branch"]):
                    st["tasks"][str(n)] = _new_lane(lane["attempt"] + 1, keep=lane)
                    continue
                if not os.path.isdir(lane["path"]):
                    proc = _git(co, "worktree", "add", "-q", lane["path"], lane["branch"], check=False)
                    if proc.returncode != 0:
                        raise WorktreeUnavailable(
                            "cannot re-create worktree %s for task %d; allow `git worktree add` for this session "
                            "(outside the sandbox, harness HA6) and resume again" % (lane["path"], n))
                head_name = _git_path(lane["path"], os.path.join("rebase-merge", "head-name"))
                if os.path.exists(head_name):
                    with open(head_name, encoding="utf-8", errors="replace") as fh:
                        if fh.read().strip() == "refs/heads/" + lane["branch"]:
                            _git(lane["path"], "rebase", "--abort", check=False)
                _check_lane(st, lane)
                p = _salvage(st, lane["path"], "task-%d" % n, now)
                if p:
                    saved.append(p)
            where = _where(st, lane)
            ahead = _out(where, "rev-list", "--count", "%s..HEAD" % lane["start"]) != "0"
            if lane["status"] == FINISHED and ahead:
                if all(dd in by_id for dd in t["depends"]) and all(
                        st["tasks"].get(str(dd), {}).get("status") == LANDED for dd in t["depends"]):
                    relanded.append(n)
                else:
                    lane["status"] = REPLAN
                    replanned.append(n)
                    _ev(st, {"ev": "ruling", "task": n, "ruling": "lane commits no longer valid: re-plan",
                             "summary": _clip("task %d's lane commits do not fit the plan; re-plan it (BU8.4)" % n)}, now)
            else:
                lane["status"] = RUNNING
                resumed.append(n)
        landed = sorted(int(k) for k, v in st["tasks"].items() if v["status"] == LANDED)
        summary = "%s; %d landed, %d to re-land, %d saved patch(es)" % (
            "live log" if live else "state", len(landed), len(relanded), len(saved))
        _ev(st, {"ev": "resume", "mode": mode, "from": _clip(summary)}, now)
        results = _land(st, now) if relanded else []
    results = _post_land(cwd, run_id, results, now)
    return {"mode": mode, "landed": landed, "relanded": [r for r in results if r.get("landed")],
            "land_results": results, "replan": replanned, "resume": resumed, "saved": saved,
            "orphans_removed": removed}


# --- speedup (BU6.4) and run end ---------------------------------------------

def speedup(st):
    durs = [v["t_end"] - v["t_start"] for v in st["tasks"].values()
            if v["status"] in (LANDED, REOPENED) and v.get("t_start") is not None and v.get("t_end") is not None]
    if not durs or st.get("build_start") is None or st.get("build_end") is None:
        return None
    wall = st["build_end"] - st["build_start"]
    if wall <= 0:
        return None
    return round(sum(durs) / wall, 3)


def actual_lanes(st):
    """Lanes actually used: 1 after a serial fallback, else the most run at once."""
    return 1 if st.get("serial") else max(1, int(st.get("max_parallel") or 1))


def _read_header(run_path):
    """(gear, speedup, lanes) of a past run, from run.jsonl or live.jsonl."""
    compact = os.path.join(run_path, "run.jsonl")
    try:
        if os.path.exists(compact):
            with open(compact, encoding="utf-8") as fh:
                head = json.loads(fh.readline() or "{}")
            return head.get("gear"), head.get("speedup"), head.get("lanes")
        gear = sp = lanes = None
        with open(os.path.join(run_path, "live.jsonl"), encoding="utf-8") as fh:
            for line in fh:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("ev") == "run.start":
                    gear = ev.get("gear")
                elif ev.get("ev") == "run.end":
                    sp = ev.get("speedup")
                elif ev.get("ev") == "plan":
                    lanes = ev.get("lanes")  # the last plan event holds the lanes actually used
        return gear, sp, lanes
    except (OSError, ValueError):
        return None, None, None


def _start_time(run_path):
    try:
        with open(os.path.join(run_path, "start"), encoding="utf-8") as fh:
            return float(fh.read().strip())
    except (OSError, ValueError):
        return os.path.getmtime(run_path)


def speedup_history(root, exclude=None, since=None):
    """[(start, speedup)] of past gear-3 runs that actually used lanes, oldest first."""
    base = os.path.join(root, ".temper", "runs")
    out = []
    try:
        names = os.listdir(base)
    except FileNotFoundError:
        return out
    for name in names:
        if name == exclude or not temper_record.RUN_ID_RE.fullmatch(name):
            continue
        path = os.path.join(base, name)
        gear, sp, lanes = _read_header(path)
        if gear != 3 or isinstance(sp, bool) or not isinstance(sp, (int, float)):
            continue
        if not isinstance(lanes, int) or isinstance(lanes, bool) or lanes <= 1:
            continue  # serial runs, and runs that fell back to serial, say nothing about lanes
        start = _start_time(path)
        if since is not None and start <= since:
            continue
        out.append((start, float(sp)))
    out.sort()
    return out


def _median(xs):
    xs = sorted(xs)
    k = len(xs)
    return xs[k // 2] if k % 2 else (xs[k // 2 - 1] + xs[k // 2]) / 2.0


def end_run(cwd, run_id, outcome, pr=None, now=None):
    """Record actual lanes and speedup; apply the lanes rule (BU6.4); append run.end."""
    with _locked(cwd, run_id) as st:
        root = st["root"]
        sp = speedup(st)
        used = actual_lanes(st)
        n_tasks = len(st["tasks"])
        _ev(st, {"ev": "plan", "path": st["plan"], "tasks": n_tasks, "lanes": used}, now)
        setting = lane_setting(root)
        ruling = None
        if st.get("gear") == 3 and sp is not None and used > 1 and setting.get("lanes") != 1:
            hist = speedup_history(root, exclude=run_id, since=setting.get("lanes_on_since"))
            mine = _start_time(_run_dir(root, run_id))
            window = sorted(hist + [(mine, sp)])[-SPEEDUP_WINDOW:]
            if len(window) == SPEEDUP_WINDOW:
                med = _median([s for _, s in window])
                if med < SPEEDUP_FLOOR:
                    data = {"lanes": 1, "set_by": run_id, "median": round(med, 3), "at": _now(now),
                            "announce": True,
                            "reason": "median speedup of the last %d gear-3 runs is %.2fx, below %.2fx"
                                      % (SPEEDUP_WINDOW, med, SPEEDUP_FLOOR)}
                    os.makedirs(os.path.join(root, ".temper"), exist_ok=True)
                    _write_json(_settings_path(root), data)
                    ruling = data["reason"]
                    _ev(st, {"ev": "ruling", "ruling": "lanes: 1 for this repo",
                             "summary": _clip(ruling + "; turn back on with temper_run.py lanes-on")}, now)
        event = {"ev": "run.end", "outcome": _clip(outcome)}
        if sp is not None:
            event["speedup"] = sp
        if pr is not None:
            event["pr"] = int(pr)
        _ev(st, event, now)
        st["ended"] = outcome
        return {"outcome": outcome, "speedup": sp, "lanes_used": used, "lanes_ruling": ruling}


def status(cwd, run_id):
    st = _load(_root(cwd), run_id)
    return {"run": run_id, "checkout": st["checkout"], "branch": st["branch"], "lanes": effective_lanes(st),
            "serial": st.get("serial"), "hold": st.get("hold"),
            "tasks": {k: {"status": v["status"], "path": v.get("path"), "branch": v.get("branch"),
                          "attempt": v["attempt"], "rounds": v["rounds"], "acc_fails": len(v["acc_fails"]),
                          "dispatch_failures": v["dispatch_failures"], "held": v.get("held", False),
                          "blocker": v.get("blocker"), "commits_on_branch": v.get("commits_on_branch", [])}
                      for k, v in st["tasks"].items()},
            "speedup": speedup(st)}


# --- CLI ---------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(prog="temper_run.py", description="temper orchestrator core (build BU4-BU8)")
    ap.add_argument("--repo", default=None, help="a path inside the run checkout (default: cwd)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init")
    p.add_argument("run")
    p.add_argument("--plan", required=True)
    p.add_argument("--lanes", type=int, default=3)
    p.add_argument("--gear", type=int, default=3, choices=(1, 2, 3))
    p.add_argument("--hotspot", action="append", default=[])
    p.add_argument("--no-worktrees", metavar="REASON", default=None)
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    for name in ("next", "land", "status"):
        sub.add_parser(name).add_argument("run")
    for name in ("start", "accept", "finish", "restart", "reviewer-unavailable"):
        q = sub.add_parser(name)
        q.add_argument("run")
        q.add_argument("task", type=int)
        if name == "restart":
            q.add_argument("--reset-limits", action="store_true")
            q.add_argument("--ruling", default=None)
    for name in ("hold", "release"):
        q = sub.add_parser(name)
        q.add_argument("run")
        q.add_argument("--task", type=int, action="append", default=[])
    p = sub.add_parser("commit")
    p.add_argument("run")
    p.add_argument("task")
    p.add_argument("--type", required=True)
    p.add_argument("--subject", required=True)
    p.add_argument("--path", action="append", default=[])
    p.add_argument("--round", type=int, default=None)
    p.add_argument("--fixes-run", default=None)
    p = sub.add_parser("reviewed")
    p.add_argument("run")
    p.add_argument("task", type=int)
    p.add_argument("--round", type=int, required=True)
    p.add_argument("--open", type=int, required=True)
    p = sub.add_parser("block")
    p.add_argument("run")
    p.add_argument("task", type=int)
    p.add_argument("--summary", required=True)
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
    sub.add_parser("lanes-on")
    sub.add_parser("lanes-announced")
    a = ap.parse_args(argv)
    cwd = a.repo or os.getcwd()
    c = a.cmd
    try:
        if c == "init":
            r = init_run(cwd, a.run, a.plan, a.lanes, a.gear, a.hotspot, a.no_worktrees, a.timeout)
        elif c == "next":
            r = next_tasks(cwd, a.run)
        elif c == "start":
            r = start_task(cwd, a.run, a.task)
        elif c == "commit":
            r = commit_task(cwd, a.run, a.task, a.type, a.subject, a.path, a.round, a.fixes_run)
        elif c == "accept":
            r = run_acceptance(cwd, a.run, a.task)
        elif c == "reviewed":
            r = reviewed(cwd, a.run, a.task, a.round, a.open)
        elif c == "block":
            r = block_task(cwd, a.run, a.task, a.summary)
        elif c == "finish":
            r = finish_task(cwd, a.run, a.task)
        elif c == "land":
            r = land(cwd, a.run)
        elif c == "restart":
            r = restart_task(cwd, a.run, a.task, a.reset_limits, a.ruling)
        elif c == "dispatch-failed":
            r = dispatch_failed(cwd, a.run, a.task, a.kind)
        elif c == "reviewer-unavailable":
            r = reviewer_unavailable(cwd, a.run, a.task)
        elif c == "hold":
            r = hold(cwd, a.run, a.task or None)
        elif c == "release":
            r = release(cwd, a.run, a.task or None)
        elif c == "resume":
            r = resume(cwd, a.run, a.mode)
        elif c == "end":
            r = end_run(cwd, a.run, a.outcome, a.pr)
        elif c == "status":
            r = status(cwd, a.run)
        elif c == "lanes-announced":
            r = lanes_announced(cwd)
        else:
            r = {"lanes_on": lanes_on(cwd)}
    except RunError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 3 if isinstance(exc, WorktreeUnavailable) else 2
    print(json.dumps(r, indent=1, sort_keys=True))
    if c == "accept" and not r.get("ok"):
        return 1
    if c == "next" and r.get("stop"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
