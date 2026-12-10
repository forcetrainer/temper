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
                [--no-worktrees REASON] [--timeout SECS] [--no-accept-gate]
                (the accept gate, on by default: a task commit needs a passing
                `accept` on exactly that tree, BU3.3)
  temper_run.py next <run>                    tasks that may start now, or a stop
  temper_run.py start <run> <task>            create the lane (worktree from the run tip)
  temper_run.py commit <run> <task|final|docs> --type T (--subject S | --subject-file F) --path P ...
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
  temper_run.py run-start <run> --gear G --class C --harness H [--source S | --source-file F] [--spec P ...]
                [--harness-version V] [--catalog FILE]
                                              preflight, pin models, record run.start (BU2)
  temper_run.py test-harness [--run R --answer setup|acceptance-only [--wait SECS]]
                                              the no-test-harness question (BU0) and its answer
  temper_run.py tamper <run> <task|final> [--allow PATH ... --ruling TEXT] [--approval SHA]
  temper_run.py tamper-ack <run> <task|final> --ruling TEXT
                                              accept open tamper flags (a ruling); else they block landing
  temper_run.py dispose <run> <task|final|merge> --verdict FILE [--area GLOB ...] [--defer ID ...]
                [--reviewer main|security|second-family] [--merge SHA]
  temper_run.py amend-plan <run> --plan P --ruling TEXT [--summary TEXT]
                                              re-pin the run's plan (the copy accept and the
                                              scheduler read) and record plan.amend and the ruling
  temper_run.py merge-scope <run> [--merge SHA]   after a follow-up's merge is reviewed: the run base
                                              moves to the merge commit (a ruling)
  temper_run.py second-family <run> [--spec P ...] [--base SHA] [--timeout SECS]
                                              the second-family reviewer (RV10); "not run" is never a pass

The plan is pinned: init copies it into the run record (plan.md, with its
sha256 in state.json), and acceptance and scheduling read only that copy.

Config: temper.toml at the checkout root (docs_root, test_command, ci, explain, hotspots,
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


# Every diff a script reads or saves: plain, with a/ and b/ prefixes, whatever the
# user's config says (color.ui=always, diff.noprefix, an external diff driver).
DIFF_FLAGS = ("--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/")


def _patch_id(cwd, a, b):
    """git patch-id --stable of the diff a..b ('' for an empty diff)."""
    diff = _git(cwd, "diff", *DIFF_FLAGS, "--binary", a, b).stdout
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

GEAR1_NO_SPEC_RE = re.compile(r"^Task \d+: Spec has no \[spec#section\] reference")


def init_run(cwd, run_id, plan, lanes=3, gear=3, hotspots=(), no_worktrees=None,
             timeout=DEFAULT_TIMEOUT, now=None, tamper_gate=None, accept_gate=False):
    """Create the run state. The run checkout is cwd's own worktree and branch;
    records stay at the main checkout root.

    tamper_gate: landing needs a tamper scan covering each lane's HEAD (RV8).
    None (default) turns it on when the run was started with `run-start` (BU2,
    which precedes planning); pass True or False to choose explicitly.

    accept_gate (BU3.3): a task commit needs a passing acceptance run on exactly
    the tree being committed (`accept` records the tree's hash). The CLI turns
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
    lane_ns = "temper/%s/" % run_id  # lane branches: temper/<run>/task-<n> (start_task)
    if branch.startswith(lane_ns) or lane_ns.startswith(branch + "/"):
        raise RunError("the run branch %r collides with this run's lane branches (%s<task>): git cannot hold "
                       "both refs, so every lane would fall back to serial; name the run branch "
                       "temper/pr-%s instead (in %s: `git branch -m %s temper/pr-%s`), then re-run init"
                       % (branch, lane_ns, run_id, checkout, branch, run_id))
    plan_abs = os.path.realpath(plan if os.path.isabs(plan) else os.path.join(checkout, plan))
    rel = os.path.relpath(plan_abs, checkout)
    if rel.startswith(".."):
        raise RunError("plan %s is outside the run checkout %s; pass a plan under docs/temper/plans/" % (plan, checkout))
    tasks, plan_data = _read_plan(plan_abs, gear, rel)
    if lanes < 1:
        raise RunError("lanes must be at least 1; pass --lanes 1 for serial")
    if _git(root, "check-ignore", "-q", ".temper/", check=False,
            env={"GIT_LITERAL_PATHSPECS": "0"}).returncode != 0:
        raise RunError("`.temper/` is not ignored by git; add the line `.temper/` to .gitignore (setup does this). The run checkout "
                       "comes from origin/<default branch>, so commit and push setup's changes to the default "
                       "branch (via a PR), then make the run's branch and worktree again")
    if not _is_clean(checkout):
        raise RunError("the working tree at %s is not clean; commit or stash the changes, then re-run (BU7.5)" % checkout)
    base = _out(checkout, "rev-parse", "HEAD")
    cfg = load_config(checkout, base=base)  # hotspots from the committed config at the run's start
    hotspots = list(dict.fromkeys(list(cfg["hotspots"]) + list(hotspots)))
    setting = lane_setting(root)
    note = None
    st = {
        "run": run_id, "root": root, "checkout": checkout, "plan": rel, "branch": branch, "base": base,
        # config_base: the approved commit the run started from. temper.toml (reviewer, health,
        # brief settings) and `tamper final --approval` always use it, even after merge-scope
        # moves `base`.
        "config_base": base,
        "gear": gear, "lanes": lanes, "hotspots": list(hotspots), "timeout": timeout,
        "serial": None, "hold": False, "tasks": {}, "build_start": None, "build_end": None,
        "stops": [], "max_parallel": 0,
        "tamper_gate": (os.path.exists(os.path.join(d, "models.json")) if tamper_gate is None
                        else bool(tamper_gate)),
        "accept_gate": bool(accept_gate),
        "klass": _run_class(root, run_id),
    }
    _pin_plan(st, plan_data)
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
            "lanes": effective_lanes(st), "serial": st["serial"], "note": note,
            "plan_sha256": st["plan_sha256"], "hotspots": st["hotspots"]}


def _run_class(root, run_id):
    """The run's class (feature, bug, follow-up, spike) from its run.start event, if any."""
    try:
        with open(temper_record.live_path(run_id, root), encoding="utf-8") as fh:
            for line in fh:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get("ev") == "run.start":
                    return ev.get("class")
    except (OSError, temper_record.RecordError):
        pass
    return None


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
            raise RunError("the amended plan drops task(s) %s, which already started or landed; keep them in the "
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
        raise RunError("the plan committed on the run branch drops task(s) %s, which already started or landed; "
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
            "t_start": None, "t_end": None, "reviewed_patch_id": None, "rounds": 0,
            "acc_fails": [], "acc_ok": None, "dispatch_failures": 0, "re_review": False, "held": False}
    if keep:
        for k in LIMIT_KEYS:
            lane[k] = keep.get(k, lane[k])
        if keep.get("cleared_blockers"):
            lane["cleared_blockers"] = list(keep["cleared_blockers"])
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
        new = _new_lane(lane["attempt"] + 1, keep=None if reset_limits else lane)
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
        if isinstance(tag, int) and st.get("accept_gate"):  # BU3.3: commit only what passed acceptance
            tested = lane.get("acc_tree") if lane.get("acc_ok") else None
            if not tested:
                raise RunError("task %d has no passing acceptance run for this tree; run `temper_run.py accept "
                               "%s %d` and commit only after it passes" % (tag, run_id, tag))
            if _tree_hash(where) != tested:
                raise RunError("task %d's tree changed since its last passing acceptance run; run "
                               "`temper_run.py accept %s %d` again, then commit" % (tag, run_id, tag))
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
        if tested is not None and committed != tested:
            raise RunError("commit %s does not hold the tree that passed acceptance (a hook changed it?); run "
                           "`temper_run.py accept %s %d` again before review" % (sha[:12], run_id, tag))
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
    lane = _task(st, n)
    if lane["attempt"] != snap["attempt"] or lane["status"] not in OPEN:
        raise RunError("task %d's lane changed while acceptance ran (now %s, attempt %d); run "
                       "`temper_run.py accept %s %d` again" % (n, lane["status"], lane["attempt"], st["run"], n))
    head = _out(snap["cwd"], "rev-parse", "HEAD") if os.path.isdir(snap["cwd"]) else None
    if head != snap["head"]:
        return {"task": n, "ok": False, "discarded": True, "exit": None, "command": None, "output": "",
                "blocker": None, "note": "a commit landed while acceptance ran; the result is stale and was "
                                         "discarded; run `temper_run.py accept %s %d` again" % (st["run"], n)}
    if _tree_hash(snap["cwd"]) != snap["tree"]:
        # the tree changed while the commands ran: the result is for no single tree, so no pass
        lane["acc_ok"], lane["acc_tree"] = False, None
        return {"task": n, "ok": False, "discarded": True, "exit": None, "command": None, "output": "",
                "blocker": None, "note": "the lane's files changed while acceptance ran (a command or another "
                                         "process edited them); the result was discarded; leave the lane alone "
                                         "and run `temper_run.py accept %s %d` again" % (st["run"], n)}
    code = failed[1] if failed else 0
    _ev(st, {"ev": "acceptance", "task": n, "exit": code, "duration": round(total, 3),
             "env_failure": code in (126, 127)}, now)
    res = {"task": n, "ok": failed is None, "exit": code, "command": failed[0] if failed else None,
           "output": failed[2][-4000:] if failed else "", "blocker": None}
    lane["acc_ok"] = failed is None
    lane["acc_tree"] = snap["tree"] if lane["acc_ok"] else None
    res["tree"] = snap["tree"]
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
    for n in finished:  # RV8: the last scan must cover the lane's HEAD, and leave nothing open
        lane = st["tasks"][str(n)]
        tam = lane.get("tamper") or {}
        scan = "`temper_run.py tamper %s %d`" % (st["run"], n)
        if st.get("tamper_gate") and not tam:
            raise RunError("task %d was never tamper-scanned; run %s before landing" % (n, scan))
        path = st["checkout"] if _serial_lane(st, lane) else lane.get("path")
        head = _out(path, "rev-parse", "HEAD") if tam and path and os.path.isdir(path) else None
        if tam and tam.get("head") != head:
            raise RunError("task %d has commits after its last tamper scan (scanned %s, now %s); run %s again"
                           % (n, str(tam.get("head"))[:12], str(head)[:12], scan))
        if tam.get("open"):
            raise RunError("task %d has open tamper flags (%s); have the worker revert the edit and run "
                           "`temper_run.py tamper %s %d` again, or accept it with "
                           "`temper_run.py tamper-ack %s %d --ruling <why>`"
                           % (n, ", ".join("%s %s" % (f["kind"], f["path"]) for f in tam.get("flags", [])[:3]),
                              st["run"], n, st["run"], n))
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
            _git(co, "cherry-pick", "--abort", check=False)  # a partial landing is undone, then re-landed
        if os.path.exists(_git_path(co, "MERGE_HEAD")):
            _git(co, "merge", "--abort", check=False)
        _git(co, "worktree", "prune", check=False)
        removed, s = _clean_orphans(st, now)
        saved += s
        p = _salvage(st, co, "checkout", now)  # anything an abort left behind
        if p:
            saved.append(p)
        _adopt_committed_plan(st, now)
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
            "orphans_removed": removed, "merge": merge}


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
        mb = _merge_base(st) if os.path.isdir(st["checkout"]) else None
        if mb:
            event["merge_base"] = mb
        totals = _run_totals(root, run_id, now)
        event.update(totals)
        _ev(st, event, now)
        st["ended"] = outcome
        return {"outcome": outcome, "speedup": sp, "lanes_used": used, "lanes_ruling": ruling,
                "merge_base": mb, "totals": totals}


def _run_totals(root, run_id, now=None):
    """RC4/RC7 totals the live log can give: wall time, stops, rulings, deferrals,
    and tokens when dispatches reported them."""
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
            "config_base": _config_base(st), "plan": st["plan"], "gear": st.get("gear"), "lanes": effective_lanes(st),
            "serial": st.get("serial"), "hold": st.get("hold"),
            "tasks": {k: {"status": v["status"], "path": v.get("path"), "branch": v.get("branch"),
                          "attempt": v["attempt"], "rounds": v["rounds"], "acc_fails": len(v["acc_fails"]),
                          "dispatch_failures": v["dispatch_failures"], "held": v.get("held", False),
                          "blocker": v.get("blocker"), "commits_on_branch": v.get("commits_on_branch", [])}
                      for k, v in st["tasks"].items()},
            "speedup": speedup(st)}


def _merge_base(st, remote=None):
    """merge-base(<remote>/<default branch>, HEAD) in the run checkout: the remote's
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
            mb = _out(co, "merge-base", ref, "HEAD", check=False)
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
    never); hotspots (globs that run alone); [models.<harness>.<tier>]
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
        "hotspots": want(data, "hotspots", list, "hotspots", []),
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
    if not all(isinstance(c, str) and c.strip() for c in cfg["hotspots"]):
        raise RunError("%s: hotspots must be a list of glob strings; fix it in %s" % (path, path))
    if cfg["explain"] not in EXPLAIN_OPTIONS:
        raise RunError("%s: explain must be one of %s; fix it in %s" % (path, ", ".join(EXPLAIN_OPTIONS), path))
    return cfg


# --- run start (BU2) ---------------------------------------------------------

HARNESS_EVENT = {"claude-code": "claude", "codex": "codex"}


def _default_preflight(repo, reviewer_cmd, reviewer_health):
    import temper_preflight
    return temper_preflight.run_preflight(repo, reviewer_cmd=reviewer_cmd or None,
                                          reviewer_health=reviewer_health or None)


def start_run(cwd, run_id, gear, klass, harness, source=None, specs=(), harness_version=None,
              catalog=None, preflight=None, now=None):
    """Run start (BU2): preflight, pin the tier models, record `run.start`.

    Preflight failures that stop the run (HA5) are recorded as a stop; worktrees
    unavailable means serial lanes (pass --no-worktrees to `init`); a second-family
    reviewer that did not respond is recorded "not run" when the final review
    asks for it. `preflight` is injectable so tests never touch the network.
    The `plan` event follows from `init` once the plan exists."""
    import temper_models
    if harness not in HARNESS_EVENT:
        raise RunError("unknown harness %r; pass --harness claude-code or --harness codex" % harness)
    top = _toplevel(cwd)
    head = _out(top, "rev-parse", "HEAD", check=False)
    cfg = load_config(cwd, base=head or None)   # the committed config at the run's start
    root = _root(cwd)
    d = _run_dir(root, run_id)
    pre = (preflight or _default_preflight)(top, cfg["reviewer"]["command"], cfg["reviewer"]["health"])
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
                 "reviewer_run": bool(pre.get("reviewer_run")), "serial": bool(pre.get("serial")),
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
            "serial": bool(pre.get("serial")), "alerts": list(pre.get("alerts", [])),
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
        raise RunError("task %d has no open lane (status %s)" % (n, lane["status"]))
    return n, _where(st, lane), lane["start"], st["base"]


def tamper_check(cwd, run_id, task, allow=(), approval=None, now=None, ruling=None):
    """Tamper-scan a task's committed diff (or the whole change, for 'final').

    Tamper flags don't go through disposition. An open flag on a task blocks
    landing that lane until a re-scan of the task's diff is clean (the worker
    reverted or fixed it) or the orchestrator accepts it with `tamper-ack` (a
    ruling). Every scan of a task, and any flagged final scan, is recorded as a
    `tamper` event (kind `clean` when nothing is flagged)."""
    import temper_tamper
    allow = list(allow)
    if allow and not (ruling or "").strip():
        raise RunError("--allow accepts edits to existing tests; give the reason with --ruling <why> "
                       "(it is recorded as a ruling and shown in the PR)")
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
        res = temper_tamper.scan(where, start, head, approval=approval, amendments=amend, allow=list(allow))
    except temper_tamper.TamperError as exc:
        raise RunError(str(exc))
    flags = res["flags"]
    with _locked(cwd, run_id) as st:
        holder = st.setdefault("tamper_final", {}) if tag == "final" else _task(st, tag)
        prior = holder.get("tamper") or {}
        holder["tamper"] = {"open": bool(flags), "head": head, "acked": False,
                            "flags": [{"kind": f["kind"], "path": f["path"]} for f in flags]}
        task_field = {} if tag == "final" else {"task": tag}
        if allow:
            _ev(st, dict({"ev": "tamper", "kind": "allowed", "paths": sorted(p[:300] for p in allow)},
                         **task_field), now)
            _ev(st, dict({"ev": "ruling", "ruling": _clip("tamper allow: %s" % ruling),
                          "summary": _clip("accepted edits to existing tests: %s" % ", ".join(allow))},
                         **task_field), now)
        if flags or (tag != "final") or prior.get("open"):
            event = {"ev": "tamper", "kind": _clip(",".join(sorted({f["kind"] for f in flags})) or "clean"),
                     "paths": sorted({f["path"][:300] for f in flags})}
            if tag != "final":
                event["task"] = tag
            _ev(st, event, now)
    return {"task": tag, "open": bool(flags), "flags": flags, "spec_changes": res["spec_changes"]}


def tamper_ack(cwd, run_id, task, ruling, now=None):
    """Accept a task's open tamper flags (e.g. a legitimate test rename), recorded as a ruling."""
    if not (ruling or "").strip():
        raise RunError("tamper-ack needs --ruling <why the flagged edit is legitimate>")
    with _locked(cwd, run_id) as st:
        if str(task) == "final":
            holder, tag = st.setdefault("tamper_final", {}), "final"
        else:
            tag = int(task)
            holder = _task(st, tag)
        tam = holder.get("tamper") or {}
        if not tam.get("open"):
            raise RunError("task %s has no open tamper flags; run `temper_run.py tamper %s %s` first"
                           % (tag, run_id, tag))
        tam.update(open=False, acked=True)
        event = {"ev": "ruling", "ruling": _clip("tamper ack: %s" % ruling),
                 "summary": _clip("accepted tamper flags: %s"
                                  % ", ".join(sorted({f["kind"] for f in tam.get("flags", [])})))}
        if tag != "final":
            event["task"] = tag
        _ev(st, event, now)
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
    `stop` on a real fork."""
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
            tag, where, _start, base = _review_target(st, task)
            state_name = ("dispose-final-%s.json" % (reviewer or "main")) if tag == "final" else \
                "dispose-%s.json" % tag
            if st.get("klass") == "follow-up":
                # A follow-up's PR already holds earlier runs' changes: they are this PR's code,
                # never "older code", so disposition runs against the default branch's merge-base.
                base = _merge_base(st) or base
        head = _out(where, "rev-parse", "HEAD")
        root = st["root"]
        area = list(area) if area is not None else plan_area(st)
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
                                     state_path=state_path, defer=list(defer))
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
            st.setdefault("final_reviews", {})[reviewer or "main"] = {"head": head, "round": out["round"]}
    fix = [r for r in out["dispositions"] if r["outcome"] in (temper_dispose.FIX, temper_dispose.FIX_RULING)]
    out["fix_list"] = [{"id": r["id"], "location": r["location"], "summary": r["summary"]} for r in fix]
    out["open"] = len(fix)
    out["stop"] = stop
    return out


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

    Refuses unless: the merge's first parent is the current run base (so no landed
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
    reason = _clip(reason, 80)
    _ev(rec, dict({"ev": "dispatch", "role": "second-family", "duration": round(duration, 3),
                   "outcome": _clip("not run: %s" % reason)}, **task_field), now)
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
        return _not_run(rec, "not configured ([reviewer] command in %s)" % CONFIG_FILE, 0.0, task_field, now)
    try:
        with open(os.path.join(d, "preflight.json"), encoding="utf-8") as fh:
            if json.load(fh).get("reviewer_run") is False:
                return _not_run(rec, "did not respond at preflight", 0.0, task_field, now)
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
            return _not_run(rec, "bad command (%s)" % exc, 0.0, task_field, now)
        if not argv:
            return _not_run(rec, "empty command", 0.0, task_field, now)
        env = dict(os.environ, TEMPER_DIFF_FILE=diff_file, TEMPER_SPECS_FILE=specs_file,
                   TEMPER_VERDICT_SCHEMA=temper_dispose.SCHEMA_PATH, TEMPER_RUN=run_id)
        limit = timeout or cfg["reviewer"]["timeout"]
        try:
            code, out = _run_group(argv, top, env, limit)
        except subprocess.TimeoutExpired:
            return _not_run(rec, "timed out after %ds" % limit, time.time() - t0, task_field, now)
        except OSError as exc:
            return _not_run(rec, "could not start %s (%s)" % (argv[0], exc.strerror or exc),
                            time.time() - t0, task_field, now)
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


# --- CLI ---------------------------------------------------------------------

def _read_text_file(path, flag):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise RunError("cannot read %s %s (%s); write the text to that file (UTF-8) first" % (flag, path, exc))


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
    p.add_argument("--no-accept-gate", action="store_true",
                   help="allow task commits without a passing acceptance run on the same tree (BU3.3)")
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
    p.add_argument("--subject", default=None)
    p.add_argument("--subject-file", default=None,
                   help="read the subject from this file (for text from a review or an issue)")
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
    p.add_argument("--allow", action="append", default=[])
    p.add_argument("--ruling", default=None, help="required with --allow: why the test edits are legitimate")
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
    p = sub.add_parser("amend-plan")
    p.add_argument("run")
    p.add_argument("--plan", required=True)
    p.add_argument("--ruling", required=True, help="why the plan changed (recorded; shown in the PR)")
    p.add_argument("--summary", default=None, help="what changed (the plan.amend summary; default: the ruling)")
    p = sub.add_parser("merge-scope")
    p.add_argument("run")
    p.add_argument("--merge", default=None, help="the merge commit (default HEAD)")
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
            r = init_run(cwd, a.run, a.plan, a.lanes, a.gear, a.hotspot, a.no_worktrees, a.timeout,
                         accept_gate=not a.no_accept_gate)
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
            r = commit_task(cwd, a.run, a.task, a.type, subject, a.path, a.round, a.fixes_run)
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
            r = tamper_check(cwd, a.run, a.task, a.allow, a.approval, ruling=a.ruling)
        elif c == "tamper-ack":
            r = tamper_ack(cwd, a.run, a.task, a.ruling)
        elif c == "dispose":
            r = dispose_review(cwd, a.run, a.task, _read_verdict(a.verdict), a.area, a.defer,
                               reviewer=a.reviewer, merge=a.merge)
        elif c == "merge-scope":
            r = merge_scope(cwd, a.run, a.merge)
        elif c == "second-family":
            r = second_family_review(cwd, a.run, a.spec, a.base, timeout=a.timeout)
        else:
            r = {"lanes_on": lanes_on(cwd)}
    except RunError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 3 if isinstance(exc, WorktreeUnavailable) else 2
    print(json.dumps(r, indent=1, sort_keys=True))
    if c == "accept" and not r.get("ok"):
        return 1
    if c == "run-start" and r.get("stop"):
        return 1
    if c == "tamper" and r.get("open"):
        return 1
    if c == "next" and r.get("stop"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
