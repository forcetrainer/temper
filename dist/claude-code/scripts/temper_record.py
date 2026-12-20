#!/usr/bin/env python3
"""temper run records: create runs and append validated events (records RC2-RC4).

Usage:
  temper_record.py new <slug> --harness claude-code|codex
                                                 create a run in that harness's record
                                                 folder, print its id
  temper_record.py where <run id>                the run's record folder, brief folder,
                                                 findings list and PR body file (JSON)
  temper_record.py list [--stopped] [--branch B] runs in either record folder (JSON)
  temper_record.py move <run id>                 move a run from <root>/.temper/ into
                                                 Claude Code's record folder (resume)
  temper_record.py append <run id> <event-json>  validate and append one event
                                                 (use - to read the JSON from stdin)
  temper_record.py compact <run id>              write run.jsonl, then delete live.jsonl
  temper_record.py show <run id | file>          expand a compact record for reading
  temper_record.py export [run id ...] [--since <date>] [--strip-summaries]
                          [--strip-paths] [--out <file>] [--dry-run] [--no-gh]
                                                 bundle compact records into one local
                                                 file (never uploads anything)

Records belong to the main checkout (resolved from `git rev-parse
--git-common-dir`), never to a linked worktree. The record folder is chosen
by `new` (RC2.1): on Claude Code `temper-records/` in the git common dir, on Codex
`<root>/.temper/`; a run is `runs/<run id>/` there, its briefs `briefs/<run id>/`.
Every other command finds a run by id in either folder.

Python 3 standard library only.
"""

import datetime
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import tempfile
import subprocess
import sys
import time

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None

SCHEMA_VERSION = 1
RUN_ID_RE = re.compile(r"[0-9]{8}-[a-z0-9]+(?:-[a-z0-9]+)*-[0-9a-f]{4}")
SCHEMA_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "schemas", "event.json"
)

# Field names that suggest forbidden content (RC3.2). Used only to make the
# error for an unknown field more helpful; the schema itself rejects them.
FORBIDDEN_HINTS = (
    "output", "stdout", "stderr", "log", "env", "environ", "content", "contents",
    "body", "text", "brief", "prompt", "transcript", "message", "diff",
)


class RecordError(Exception):
    """An error whose message names the fix (X2)."""


# --- schema validation -------------------------------------------------------

def load_schema(path=None):
    try:
        with open(path or SCHEMA_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as exc:
        raise RecordError(
            "cannot read the event schema (%s): restore schemas/event.json from the plugin" % exc
        )


def _type_ok(value, name):
    if name == "string":
        return isinstance(value, str)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "array":
        return isinstance(value, list)
    if name == "object":
        return isinstance(value, dict)
    if name == "null":
        return value is None
    return False


def _same(a, b):
    """Equality that does not treat True as 1 (bool is not int)."""
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def _resolve(node, root):
    while isinstance(node, dict) and "$ref" in node:
        ref = node["$ref"]
        if not ref.startswith("#/"):
            raise RecordError("unsupported $ref %r in schemas/event.json" % ref)
        target = root
        for part in ref[2:].split("/"):
            target = target[part]
        node = target
    return node


def _where(path):
    return ".".join(str(p) for p in path) or "event"


def _check(value, node, root, path, errors):
    node = _resolve(node, root)
    here = _where(path)
    if "const" in node and not _same(value, node["const"]):
        errors.append("field '%s': must be %r (got %r); set it to that value" % (here, node["const"], value))
        return
    if "enum" in node and not any(_same(value, e) for e in node["enum"]):
        errors.append("field '%s': %r is not allowed; use one of %s" % (here, value, ", ".join(map(repr, node["enum"]))))
        return
    if "type" in node and not _type_ok(value, node["type"]):
        errors.append("field '%s': expected %s, got %s; fix the value's type" % (here, node["type"], type(value).__name__))
        return
    if isinstance(value, str):
        if "maxLength" in node and len(value) > node["maxLength"]:
            errors.append(
                "field '%s': %d characters, limit is %d; shorten it (records hold ids, counts, paths and short summaries, never output or content)"
                % (here, len(value), node["maxLength"])
            )
        if "pattern" in node and not re.fullmatch(node["pattern"], value):
            errors.append("field '%s': must be a single line of plain text; remove line breaks (never record output or content)" % here)
    if isinstance(value, float) and not math.isfinite(value):
        errors.append("field '%s': %r is not a finite number; use a plain number" % (here, value))
        return
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in node and value < node["minimum"]:
            errors.append("field '%s': %r is below the minimum %r; use a value of at least %r" % (here, value, node["minimum"], node["minimum"]))
    if isinstance(value, list) and "items" in node:
        for i, item in enumerate(value):
            _check(item, node["items"], root, path + [i], errors)
    if isinstance(value, dict):
        props = node.get("properties", {})
        for name in node.get("required", []):
            if name not in value:
                errors.append("field '%s': required but missing; add it" % _where(path + [name]))
        extra = node.get("additionalProperties", True)
        for name, item in value.items():
            if name in props:
                _check(item, props[name], root, path + [name], errors)
            elif extra is False:
                hint = ""
                if any(h in name.lower() for h in FORBIDDEN_HINTS):
                    hint = "; command output, environment values, file contents, briefs, prompts and transcripts are never recorded"
                errors.append(
                    "field '%s': not part of this event type; remove it%s" % (_where(path + [name]), hint)
                )
            elif isinstance(extra, dict):
                _check(item, extra, root, path + [name], errors)


def validate_event(event, schema=None):
    """Return a list of error strings (empty when the event is valid)."""
    schema = schema or load_schema()
    if not isinstance(event, dict):
        return ["event: must be a JSON object; pass {\"ev\": ..., \"t\": ...}"]
    branches = schema["oneOf"]
    names = [b["properties"]["ev"]["const"] for b in branches]
    if "ev" not in event:
        return ["field 'ev': required but missing; set it to one of %s" % ", ".join(names)]
    ev = event["ev"]
    branch = next((b for b in branches if b["properties"]["ev"]["const"] == ev), None)
    if branch is None:
        return ["field 'ev': unknown event type %r; use one of %s" % (ev, ", ".join(names))]
    errors = []
    _check(event, branch, schema, [], errors)
    return errors


# --- locations ---------------------------------------------------------------
#
# The record folder (RC2.1) belongs to the main checkout, never to a worktree.
# It is chosen once, when the run is created, by the harness:
#   claude-code  temper-records/ in the git common dir (`git rev-parse --git-common-dir`;
#                <root>/.git/temper-records/ in an ordinary clone), which a sandboxed
#                run checkout on Claude Code can write with no setting;
#   codex        <root>/.temper/, which Codex's workspace-write sandbox allows.
# Every later command finds a run by its id in whichever folder holds it (the
# git-dir one first: a run in both is the git-dir copy), so only `new` needs
# the harness.

# The Claude Code record folder, inside the git common dir.
GIT_DIR_RECORD_FOLDER = "temper-records"
RECORD_HARNESSES = ("claude-code", "codex")
HARNESS_FIX = "pass --harness claude-code or --harness codex"
MOVING = ".moving-"  # a run copy being moved: never a run id, never listed
# The only entries a record folder's top level ever holds, each a directory.
# Nothing is written as a file directly in a record folder. The Claude Code
# folder is `temper-records/`, not `temper/`, so it does not share a name with
# the `temper/...` branch prefix (git looks up a short name such as
# `temper/pr-<id>` as `$GIT_DIR/temper/pr-<id>` before the branch); this guard
# just keeps the folder's top level to those three directories.
RECORD_ENTRIES = ("runs", "briefs", "pr")

_MAIN_ROOTS = {}
_COMMON_DIRS = {}


def main_root(cwd=None):
    """The main checkout root, even when cwd is inside a linked worktree.

    Every record read and write needs it, so the answer is kept per directory
    for the life of the process, and re-checked only if the root has gone.
    """
    cwd = os.path.abspath(cwd or os.getcwd())
    key = os.path.realpath(cwd)
    root = _MAIN_ROOTS.get(key)
    if root is not None and os.path.isdir(key) and os.path.exists(os.path.join(root, ".git")) \
            and os.path.isdir(_COMMON_DIRS.get(key, "")):
        return root
    root, common = _find_main_root(cwd)
    _MAIN_ROOTS[key] = root
    _COMMON_DIRS[key] = common
    return root


def git_common_dir(cwd=None):
    """The real git common dir (`git rev-parse --git-common-dir`), shared by every worktree."""
    main_root(cwd)
    return _COMMON_DIRS[os.path.realpath(os.path.abspath(cwd or os.getcwd()))]


def _find_main_root(cwd):
    """(main checkout root, real git common dir)."""
    def git(*args):
        return subprocess.run(["git", *args], cwd=cwd, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)

    try:
        # One call for the usual case; outside a work tree --show-toplevel
        # fails, and the separate calls below sort that out.
        both = git("rev-parse", "--git-common-dir", "--git-dir", "--show-toplevel")
    except OSError:
        raise RecordError("git is not installed or not on PATH; install git")
    lines = both.stdout.splitlines()
    if both.returncode == 0 and len(lines) == 3:
        common = os.path.realpath(os.path.join(cwd, lines[0]))
        # In the main worktree (any layout: submodule, --separate-git-dir) the
        # git dir is the common dir, and the toplevel is the root.
        if os.path.realpath(os.path.join(cwd, lines[1])) == common:
            return lines[2], common
    else:
        proc = git("rev-parse", "--git-common-dir")
        if proc.returncode != 0:
            raise RecordError("%s is not inside a git repository; run from the project (git init if it has none)" % cwd)
        common = os.path.realpath(os.path.join(cwd, proc.stdout.strip()))
        gitdir = git("rev-parse", "--git-dir")
        top = git("rev-parse", "--show-toplevel")
        if gitdir.returncode == 0 and top.returncode == 0 and \
                os.path.realpath(os.path.join(cwd, gitdir.stdout.strip())) == common:
            return top.stdout.strip(), common
    # In a linked worktree: the usual layout is <root>/.git ...
    if os.path.basename(common) == ".git":
        return os.path.dirname(common), common
    # ... otherwise (submodules etc.) the first `worktree list` entry is the main one.
    wl = git("worktree", "list", "--porcelain")
    first = wl.stdout.split("\n", 1)[0] if wl.returncode == 0 else ""
    if first.startswith("worktree "):
        return first[len("worktree "):], common
    return os.path.dirname(common), common


def record_folder(harness, cwd=None):
    """The record folder a run made on `harness` lives in (RC2.1)."""
    if harness == "claude-code":
        return os.path.join(git_common_dir(cwd), GIT_DIR_RECORD_FOLDER)
    if harness == "codex":
        return os.path.join(os.path.realpath(main_root(cwd)), ".temper")
    raise RecordError("unknown harness %r; %s" % (harness, HARNESS_FIX))


def record_folders(cwd=None):
    """Both record folders, in lookup order: Claude Code's (git dir) first."""
    return [record_folder(h, cwd) for h in RECORD_HARNESSES]


def record_entry(folder, entry, *rest):
    """A path in a record folder, under one of RECORD_ENTRIES: nothing else is ever
    made at a record folder's top level."""
    if entry not in RECORD_ENTRIES:
        raise RecordError("%r is not a record folder entry (only %s); a record folder holds nothing else, "
                          "so put the file under one of them" % (entry, ", ".join(RECORD_ENTRIES)))
    return os.path.join(folder, entry, *rest)


def runs_dir(harness, cwd=None):
    return record_entry(record_folder(harness, cwd), "runs")


def runs_dirs(cwd=None):
    return [record_entry(f, "runs") for f in record_folders(cwd)]


def _check_id(run_id):
    if not (isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id)):
        raise RecordError(
            "run id %r is not <yyyymmdd>-<slug>-<4 hex>; use the id printed by `temper_record.py new <slug>`" % run_id
        )


def find_run(run_id, cwd=None):
    """The folder of run `run_id`, in whichever record folder holds it, or None."""
    _check_id(run_id)
    for base in runs_dirs(cwd):
        path = os.path.join(base, run_id)
        if os.path.isdir(path):
            return path
    return None


def no_run_message(run_id, cwd=None):
    return ("no run %s under %s or %s; check the id with `temper_record.py list`, or create a run with "
            "`temper_record.py new <slug> --harness claude-code|codex`" % (run_id, *runs_dirs(cwd)))


def run_dir(run_id, cwd=None):
    """The folder of an existing run; a RecordError naming both folders when there is none."""
    path = find_run(run_id, cwd)
    if path is None:
        raise RecordError(no_run_message(run_id, cwd))
    return path


def live_path(run_id, cwd=None):
    return os.path.join(run_dir(run_id, cwd), "live.jsonl")


def run_folder(run_dir_path):
    """The record folder that holds a run's folder."""
    return os.path.dirname(os.path.dirname(run_dir_path))


def brief_dir(run_id, cwd=None):
    """Where a run's briefs go: briefs/<run id>/ in the run's record folder (RC2.1)."""
    return record_entry(run_folder(run_dir(run_id, cwd)), "briefs", run_id)


def list_runs(cwd=None):
    """{run id: run folder} over both record folders; a run in both is the git-dir copy."""
    found = {}
    for base in runs_dirs(cwd):
        try:
            names = os.listdir(base)
        except OSError:
            continue
        for name in names:
            if RUN_ID_RE.fullmatch(name) and name not in found and os.path.isdir(os.path.join(base, name)):
                found[name] = os.path.join(base, name)
    return dict(sorted(found.items()))


def write_fix(path, cwd=None):
    """The fix for a refused write under `path`, for the record folder that holds it,
    whichever harness is running (RC2.1)."""
    real = os.path.realpath(path)
    git_folder = record_folder("claude-code", cwd)
    if real == git_folder or real.startswith(git_folder + os.sep):
        return ("the record folder is %s. On Claude Code, add the git common dir %s to the sandbox's write roots "
                "(`sandbox.filesystem.allowWrite`); on Codex, resume the run in Claude Code, where it was made"
                % (git_folder, git_common_dir(cwd)))
    folder = record_folder("codex", cwd)
    return ("the record folder is %s. On Codex, allow writes to the workspace (`--sandbox workspace-write`); "
            "on Claude Code, leave the run checkout (`ExitWorktree` with `keep`, or `/cd %s`) and resume the run "
            "from the main checkout, so its record is moved (`temper_record.py move <run id>`)"
            % (folder, main_root(cwd)))


def in_record_folder(path, cwd=None):
    """Is `path` inside either record folder?"""
    real = os.path.realpath(path)
    for f in map(os.path.realpath, record_folders(cwd)):
        if real == f or real.startswith(f + os.sep):
            return True
    return False


def record_write_error(exc, cwd=None):
    """The message for an OSError raised writing inside a record folder (naming the folder
    and its fix), or None when the error is about some other file."""
    path = getattr(exc, "filename", None)
    try:
        if isinstance(path, str) and in_record_folder(path, cwd):
            return str(write_error(path, getattr(exc, "strerror", None) or exc, cwd))
    except RecordError:
        return None
    return None


GIT_DIR_LABEL = "<git dir>"


def _rel_inside(path, base):
    """`path` relative to `base` when it is inside it, else None."""
    try:
        rel = os.path.relpath(path, base)
    except ValueError:  # another drive (Windows)
        return None
    if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
        return None
    return rel


def show_path(path, cwd=None):
    """A record path for text others read (the PR body, a recorded summary): never
    absolute, so no local folder (a home folder, say) leaks. Relative to the main
    checkout root when it is inside it; else relative to the git common dir, written
    `<git dir>/...` (a submodule or a separate git dir); else only its name.
    Terminal output and errors give the real path instead."""
    real = os.path.realpath(path)
    rel = _rel_inside(real, os.path.realpath(main_root(cwd)))
    if rel is not None:
        return rel
    rel = _rel_inside(real, git_common_dir(cwd))
    if rel is not None:
        return GIT_DIR_LABEL if rel == os.curdir else os.path.join(GIT_DIR_LABEL, rel)
    return os.path.basename(real)


def write_error(path, exc, cwd=None):
    return RecordError("could not write %s (%s): %s" % (path, exc, write_fix(path, cwd)))


# --- commands ----------------------------------------------------------------

def slugify(text):
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:40].strip("-")
    if not slug:
        raise RecordError("slug %r has no letters or digits; pass a short name such as `add-login`" % text)
    return slug


def new_run(slug, cwd=None, now=None, harness=None):
    """Create a run folder in `harness`'s record folder and return its id.

    The folder is chosen here, once (RC2.1); the id is never one that exists in
    either record folder."""
    if harness is None:
        raise RecordError("say which harness the run is for, so its record goes in that harness's record folder; %s"
                          % HARNESS_FIX)
    now = time.time() if now is None else now
    base = runs_dir(harness, cwd)
    others = [d for d in runs_dirs(cwd) if d != base]
    name = slugify(slug)
    for _ in range(100):
        run_id = "%s-%s-%s" % (time.strftime("%Y%m%d", time.localtime(now)), name, secrets.token_hex(2))
        if any(os.path.exists(os.path.join(d, run_id)) for d in others):
            continue
        path = os.path.join(base, run_id)
        try:
            os.makedirs(base, exist_ok=True)
            os.mkdir(path)
        except FileExistsError:
            continue
        except OSError as exc:
            raise write_error(path, exc, cwd)
        if any(os.path.exists(os.path.join(d, run_id)) for d in others):  # made meanwhile in the other folder
            os.rmdir(path)
            continue
        try:
            with open(os.path.join(path, "start"), "w", encoding="utf-8") as fh:
                fh.write("%.3f\n" % now)
        except OSError as exc:
            raise write_error(path, exc, cwd)
        return run_id
    raise RecordError("could not allocate a unique run id; retry `temper_record.py new`")


def where_run(run_id, cwd=None):
    """Where a run's files are (RC2.1): every path a skill hands on comes from here."""
    path = run_dir(run_id, cwd)
    folder = run_folder(path)
    harness = "claude-code" if os.path.realpath(folder) == os.path.realpath(record_folder("claude-code", cwd)) else "codex"
    return {"run": run_id, "harness": harness, "folder": folder, "record": path,
            "briefs": record_entry(folder, "briefs", run_id),
            "findings": os.path.join(path, "findings.jsonl"),
            "pr_body": record_entry(folder, "pr", "%s.md" % run_id)}


def runs_info(cwd=None, stopped=False, branch=None):
    """Every run in either record folder, oldest id first: id, record folder, whether it
    stopped (its live log is still there) and its branch (from its state, when it has one)."""
    out = []
    for rid, path in list_runs(cwd).items():
        live = os.path.exists(os.path.join(path, "live.jsonl"))
        if stopped and not live:
            continue
        b = None
        try:
            with open(os.path.join(path, "state.json"), encoding="utf-8") as fh:
                b = json.load(fh).get("branch")
        except (OSError, ValueError, AttributeError):
            b = None
        if branch is not None and b != branch:
            continue
        out.append({"run": rid, "record": path, "stopped": live, "branch": b if isinstance(b, str) else None})
    return out


def _rmtree(path):
    """Remove `path`; a symlink is removed, never followed."""
    if os.path.lexists(path):
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.unlink(path)


def _real_dir(path):
    return os.path.isdir(path) and not os.path.islink(path)


def _real_file(path):
    return os.path.isfile(path) and not os.path.islink(path)


def _start_bytes(run_path):
    """The raw `start` file of a run folder, or None (missing, unreadable, or a symlink)."""
    start = os.path.join(run_path, "start")
    if not _real_file(start):
        return None
    try:
        with open(start, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _move_parts(run_id, cwd=None):
    """(source, destination, temporary name, hidden name the source is deleted under,
    is a directory) for each piece of a run that moves: runs/<id>/ first, then
    briefs/<id>/ and pr/<id>.md."""
    old, new = record_folder("codex", cwd), record_folder("claude-code", cwd)
    out = []
    for entry, name, is_dir in (("runs", run_id, True), ("briefs", run_id, True), ("pr", run_id + ".md", False)):
        out.append((record_entry(old, entry, name), record_entry(new, entry, name),
                    record_entry(new, entry, "." + name + MOVING + "tmp"),
                    record_entry(old, entry, "." + name + MOVING + "old"), is_dir))
    return out


def _delete_old(path, hidden):
    """Rename `path` to its hidden name, then delete it: a delete that is interrupted
    leaves only the hidden name (never a run), which the next move removes."""
    _rmtree(hidden)
    os.rename(path, hidden)
    _rmtree(hidden)


def _copy_into_place(src, dst, tmp, is_dir):
    """Copy `src` beside `dst` under the temporary name, then rename it into place.
    A symlink at `dst` or `tmp` is removed, never followed; links inside a copied
    folder are copied as links."""
    _rmtree(tmp)
    parent = os.path.dirname(dst)
    os.makedirs(parent, exist_ok=True)
    if is_dir:
        shutil.copytree(src, tmp, symlinks=True)
    else:
        shutil.copy2(src, tmp, follow_symlinks=False)
    if os.path.lexists(dst):
        _rmtree(dst)
    os.rename(tmp, dst)
    _fsync_dir(parent)


def move_run(run_id, cwd=None):
    """Move a run recorded under <root>/.temper/ into Claude Code's record folder
    (RC2.1), before a stopped run is resumed on Claude Code: its runs/<id>/ folder,
    its briefs/<id>/ folder and its pr/<id>.md file.

    Each piece is copied beside its new place under a temporary name (never read as
    a run), and renamed into place; the briefs and PR body go first and the run
    folder last, so once the run folder is in place everything is. Only then are
    the old ones deleted, each renamed to a hidden name first (never read as a run),
    so an interrupted delete never leaves half a run. A source that is a symlink or
    the wrong kind is never followed: the move refuses. Run again, it finishes or redoes an interrupted move: when
    the id is in both folders, the git-dir copy is the run and the leftover goes,
    but only once the git-dir copy is shown to be the same run (a real folder,
    not a symlink, with the same `start` file)."""
    _check_id(run_id)
    parts = _move_parts(run_id, cwd)
    src, dst, tmp, gone, _ = parts[0]
    extras = parts[1:]
    base = os.path.dirname(dst)
    step, moved, leftover = tmp, False, False
    for s, d, t, g, is_dir in extras:
        # A source temper did not make (a symlink, or the wrong kind) is never followed.
        if os.path.lexists(s) and not (_real_dir(s) if is_dir else _real_file(s)):
            raise RecordError(
                "%s is not what temper made there (a symlink, or the wrong kind of file), so the run %s was not "
                "moved and nothing was deleted; remove %s, then run `temper_record.py move %s` again from the "
                "main checkout" % (s, run_id, s, run_id))
    try:
        if os.path.lexists(dst):
            # The run is in the git dir already: finish what an interrupted move left.
            if not _real_dir(dst):
                raise RecordError(
                    "%s is not a run folder temper made (it is a symlink or a file), so the run %s in %s was not "
                    "moved and nothing was deleted; remove %s, then run `temper_record.py move %s` again from the "
                    "main checkout" % (dst, run_id, src, dst, run_id))
            if _real_dir(src) and (_start_bytes(src) is None or _start_bytes(src) != _start_bytes(dst)):
                raise RecordError(
                    "run %s is in both %s and %s, but their `start` files differ, so they may not be the same run; "
                    "nothing was moved or deleted. Keep the folder that holds the run (compare their live.jsonl), "
                    "move the other out of the record folders, then run `temper_record.py move %s` again from the "
                    "main checkout" % (run_id, dst, src, run_id))
            for s, d, t, g, is_dir in extras:
                if os.path.lexists(s) and os.path.lexists(d) and not (_real_dir(d) if is_dir else _real_file(d)):
                    raise RecordError(
                        "%s is not what temper made there (a symlink, or the wrong kind of file), so %s was not "
                        "moved and nothing was deleted; remove %s, then run `temper_record.py move %s` again from "
                        "the main checkout" % (d, s, d, run_id))
        else:
            if not _real_dir(src):
                _rmtree(tmp)
                raise RecordError(no_run_message(run_id, cwd))
            # The briefs and PR body first: a copy replaces any partial one left in the git dir,
            # and the originals stay until the run folder is in place.
            for s, d, t, g, is_dir in extras:
                if os.path.lexists(s):
                    step = t
                    _copy_into_place(s, d, t, is_dir)
            step = tmp
            _rmtree(tmp)
            os.makedirs(base, exist_ok=True)
            shutil.copytree(src, tmp, symlinks=True)
            step = dst
            os.rename(tmp, dst)
            _fsync_dir(base)
            moved = True
        # The git-dir copy is the run: what is left in .temper goes, each piece renamed to
        # its hidden name first, so a delete that is interrupted never leaves half a run.
        step = tmp
        _rmtree(tmp)
        for s, d, t, g, is_dir in extras:
            step = t
            _rmtree(t)
            step = g
            _rmtree(g)
            if os.path.lexists(s):
                if not os.path.lexists(d):  # the run folder moved before this piece did
                    _copy_into_place(s, d, t, is_dir)
                step = s
                _delete_old(s, g)
        step = gone
        _rmtree(gone)
        if _real_dir(src):
            step = src
            leftover = not moved
            _delete_old(src, gone)
    except OSError as exc:
        now = run_dir(run_id, cwd) if find_run(run_id, cwd) else src
        fix = write_fix(step, cwd)
        raise RecordError("could not move run %s into %s (%s); nothing is lost, the run is in %s. %s; then run "
                          "`temper_record.py move %s` again from the main checkout, before entering the run checkout"
                          % (run_id, base, exc, now, fix[0].upper() + fix[1:], run_id))
    return {"run": run_id, "record": dst, "moved": moved, "removed_leftover": leftover}


def _elapsed(path, now=None):
    start = read_start(path)
    if start is None:
        raise RecordError("run folder %s has no readable 'start' file; create runs with `temper_record.py new <slug>`" % path)
    return round(max(0.0, (time.time() if now is None else now) - start), 3)


def _lock(fd):
    """Take the exclusive lock on fd (best effort on Windows); returns a token for _unlock."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return "flock"
    if msvcrt is not None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            return "msvcrt"
        except OSError:
            pass
    return None


def _unlock(fd, token):
    if token == "msvcrt":
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass


def _same_file(fd, path):
    try:
        a, b = os.fstat(fd), os.stat(path)
    except OSError:
        return False
    return (a.st_ino, a.st_dev) == (b.st_ino, b.st_dev)


def _closed_error(run_id):
    return RecordError(
        "run %s is closed (it has a compact record, run.jsonl); nothing was written. "
        "Start a new run with `temper_record.py new <slug>`, or read this one with `temper_record.py show %s`"
        % (run_id, run_id))


AMEND_EVENTS = ("plan.amend", "spec.change")
NULL_BLOB = "0" * 40  # the amended file did not exist when it was recorded


# Where a run's checkout can be (RC2.1): Claude Code makes it with EnterWorktree
# under .claude/worktrees/; Codex, and runs from before that change, under
# .temper/worktrees/. A lookup tries both, in this order.
CHECKOUT_DIRS = ((".claude", "worktrees"), (".temper", "worktrees"))


def run_checkouts(root, run_id):
    """The places a run's checkout can be, in lookup order (RC2.1)."""
    return [os.path.join(root, *parts, run_id) for parts in CHECKOUT_DIRS]


def amended_blob(run_id, rel_path, cwd=None):
    """The git blob sha of an amended file as it is now, so the tamper scan
    exempts only this version of it (RV8). Looked up in the run's checkout
    when there is one (run_checkouts: <root>/.claude/worktrees/<run id>, then
    <root>/.temper/worktrees/<run id>), else in cwd's checkout. NULL_BLOB when
    the file does not exist; None when git cannot say."""
    if os.path.isabs(rel_path) or ".." in rel_path.replace("\\", "/").split("/"):
        return None
    cwd = os.path.abspath(cwd or os.getcwd())
    checkouts = run_checkouts(main_root(cwd), run_id)
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    if top.returncode == 0 and top.stdout.strip():
        checkouts.append(top.stdout.strip())
    for checkout in checkouts:
        if not os.path.isdir(checkout):
            continue
        full = os.path.join(checkout, rel_path)
        if not os.path.isfile(full):
            return NULL_BLOB
        proc = subprocess.run(["git", "hash-object", "--", rel_path], cwd=checkout, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
        sha = proc.stdout.strip()
        return sha if proc.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", sha) else None
    return None


def append_event(run_id, event, cwd=None, now=None):
    """Validate and append one event; returns the event as written.

    `v` defaults to the current schema version and `t` to seconds since the
    run started when the caller leaves them out. A plan.amend or spec.change
    with a path gets `blob`, the amended file's git blob sha (amended_blob),
    always computed here: any `blob` the caller passes is replaced. When it
    cannot be computed, `blob` is NULL_BLOB, which exempts no existing file.
    """
    path = run_dir(run_id, cwd)
    if not isinstance(event, dict):
        raise RecordError("event must be a JSON object; pass {\"ev\": ..., \"t\": ...}")
    event = dict(event)
    event.setdefault("v", SCHEMA_VERSION)
    if event.get("ev") in AMEND_EVENTS:
        # The blob is always computed here; a caller-supplied one is ignored, so an
        # amendment can never exempt a version of the file other than the one on disk.
        event.pop("blob", None)
        if isinstance(event.get("path"), str):
            event["blob"] = amended_blob(run_id, event["path"], cwd) or NULL_BLOB
    if "t" not in event:
        event["t"] = _elapsed(path, now)
    errors = validate_event(event)
    if errors:
        raise RecordError("invalid event, nothing written:\n  " + "\n  ".join(errors))
    try:
        line = json.dumps(event, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except ValueError as exc:
        raise RecordError("invalid event, nothing written:\n  event: %s; use finite numbers only" % exc)
    data = (line + "\n").encode("utf-8")
    out = os.path.join(path, "run.jsonl")
    live = os.path.join(path, "live.jsonl")
    if os.path.exists(out):
        raise _closed_error(run_id)
    try:
        fd = os.open(live, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    except OSError as exc:
        raise write_error(live, exc, cwd)
    token = None
    try:
        token = _lock(fd)
        # compact holds this same lock while it reads, writes and unlinks the
        # live log: after we get the lock, re-check that the run is still open.
        if os.path.exists(out):
            if os.fstat(fd).st_size == 0 and _same_file(fd, live):
                os.unlink(live)  # a stray empty log we just created
            raise _closed_error(run_id)
        if not _same_file(fd, live):  # compact unlinked it while we waited
            raise _closed_error(run_id)
        view = memoryview(data)
        try:
            while view:  # a single write normally; loop only on a short write
                view = view[os.write(fd, view):]
        except OSError as exc:
            raise write_error(live, exc, cwd)
    finally:
        _unlock(fd, token)
        os.close(fd)
    return event


# --- compact record (RC5), show, export (RC6) ---------------------------------
#
# Compact lines are JSON objects discriminated by "k":
#   run  header: run facts and totals        t    one per task (0 = run level)
#   f    one per finding per verdict         e    one per question, playback,
#   gate, stop, alert, ruling, plan.amend, spec.change, defer, blocker,
#   escalate, redirect.                     tl   the timeline: every completion
# Defaults are omitted; times are seconds from run start. Nothing from the live
# log is trusted for size: strings are clipped, lists are capped, and the whole
# record but the timeline is held under MAX_COMPACT_BYTES (lowest-priority lines
# are dropped and counted in the header's "dropped"); the timeline has its own
# cap, TIMELINE_CAP completions.

MAX_COMPACT_BYTES = 15000
TRUNC_RESERVE = 300
STR_MAX = 100
PATH_MAX = 160
KEY_MAX = 40
CAP_SPECS = 5
CAP_MODELS = 8
CAP_ATTEMPTS = 10
CAP_COMMITS = 50
CAP_TAMPER = 3
CAP_TAMPER_PATHS = 2
EVENT_KINDS = ("question", "playback", "gate", "stop", "alert", "ruling", "plan.amend",
               "spec.change", "defer", "blocker", "escalate", "redirect")
PATH_KEYS = ("specs", "path", "paths", "loc", "src")
SUMMARY_KEY = "sum"
# live-log field -> compact key, for the one-line event records
EVENT_FIELDS = {
    "phase": "phase", "recommended": "rec", "answer": "ans", "matched": "match", "wait": "wait",
    "assumptions": "assumed", "corrected": "corrected", "which": "which", "outcome": "out",
    "condition": "cond", "kind": "kind", "ruling": "ruling", "summary": SUMMARY_KEY,
    "path": "path", "issue": "issue", "from": "from", "to": "to", "reason": "reason",
    "classification": "class",
}


def _clip(value, limit=STR_MAX):
    value = re.sub(r"[\r\n]+", " ", value)
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _clean(value, limit=STR_MAX):
    """A bounded, JSON-safe copy of a scalar; None when it is not a scalar."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value, 2) if math.isfinite(value) else None
    if isinstance(value, str):
        return _clip(value, limit)
    return None


def _num(value):
    """A non-negative finite number, rounded to 2 places, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    value = round(value, 2)
    return int(value) if value == int(value) else value


def _put(dest, key, value, limit=STR_MAX):
    value = _clean(value, limit)
    if value is not None:
        dest[key] = value


def _parse_jsonl(lines):
    out, bad = [], 0
    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(obj, dict):
            out.append(obj)
        else:
            bad += 1
    return out, bad


def _read_jsonl(path):
    """Parse a JSONL file; returns (objects, number of unreadable lines)."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        return _parse_jsonl(fh.read().splitlines())


def _read_record(path):
    """Like _read_jsonl, but warns on stderr about unreadable lines."""
    objs, bad = _read_jsonl(path)
    if bad:
        sys.stderr.write("temper_record: warning: %d unreadable line(s) skipped in %s; the file is damaged, "
                         "restore it from a backup or recompact from a live.jsonl if you still have one\n" % (bad, path))
    return objs, bad


def _dumps(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


# The timeline line (RC5.4): {"k":"tl","start":<UTC ISO 8601>,"c":[entry, ...]}, with
# "cut":<n> when the cap dropped n completions from the middle. Each entry is a list:
#   [t, code]                         most completions
#   [t, "d", role, task, duration]    a dispatch (task 0 = run level; duration left
#                                     off when the harness reported none)
#   [t, "d", "second-family", task, duration, "nr"]
#                                     a second-family reviewer recorded "not run" that
#                                     started and then failed (RV10); one that never
#                                     started (no duration, or 0 in older records) is
#                                     not a completion and is left out
#   [t, "gs"|"g"|"s", wait]           a spec gate, another gate, a stop (wait left
#                                     off when none was recorded)
# It is built from every completion in the live log, in log order, and is outside
# the size budget: it is never shed and never counted against MAX_COMPACT_BYTES.
TIMELINE_CODES = {
    "run.start": "rs", "dispatch": "d", "acceptance": "a", "tamper": "tp", "commit": "c",
    "finish": "f", "gate": "g", "stop": "s", "resume": "r", "run.end": "re",
}
SPEC_GATE_CODE = "gs"  # a gate with which "spec": the audit's approval point (RC8.2)
TIMELINE_NAMES = {"rs": "run.start", "d": "dispatch", "a": "acceptance", "tp": "tamper", "c": "commit",
                  "f": "finish", "g": "gate", "gs": "gate spec", "s": "stop", "r": "resume", "re": "run.end"}
TIMELINE_CAP = 2000  # completions kept: the first and last TIMELINE_CAP // 2 past this
TIMELINE_KIND = "tl"
NOT_RUN_MARK = "nr"  # the timeline's mark on a not-run second-family dispatch
SECOND_FAMILY = "second-family"


def is_not_run(role, outcome):
    """Whether a dispatch is a second-family reviewer recorded "not run" (RV10)."""
    return role == SECOND_FAMILY and isinstance(outcome, str) and outcome.startswith("not run")


def _utc_iso(start):
    """The run's start (epoch seconds) as UTC ISO 8601, or None."""
    n = _num(start) if start is not None else None
    if n is None or n < 0:
        return None
    try:
        return datetime.datetime.fromtimestamp(n, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def read_start(path):
    """The epoch seconds in a run folder's `start` file, or None when it can't be read."""
    try:
        with open(os.path.join(path, "start"), encoding="utf-8") as fh:
            value = float(fh.read().strip())
    except (OSError, ValueError):
        return None
    return value if math.isfinite(value) else None


def timeline_line(events, start=None):
    """The timeline line (RC5.4) from parsed live-log events."""
    entries = []
    for ev in events:
        name = ev.get("ev")
        code = TIMELINE_CODES.get(name)
        t = _num(ev.get("t"))
        if code is None or t is None or t < 0:
            continue
        if name == "dispatch":
            task = ev.get("task")
            task = task if isinstance(task, int) and not isinstance(task, bool) and task >= 1 else 0
            role = _clean(ev.get("role"), 40)
            entry = [t, code, role if isinstance(role, str) else "?", task]
            d = _num(ev.get("duration"))
            if is_not_run(ev.get("role"), ev.get("outcome")):
                if d is None or d <= 0:
                    continue  # never started: not a completion (RC5.4)
                entry += [d, NOT_RUN_MARK]
            elif d is not None and d >= 0:
                entry.append(d)
        elif name in ("gate", "stop"):
            if name == "gate" and ev.get("which") == "spec":
                code = SPEC_GATE_CODE
            entry = [t, code]
            w = _num(ev.get("wait"))
            if w is not None and w >= 0:
                entry.append(w)
        else:
            entry = [t, code]
        entries.append(entry)
    line = {"k": TIMELINE_KIND}
    iso = _utc_iso(start)
    if iso:
        line["start"] = iso
    if len(entries) > TIMELINE_CAP:
        half = TIMELINE_CAP // 2
        line["cut"] = len(entries) - TIMELINE_CAP
        entries = entries[:half] + entries[-half:]
    line["c"] = entries
    return line


def _record_bytes(lines):
    """Bytes the record counts against MAX_COMPACT_BYTES: every line but the timeline."""
    return sum(len(_dumps(l).encode("utf-8")) + 1 for l in lines if l.get("k") != TIMELINE_KIND)


def compact_events(events, run_id, skipped=0, start=None):
    """Turn live-log events into compact lines (a list of dicts), within budget.

    `start` is the run's start in epoch seconds (the run folder's `start` file),
    written to the timeline line as a UTC timestamp."""
    events = [e for e in events if isinstance(e, dict) and isinstance(e.get("ev"), str)]
    header = {"k": "run", "v": SCHEMA_VERSION, "run": _clip(str(run_id), 80)}
    if skipped:
        header["skipped"] = skipped
    tasks = {}
    findings, others = [], []
    totals = {"tin": 0, "tout": 0, "dispatches": 0}
    counts = {}
    last_t = 0
    rounds = {}

    def task_of(ev):
        t = ev.get("task")
        return t if isinstance(t, int) and not isinstance(t, bool) and t >= 1 else 0

    def get_task(n):
        return tasks.setdefault(n, {"k": "t", "task": n, "_a": [], "_c": [], "_tm": [], "acc": 0, "env": 0})

    for ev in events:
        name = ev["ev"]
        counts[name] = counts.get(name, 0) + 1
        t = _num(ev.get("t"))
        if t is not None:
            last_t = max(last_t, t)
        if name == "run.start":
            for src, dst in (("gear", "gear"), ("class", "cls"), ("harness", "harness"),
                             ("harness_version", "hv"), ("base", "base"), ("preflight", "pre")):
                _put(header, dst, ev.get(src))
            if isinstance(ev.get("source"), str):
                header["src"] = _clip(ev["source"], PATH_MAX)
            specs = ev.get("specs")
            if isinstance(specs, list):
                header["specs"] = [_clip(x, PATH_MAX) for x in specs[:CAP_SPECS] if isinstance(x, str)]
                if len(specs) > CAP_SPECS:
                    header["specs_n"] = len(specs)
            models = ev.get("models")
            if isinstance(models, dict):
                header["models"] = {_clip(str(k), KEY_MAX): _clip(v, 60)
                                    for k, v in list(models.items())[:CAP_MODELS] if isinstance(v, str)}
                if len(models) > CAP_MODELS:
                    header["models_n"] = len(models)
        elif name == "run.end":
            for src, dst in (("outcome", "out"), ("pr", "pr"), ("merge_base", "mb"), ("tokens", "tok"),
                             ("stops", "stops"), ("rulings", "rulings"), ("deferrals", "deferrals")):
                _put(header, dst, ev.get(src))
            for src in ("wall", "machine"):
                n = _num(ev.get(src))
                if n is not None:
                    header[src] = n
        elif name == "gapfinder":
            n = ev.get("findings")
            if isinstance(n, int) and not isinstance(n, bool) and n >= 0:
                header["gap_findings"] = header.get("gap_findings", 0) + n
        elif name == "grill":
            n = ev.get("questions")
            if isinstance(n, int) and not isinstance(n, bool) and n >= 0:
                header["grill_q"] = header.get("grill_q", 0) + n
        elif name == "plan":
            _put(header, "plan_tasks", ev.get("tasks"))
        elif name == "dispatch":
            row = get_task(task_of(ev))
            a = {}
            _put(a, "r", ev.get("role"))
            for src, dst in (("duration", "d"), ("tokens_in", "i"), ("tokens_out", "o")):
                n = _num(ev.get(src))
                if n is not None:
                    a[dst] = n
            if ev.get("resumed") is True:
                a["x"] = 1
            _put(a, "y", ev.get("outcome"))
            n = _num(ev.get("attempt"))
            if n is not None:
                a["n"] = n
            for src, dst in (("tier", "tier"), ("model", "m"), ("effort", "eff")):
                v = _clean(ev.get(src), 60)
                if isinstance(v, str):
                    if dst not in row:
                        row[dst] = v
                    elif row[dst] != v:
                        a["tr" if dst == "tier" else dst] = v
            row["_a"].append(a)
            if ev.get("role") == "reviewer" and ev.get("outcome") == VERDICT_RETRY:
                row["vretry"] = row.get("vretry", 0) + 1  # a reviewer resumed after an invalid verdict (RV2.5)
            totals["dispatches"] += 1
            totals["tin"] += _num(ev.get("tokens_in")) or 0
            totals["tout"] += _num(ev.get("tokens_out")) or 0
        elif name == "acceptance":
            row = get_task(task_of(ev))
            if isinstance(ev.get("exit"), int) and ev["exit"] != 0:
                row["acc"] += 1
            if ev.get("env_failure") is True:
                row["env"] += 1
        elif name == "tamper":
            row = get_task(task_of(ev))
            tm = {}
            _put(tm, "kind", ev.get("kind"))
            paths = ev.get("paths")
            if isinstance(paths, list) and paths:
                tm["paths"] = [_clip(p, PATH_MAX) for p in paths[:CAP_TAMPER_PATHS] if isinstance(p, str)]
                tm["n"] = len(paths)
            row["_tm"].append(tm)
        elif name == "commit":
            row = get_task(task_of(ev))
            if isinstance(ev.get("sha"), str):
                row["_c"].append(_clip(ev["sha"], 40))
        elif name == "finish":
            if task_of(ev):
                get_task(task_of(ev))["fin"] = True  # RC5: whether the task finished
        elif name == "resume":
            key = "resumes_" + str(ev.get("mode"))[:5]
            header[key] = header.get(key, 0) + 1
        elif name == "verdict":
            tn = task_of(ev)
            rounds[tn] = rounds.get(tn, 0) + 1
            fl = ev.get("findings")
            for f in (fl if isinstance(fl, list) else []):
                if not isinstance(f, dict):
                    continue
                line = {"k": "f", "task": tn, "round": rounds[tn]}
                if t is not None:
                    line["t"] = t
                _put(line, "id", f.get("id"))
                if isinstance(f.get("location"), str):
                    line["loc"] = _clip(f["location"], PATH_MAX)
                if f.get("evidence_ok") is False:
                    line["ok"] = False
                for src, dst in (("where", "where"), ("effect", "effect"), ("severity", "sev"),
                                 ("outcome", "out"), ("summary", SUMMARY_KEY)):
                    _put(line, dst, f.get(src))
                findings.append(line)
        if name in EVENT_KINDS:
            line = {"k": "e", "ev": name}
            if t is not None:
                line["t"] = t
            if task_of(ev):
                line["task"] = task_of(ev)
            for src, dst in EVENT_FIELDS.items():
                if src in ev:
                    limit = PATH_MAX if dst == "path" else STR_MAX
                    if dst in ("wait",):
                        n = _num(ev[src])
                        if n is not None:
                            line[dst] = n
                    else:
                        _put(line, dst, ev[src], limit)
            others.append(line)

    for name, key in (("grill", "grills"), ("explain", "explains"), ("gapfinder", "gapfinders")):
        if counts.get(name):
            header[key] = counts[name]
    header.setdefault("out", "unfinished")
    if "wall" not in header:
        header["wall"] = last_t
    header.update(totals)
    header["tasks"] = len([n for n in tasks if n])
    header["findings"] = len(findings)
    header["events"] = len(others)
    header["n_events"] = len(events)

    task_lines = []
    for n in sorted(tasks):
        row = tasks[n]
        attempts = row.pop("_a")
        commits = row.pop("_c")
        tamper = row.pop("_tm")
        if attempts:
            row["a"] = attempts[:CAP_ATTEMPTS]
            if len(attempts) > CAP_ATTEMPTS:
                row["a_n"] = len(attempts)
                # not-run laps are counted over every attempt, before the cap trims them,
                # so the audit can leave all of them out of the lap count (RC8.2)
                nr = len([a for a in attempts if is_not_run(a.get("r"), a.get("y"))])
                if nr:
                    row["nr_n"] = nr
        if row.get("acc"):
            row["retry"] = row["acc"]
        row.pop("acc", None)
        if not row.get("env"):
            row.pop("env", None)
        if commits:
            row["commits"] = commits[:CAP_COMMITS]
            if len(commits) > CAP_COMMITS:
                row["c_n"] = len(commits)
        if tamper:
            row["tamper"] = tamper[:CAP_TAMPER]
        task_lines.append(row)

    lines = _fit_budget(header, task_lines, findings, others)
    # RC5 order: header, tasks, findings, the timeline, then one-line events.
    at = len(lines) - len([l for l in lines if l.get("k") == "e"])
    lines.insert(at, timeline_line(events, start))
    return lines


PROTECTED = ("ruling", "alert", "defer", "stop", "blocker")  # blockers: a later run on the PR lists them again
LOW_SEV = ("low", "minor", "info", "nit", "trivial", "note")
HIGH_SEV = ("critical", "high", "blocker", "major", "severe")


def _sev_rank(line):
    sev = str(line.get("sev", "")).lower()
    return 0 if sev in LOW_SEV else 2 if sev in HIGH_SEV else 1


def _fit_budget(header, task_lines, findings, others):
    """Hold the record under MAX_COMPACT_BYTES. Task rows, rulings, alerts,
    deferrals, stops and blockers are kept as long as anything else can be shed; shed
    order: finding summaries, then low-severity findings, then other events;
    only if that is not enough are protected events, then task rows, cut from
    the end. Everything shed is counted in header["dropped"]."""
    def sz(l):
        return len(_dumps(l).encode("utf-8")) + 1

    findings = [dict(f) for f in findings]
    shed = {}
    limit = MAX_COMPACT_BYTES - TRUNC_RESERVE
    total = [sz(header) + sum(map(sz, task_lines)) + sum(map(sz, findings)) + sum(map(sz, others))]

    if total[0] > limit:
        n = 0
        for f in findings:
            before = sz(f)
            if f.pop(SUMMARY_KEY, None) is not None:
                n += 1
                total[0] += sz(f) - before
        if n:
            shed["finding_summaries"] = n
    # lowest severity first, and later findings before earlier ones
    keep = [True] * len(findings)
    for i in sorted(range(len(findings)), key=lambda i: (_sev_rank(findings[i]), -i)):
        if total[0] <= limit:
            break
        keep[i] = False
        total[0] -= sz(findings[i])
        shed["findings"] = shed.get("findings", 0) + 1
    findings = [f for f, k in zip(findings, keep) if k]
    others = list(others)
    for kind, is_group in (("events", lambda l: l["ev"] not in PROTECTED),
                           ("protected_events", lambda l: True)):
        i = len(others) - 1
        while total[0] > limit and i >= 0:
            if is_group(others[i]):
                total[0] -= sz(others[i])
                del others[i]
                shed[kind] = shed.get(kind, 0) + 1
            i -= 1
    task_lines = list(task_lines)
    while total[0] > limit and task_lines:
        total[0] -= sz(task_lines.pop())
        shed["tasks"] = shed.get("tasks", 0) + 1
    if shed:
        header["dropped"] = shed
    return [header] + task_lines + findings + others


def _fsync_dir(path):
    try:
        dfd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def _write_atomic(path, text):
    """Write text to path through a unique temp file in the same directory."""
    d = os.path.dirname(path)
    base = os.path.basename(path)
    for stale in os.listdir(d):  # leftovers from a crashed earlier write
        if stale.startswith("." + base + ".") and stale.endswith(".tmp"):
            try:
                os.unlink(os.path.join(d, stale))
            except OSError:
                pass
    fd, tmp = tempfile.mkstemp(prefix="." + base + ".", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(d)


def compact_run(run_id, cwd=None):
    """Write run.jsonl from live.jsonl, verify it, and only then delete live.jsonl.

    The exclusive lock `append` uses is held from the read to the unlink, so no
    event can slip in between; afterwards the run is closed to `append`.
    """
    path = run_dir(run_id, cwd)
    live = os.path.join(path, "live.jsonl")
    out = os.path.join(path, "run.jsonl")
    already = RecordError("run %s is already compacted (no live.jsonl); read it with `temper_record.py show %s`" % (run_id, run_id))
    try:
        fd = os.open(live, os.O_RDWR)
    except FileNotFoundError:
        if os.path.exists(out):
            raise already
        raise RecordError("run %s has no live.jsonl to compact; append events first with `temper_record.py append`" % run_id)
    token = None
    try:
        token = _lock(fd)
        if not _same_file(fd, live):
            raise already
        if os.path.exists(out):
            raise RecordError(
                "run %s has both run.jsonl and live.jsonl; compacting would overwrite the record. Inspect both "
                "(`temper_record.py show %s`, `cat %s`), then delete the stray live.jsonl or run.jsonl yourself and rerun"
                % (run_id, run_id, live))
        os.lseek(fd, 0, os.SEEK_SET)
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        events, bad = _parse_jsonl(b"".join(chunks).decode("utf-8", errors="replace").splitlines())
        lines = compact_events(events, run_id, skipped=bad, start=read_start(path))
        text = "".join(_dumps(l) + "\n" for l in lines)
        if _record_bytes(lines) > MAX_COMPACT_BYTES:  # the timeline is outside the budget (RC5.4)
            raise RecordError("compact record for %s exceeds %d bytes; report this as a temper bug (live.jsonl kept)" % (run_id, MAX_COMPACT_BYTES))
        try:
            _write_atomic(out, text)
            check, _ = _read_jsonl(out)
            if len(check) != len(lines):
                raise OSError("written record does not read back")
        except OSError as exc:
            raise RecordError("could not write %s (%s); live.jsonl was kept. Free disk space if it is full; %s. "
                              "Then rerun `temper_record.py compact %s`" % (out, exc, write_fix(out, cwd), run_id))
        if os.name == "nt":  # Windows cannot unlink a file that is open
            _unlock(fd, token)
            os.close(fd)
            fd = None
        try:
            os.unlink(live)
        except OSError as exc:
            raise RecordError("run.jsonl was written but live.jsonl could not be deleted (%s); close any program using it "
                              "and delete %s yourself (the record is complete)" % (exc, live))
        _fsync_dir(path)
    finally:
        if fd is not None:
            _unlock(fd, token)
            os.close(fd)
    return out


# --- show ---------------------------------------------------------------------

def _secs(v):
    return "%ss" % v if v is not None else "?"


def render_lines(lines):
    """Expand compact lines into readable text lines."""
    out = []
    for l in lines:
        k = l.get("k")
        if k == "run":
            head = "Run %s: outcome=%s" % (l.get("run"), l.get("out", "?"))
            for key, label in (("gear", "gear"), ("cls", "class"), ("harness", "harness"), ("hv", "harness version"),
                               ("pr", "PR"), ("mb", "merge-base"), ("wall", "wall seconds"),
                               ("machine", "machine seconds")):
                if key in l:
                    head += ", %s=%s" % (label, l[key])
            out.append(head)
            out.append("  totals: tasks=%s dispatches=%s tokens_in=%s tokens_out=%s findings=%s events=%s"
                       % (l.get("tasks", 0), l.get("dispatches", 0), l.get("tin", 0), l.get("tout", 0),
                          l.get("findings", 0), l.get("events", 0)))
            for key in ("merged", "src", "base", "specs", "models", "pre", "skipped", "dropped",
                        "gap_findings", "grills", "grill_q", "explains"):
                if key in l:
                    out.append("  %s: %s" % (key, l[key] if not isinstance(l[key], (list, dict)) else _dumps(l[key])))
        elif k == "t":
            n = l.get("task")
            head = "Task %s" % n if n else "Run-level work"
            for key, label in (("tier", "tier"), ("m", "model"), ("eff", "effort")):
                if key in l:
                    head += " %s=%s" % (label, l[key])
            if l.get("retry"):
                head += " acceptance_retries=%s" % l["retry"]
            if l.get("vretry"):
                head += " verdict_retries=%s" % l["vretry"]
            if l.get("env"):
                head += " env_failures=%s" % l["env"]
            if l.get("fin"):
                head += " finished"
            out.append(head)
            for i, a in enumerate(l.get("a", []), 1):
                row = "  attempt %s: role=%s duration=%s" % (a.get("n", i), a.get("r", "?"), _secs(a.get("d")))
                if "i" in a or "o" in a:
                    row += " tokens_in=%s tokens_out=%s" % (a.get("i", "?"), a.get("o", "?"))
                if a.get("x"):
                    row += " resumed"
                row += " outcome=%s" % a.get("y", "?")
                out.append(row)
            if l.get("a_n"):
                out.append("  (%s attempts in all, first %s shown)" % (l["a_n"], len(l.get("a", []))))
            for tm in l.get("tamper", []):
                out.append("  tamper: %s %s" % (tm.get("kind", "?"), " ".join(tm.get("paths", []))))
            if l.get("commits"):
                out.append("  commits: %s" % " ".join(l["commits"]))
        elif k == "f":
            row = "  finding %s task=%s round=%s" % (l.get("id", "?"), l.get("task", 0), l.get("round", 1))
            for key in ("loc", "where", "effect", "sev", "out"):
                if key in l:
                    row += " %s=%s" % (key, l[key])
            if l.get("ok") is False:
                row += " evidence=unverified"
            if SUMMARY_KEY in l:
                row += " :: %s" % l[SUMMARY_KEY]
            out.append(row)
        elif k == TIMELINE_KIND:
            out.extend(_render_timeline(l))
        elif k == "e":
            row = "  %s t=%s" % (l.get("ev"), l.get("t", "?"))
            if l.get("task"):
                row += " task=%s" % l["task"]
            for key, v in l.items():
                if key not in ("k", "ev", "t", "task"):
                    row += " %s=%s" % (key, v)
            out.append(row)
    return out


def _render_timeline(l):
    """The timeline line as text: the UTC start, then one line per completion."""
    entries = l.get("c") if isinstance(l.get("c"), list) else []
    cut = l.get("cut")
    out = ["Timeline: start %s UTC, %d completion(s)%s" % (
        l.get("start", "not recorded"), len(entries),
        ", %s more cut from the middle" % cut if cut else "")]
    for i, e in enumerate(entries):
        if cut and i == len(entries) // 2:
            out.append("  ... %s completion(s) cut ..." % cut)
        if not isinstance(e, list) or len(e) < 2:
            out.append("  ?")
            continue
        code = e[1]
        row = "  t=%s %s" % (_secs(e[0]), TIMELINE_NAMES.get(code, code))
        if code == "d":
            row += " role=%s" % (e[2] if len(e) > 2 else "?")
            if len(e) > 3 and e[3]:
                row += " task=%s" % e[3]
            row += " duration=%s" % (_secs(e[4]) if len(e) > 4 else "not recorded")
            if len(e) > 5 and e[5] == NOT_RUN_MARK:
                row += " not run"
        elif code in ("g", "gs", "s") and len(e) > 2:
            row += " wait=%s" % _secs(e[2])
        out.append(row)
    return out


def _load_target(target, cwd=None):
    """Compact lines for a run id (run.jsonl, else compacted in memory from live.jsonl) or a file path."""
    if os.path.isfile(target):
        return _read_record(target)[0]
    path = run_dir(target, cwd)
    out = os.path.join(path, "run.jsonl")
    live = os.path.join(path, "live.jsonl")
    if os.path.exists(out):
        return _read_record(out)[0]
    if os.path.exists(live):
        events, bad = _read_jsonl(live)
        return compact_events(events, target, skipped=bad, start=read_start(path))
    raise RecordError("run %s has no run.jsonl or live.jsonl in %s; check the id with `temper_record.py list`, or pass a record file path" % (target, path))


def show_run(target, cwd=None):
    return "\n".join(render_lines(_load_target(target, cwd))) + "\n"


# --- export -------------------------------------------------------------------

# --strip-summaries is an allowlist: per line kind, only the keys named in
# KEEP_RULES survive, each through a rule; unknown keys, and any value that
# fails its rule, become "x". Nothing from the original text passes through by
# default, so a future field is stripped until it is listed here.
HASH_VALUE_KEYS = ("src", "base")  # hashed whole, with either strip flag
TIERS = ("trivial", "standard", "complex")
EFFORTS = ("low", "medium", "high", "xhigh", "max")  # as temper_models.py
HARNESSES = ("claude", "claude-code", "codex")
OUTCOMES_RUN = ("pr-open", "merged", "stopped", "blocked", "failed", "abandoned", "unfinished", "complete")
OUTCOMES_ATTEMPT = ("ok", "fail", "failed", "pass", "passed", "blocked", "stopped", "timeout", "stall", "error",
                    "escalated", "cancelled", "invalid-verdict")
VERDICT_RETRY = "invalid-verdict"  # dispatch outcome: a reviewer resumed after an invalid verdict
ROLES = ("builder", "reviewer", "gap-finder", "gapfinder", "planner", "orchestrator", "fixer", "second-family")
DISPOSITIONS = ("fix", "fix-ruling", "advisory", "alert", "defer", "fork", "stop", "resolved", "unverified")
MODEL_RE = re.compile(r"^(?:sonnet|opus|haiku|fable|gpt-\d+(?:\.\d+)*-[a-z]+|claude-[a-z0-9.-]{1,40})$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
VERSION_RE = re.compile(r"^[0-9][0-9.]{0,20}$")
SALT_RE = re.compile(r"^[0-9a-f]{16}$")
EVENT_NAMES = EVENT_KINDS
GATE_WHICH = ("spec", "plan", "pr", "design")
# The gate outcomes the skill records. Unused on purpose: not kept by --strip-summaries: an existing export test
# (test_strip_summaries_scrubs_short_free_form_fields) requires "approved" to be scrubbed.
GATE_OUTCOMES = ("approved", "redirected", "opened", "unfinished")
FINDING_WHERE = ("branch", "plan-area", "outside")
EFFECTS = ("behaviour", "test-quality", "style", "rule")
SEVERITIES = ("high", "medium", "low")
ALERT_KINDS = ("issue", "staged", "human_action", "reviewer", "preflight")
# "spec-change" is the skill's form (FL9.2); "spec change" stays readable in records written before
# `temper_run.py hold` was removed.
REDIRECT_CLASSES = ("clarification", "spec-change", "spec change", "stop")
ATTEMPT_PREFIXES = ("not run", "ran")  # second-family outcomes: "not run: <reason>", "ran: <n> finding(s)"


def _enum(*values):
    return lambda v, h, paths: v if not isinstance(v, (dict, list)) and v in values and \
        (not isinstance(v, bool)) else "x"


def _attempt_outcome(v, h, paths):
    """An attempt outcome: a known value, or a second-family outcome reduced to its prefix."""
    if isinstance(v, str) and not isinstance(v, bool):
        if v in OUTCOMES_ATTEMPT:
            return v
        for p in ATTEMPT_PREFIXES:
            if v == p or v.startswith(p + ":"):
                return p
    return "x"


def _count(v, h, paths):
    if isinstance(v, bool):
        return v
    return v if isinstance(v, (int, float)) and math.isfinite(v) else "x"


def _flag(v, h, paths):
    return v if isinstance(v, bool) else "x"


def _sha(v, h, paths):
    return v if isinstance(v, str) and SHA_RE.fullmatch(v) else "x"


def _model(v, h, paths):
    return v if isinstance(v, str) and MODEL_RE.fullmatch(v) else "x"


def _version(v, h, paths):
    return v if isinstance(v, str) and VERSION_RE.fullmatch(v) else "x"


def _hashed(v, h, paths):  # always hashed
    return _hash_path(v, h) if isinstance(v, str) else "x"


def _path(v, h, paths):  # hashed only when --strip-paths asked for it
    if isinstance(v, list):
        return [_path(x, h, paths) for x in v]
    if not isinstance(v, str):
        return "x"
    return _hash_path(v, h) if paths else v


def _merged(v, h, paths):
    return v if isinstance(v, str) and (v in ("unknown", "none") or SHA_RE.fullmatch(v)) else "x"


def _runid(v, h, paths):
    if isinstance(v, str) and RUN_ID_RE.fullmatch(v):
        date, rest = v.split("-", 1)
        slug, tail = rest.rsplit("-", 1)
        return "%s-%s-%s" % (date, h(slug)[2:], tail)
    return "x"


def _list_of(rule):
    return lambda v, h, paths: [rule(x, h, paths) for x in v] if isinstance(v, list) else "x"


def _dict_of(**rules):
    """A nested object: only the keys in `rules` survive."""
    return lambda v, h, paths: _apply(v, rules, h, paths) if isinstance(v, dict) else "x"


def _models(v, h, paths):
    if not isinstance(v, dict):
        return "x"
    return {(k if k in TIERS else "x"): _model(x, h, paths) for k, x in v.items()}


def _counts(v, h, paths):
    if not isinstance(v, dict):
        return "x"
    return {(k if k in ("finding_summaries", "findings", "events", "protected_events", "tasks") else "x"):
            _count(x, h, paths) for k, x in v.items()}


def _apply(obj, rules, h, paths):
    out = {}
    for key, val in obj.items():
        if key in rules:
            kept = rules[key](val, h, paths)
            if kept is not DROP:
                out[key] = kept
        else:
            out["x"] = "x"
    return out


DROP = object()
_drop = lambda v, h, paths: DROP  # noqa: E731  free text removed outright

KEEP_RULES = {
    "run": {
        "k": _enum("run"), "v": _count, "run": _runid, "gear": _enum(1, 2, 3), "cls": _enum("feature", "bug", "follow-up", "spike"),
        "harness": _enum(*HARNESSES), "hv": _version, "base": _hashed, "src": _hashed,
        "specs": _list_of(_path), "specs_n": _count, "models": _models, "models_n": _count, "pre": _drop,
        "skipped": _count, "plan_tasks": _count, "gap_findings": _count, "grill_q": _count,
        "resumes_warm": _count, "resumes_cold": _count, "grills": _count, "explains": _count, "gapfinders": _count,
        "out": _enum(*OUTCOMES_RUN), "pr": _count, "mb": _sha, "tok": _count, "stops": _count, "rulings": _count,
        "deferrals": _count, "wall": _count, "machine": _count, "tin": _count, "tout": _count,
        "dispatches": _count, "tasks": _count, "findings": _count, "events": _count, "n_events": _count,
        "dropped": _counts, "merged": _merged,
    },
    "t": {
        "k": _enum("t"), "task": _count, "tier": _enum(*TIERS), "m": _model, "eff": _enum(*EFFORTS),
        "a": _list_of(_dict_of(r=_enum(*ROLES), d=_count, i=_count, o=_count, x=_count, y=_attempt_outcome,
                               n=_count, tr=_enum(*TIERS), m=_model, eff=_enum(*EFFORTS))),
        "a_n": _count, "nr_n": _count, "retry": _count, "vretry": _count, "env": _count, "commits": _list_of(_sha), "c_n": _count,
        "tamper": _list_of(_dict_of(kind=_enum(), paths=_list_of(_path), n=_count)),
        "fin": _flag,
    },
    "f": {
        "k": _enum("f"), "task": _count, "round": _count, "t": _count, "id": _enum(), "loc": _path, "ok": _flag,
        "where": _enum(*FINDING_WHERE), "effect": _enum(*EFFECTS), "sev": _enum(*SEVERITIES),
        "out": _enum(*DISPOSITIONS), "sum": _drop,
    },
    "e": {
        "k": _enum("e"), "ev": _enum(*EVENT_NAMES), "t": _count, "task": _count, "match": _flag, "wait": _count,
        # `out` stays on the finding allowlist (DISPOSITIONS), not GATE_OUTCOMES: an existing export test
        # (test_strip_summaries_scrubs_short_free_form_fields) requires a gate's "approved" to be scrubbed.
        "assumed": _count, "corrected": _count, "which": _enum(*GATE_WHICH), "out": _enum(*DISPOSITIONS),
        "kind": _enum(*ALERT_KINDS), "class": _enum(*REDIRECT_CLASSES), "path": _path, "issue": _count,
        "phase": _drop, "rec": _drop, "ans": _drop, "cond": _drop, "reason": _drop, "from": _drop, "to": _drop,
        "ruling": _drop, "sum": _drop,
    },
}


def _hasher(salt):
    def h(value):
        return "h:" + hashlib.sha256((salt + "\0" + value).encode("utf-8")).hexdigest()[:12]
    return h


def _hash_path(value, h):
    m = re.fullmatch(r"(.*?)((?::\d+)(?:-\d+)?)?", value, flags=re.S)
    return h(m.group(1)) + (m.group(2) or "")


def _hash_any(value, h):
    if isinstance(value, str):
        return _hash_path(value, h)
    if isinstance(value, list):
        return [_hash_any(v, h) for v in value]
    return value


def _strip_timeline(line):
    """The timeline under either strip option (RC6.4): times, codes, roles, task
    numbers, durations and the not-run mark only. The start timestamp goes (the run id carries
    the date); anything else becomes "x"."""
    num = lambda v: _count(v, None, False)  # noqa: E731
    out = {"k": TIMELINE_KIND}
    if "cut" in line:
        out["cut"] = num(line["cut"])
    entries = []
    for e in line.get("c") if isinstance(line.get("c"), list) else []:
        if not isinstance(e, list) or len(e) < 2:
            entries.append("x")
            continue
        code = e[1] if e[1] in TIMELINE_NAMES else "x"
        kept = [num(e[0]), code]
        if code == "d":
            kept += [e[2] if e[2:3] and e[2] in ROLES else "x"] + [num(v) for v in e[3:5]]
            if len(e) > 5 and e[5] == NOT_RUN_MARK and len(kept) == 5:
                kept.append(NOT_RUN_MARK)
        elif code in ("g", "gs", "s"):
            kept += [num(v) for v in e[2:3]]
        entries.append(kept)
    out["c"] = entries
    return out


def strip_line(line, h, strip_summaries=False, strip_paths=False):
    """A copy of one compact line with free text and/or paths removed. `h` is
    the salted hash function of one export.

    With strip_summaries the line goes through the KEEP_RULES allowlist (and
    paths are hashed only if strip_paths). With only strip_paths, paths are
    hashed and the slug, base and source are anonymised; the rest is kept."""
    if isinstance(line, dict) and line.get("k") == TIMELINE_KIND and (strip_summaries or strip_paths):
        return _strip_timeline(line)
    if strip_summaries:
        rules = KEEP_RULES.get(line.get("k") if isinstance(line, dict) else None)
        if rules is None:
            return {"k": "x"}
        return _apply(line, rules, h, strip_paths)
    line = json.loads(json.dumps(line))  # deep copy

    def walk(node):
        if isinstance(node, dict):
            for key in list(node):
                val = node[key]
                if strip_paths and key in PATH_KEYS and key != "src":
                    node[key] = _hash_any(val, h)
                elif strip_paths and key in HASH_VALUE_KEYS and isinstance(val, str):
                    node[key] = h(val)
                else:
                    walk(val)
        elif isinstance(node, list):
            for item in node:
                walk(item)
    if strip_paths:
        walk(line)
        if line.get("k") == "run" and isinstance(line.get("run"), str) and RUN_ID_RE.fullmatch(line["run"]):
            line["run"] = _runid(line["run"], h, True)
    return line


def _since_key(value):
    digits = re.sub(r"[^0-9]", "", value or "")
    if len(digits) != 8:
        raise RecordError("--since %r is not a date; use YYYYMMDD or YYYY-MM-DD" % value)
    try:
        datetime.datetime.strptime(digits, "%Y%m%d")
    except ValueError:
        raise RecordError("--since %r is not a real date; use YYYYMMDD or YYYY-MM-DD" % value)
    return digits


def gh_merge_commit(pr, cwd=None):
    """Read-only: the merge commit of PR number `pr` via `gh`; None if the PR is
    not merged. Raises RecordError when gh cannot answer."""
    try:
        proc = subprocess.run(
            ["gh", "pr", "view", str(pr), "--json", "mergeCommit", "-q", ".mergeCommit.oid // \"\""],
            cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RecordError("gh is not available (%s)" % exc)
    if proc.returncode != 0:
        raise RecordError("gh could not read PR %s (%s)" % (pr, proc.stderr.strip()[:120]))
    sha = proc.stdout.strip()
    return sha if re.fullmatch(r"[0-9a-f]{7,40}", sha) else None


GH_FIX = "install gh and run `gh auth login`, then export again from the project folder"


def export_prepare(run_ids=(), since=None, strip_summaries=False, strip_paths=False,
                   out=None, cwd=None, now=None, resolver=gh_merge_commit, use_gh=True):
    """Build the bundle in memory. Returns a dict with the preview text, the
    bundle text and the output path. Nothing is written or sent."""
    skipped_runs = []
    if run_ids:
        chosen = list(run_ids)
        where = {}
        for rid in chosen:
            where[rid] = run_dir(rid, cwd)
            if not os.path.exists(os.path.join(where[rid], "run.jsonl")):
                raise RecordError("run %s has no run.jsonl; write it with `temper_record.py compact %s` first" % (rid, rid))
    else:
        where = list_runs(cwd)
        found = list(where)
        if since:
            key = _since_key(since)
            found = [d for d in found if d[:8] >= key]
        chosen = [d for d in found if os.path.exists(os.path.join(where[d], "run.jsonl"))]
        skipped_runs = [d for d in found if d not in chosen]
        if not chosen:
            raise RecordError("no compacted runs to export; run `temper_record.py compact <run id>` first, or pass run ids")
    anon = strip_summaries or strip_paths
    salt = secrets.token_hex(8)
    h = _hasher(salt)
    root = main_root(cwd)
    lines, per_run, fields, bad_total, notes = [], [], set(), 0, []
    unknown = 0
    for rid in chosen:
        recs, bad = _read_record(os.path.join(where[rid], "run.jsonl"))
        bad_total += bad
        if recs and recs[0].get("k") == "run" and isinstance(recs[0].get("pr"), int):
            merged = "unknown"
            if use_gh:
                try:
                    sha = resolver(recs[0]["pr"], root)
                    merged = sha if sha else "none"
                except (RecordError, OSError):
                    merged = "unknown"
            if merged == "unknown":
                unknown += 1
            recs[0] = dict(recs[0], merged=merged)
        recs = [strip_line(r, h, strip_summaries, strip_paths) for r in recs]
        for r in recs:
            fields.update(r.keys())
        per_run.append((rid, len(recs)))
        lines.extend(recs)
    if unknown:
        notes.append("merged is unknown for %d run(s): %s" % (unknown, GH_FIX if use_gh else "gh lookup skipped (--no-gh); rerun without it"))
    bundle_head = {"k": "bundle", "v": SCHEMA_VERSION, "runs": len(chosen),
                   "strip_summaries": bool(strip_summaries), "strip_paths": bool(strip_paths)}
    if anon:
        bundle_head["salt"] = salt  # per-export: hashes agree within this bundle only
    if bad_total:
        bundle_head["skipped"] = bad_total
    if notes:
        bundle_head["notes"] = notes
    lines.insert(0, bundle_head)
    text = "".join(_dumps(l) + "\n" for l in lines)
    if out is None:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(time.time() if now is None else now))
        out = os.path.join(root, ".temper", "exports", "temper-export-%s.jsonl" % stamp)
    out = os.path.abspath(os.path.join(cwd or os.getcwd(), out))
    preview = ["Bundle contents (%d runs, %d lines, %d bytes):" % (len(chosen), len(lines), len(text.encode("utf-8")))]
    preview += ["  %s: %d lines" % (rid, n) for rid, n in per_run]
    preview.append("Fields: %s" % ", ".join(sorted(fields)))
    preview.append("Options: strip summaries=%s, strip paths=%s" % ("yes" if strip_summaries else "no", "yes" if strip_paths else "no"))
    if skipped_runs:
        preview.append("Not included (no run.jsonl yet): %s" % ", ".join(skipped_runs))
    for n in notes:
        preview.append("Note: " + n)
    if anon:
        preview.append("Still identifying after stripping: PR numbers, merge shas, commit shas and issue numbers; "
                       "with --strip-summaries only counts, flags, shas and known values are kept, everything else becomes x. "
                       "Hashes stop one bundle being linked to another, but common paths and names can still be guessed from them.")
    preview.append("Sample lines:")
    preview += ["  " + _dumps(l)[:200] for l in lines[:3]]
    preview.append("Will write: %s" % out)
    return {"preview": "\n".join(preview) + "\n", "text": text, "out": out}


def export_write(prepared):
    """Write the prepared bundle; O_EXCL means an existing file is never overwritten."""
    out, text = prepared["out"], prepared["text"]
    try:
        os.makedirs(os.path.dirname(out), exist_ok=True)
        fd = os.open(out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        raise RecordError("%s already exists; choose another file with --out <file>" % out)
    except OSError as exc:
        raise RecordError("could not write %s (%s); choose a writable file with --out <file>" % (out, exc))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
    except OSError as exc:
        try:
            os.unlink(out)  # never leave a half-written bundle
        except OSError:
            pass
        raise RecordError("could not write %s (%s); free disk space or choose another file with --out <file>" % (out, exc))
    _fsync_dir(os.path.dirname(out))
    return out


def export_runs(*args, dry_run=False, **kw):
    """Prepare and (unless dry_run) write a bundle. Returns (preview text, path or None).
    Nothing is uploaded or sent; the user sends the file."""
    prepared = export_prepare(*args, **kw)
    if dry_run:
        return prepared["preview"] + "Dry run: nothing written.\n", None
    out = export_write(prepared)
    return prepared["preview"] + "Wrote %s (local file only; nothing was sent: send it yourself if you want to share it).\n" % out, out


def main(argv=None, stdin=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    usage = ("usage: temper_record.py new <slug> --harness claude-code|codex | append <run id> <event-json | -> | "
             "compact <run id> | show <run id | file> | where <run id> | list [--stopped] [--branch <branch>] | "
             "move <run id> | export [run id ...] [--since <date>] [--strip-summaries] "
             "[--strip-paths] [--out <file>] [--dry-run] [--no-gh]")
    try:
        if argv and argv[0] == "new":
            slug, harness, rest = None, None, argv[1:]
            while rest:
                a = rest.pop(0)
                if a == "--harness":
                    if not rest:
                        raise RecordError("--harness needs a value; %s" % HARNESS_FIX)
                    harness = rest.pop(0)
                elif a.startswith("--harness="):
                    harness = a.split("=", 1)[1]
                elif a.startswith("-") or slug is not None:
                    raise RecordError("unexpected %r; usage: temper_record.py new <slug> --harness claude-code|codex" % a)
                else:
                    slug = a
            if slug is None:
                raise RecordError("new needs a slug; usage: temper_record.py new <slug> --harness claude-code|codex")
            if harness is None:
                raise RecordError("new needs the harness, which picks the run's record folder; %s" % HARNESS_FIX)
            if harness not in RECORD_HARNESSES:
                raise RecordError("unknown harness %r; %s" % (harness, HARNESS_FIX))
            print(new_run(slug, harness=harness))
            return 0
        if len(argv) == 2 and argv[0] == "where":
            print(json.dumps(where_run(argv[1]), indent=1, sort_keys=True))
            return 0
        if len(argv) == 2 and argv[0] == "move":
            print(json.dumps(move_run(argv[1]), indent=1, sort_keys=True))
            return 0
        if argv and argv[0] == "list":
            stopped, branch, rest = False, None, argv[1:]
            while rest:
                a = rest.pop(0)
                if a == "--stopped":
                    stopped = True
                elif a == "--branch" and rest:
                    branch = rest.pop(0)
                else:
                    raise RecordError("unexpected %r; usage: temper_record.py list [--stopped] [--branch <branch>]" % a)
            print(json.dumps(runs_info(stopped=stopped, branch=branch), indent=1, sort_keys=True))
            return 0
        if len(argv) == 3 and argv[0] == "append":
            raw = (stdin or sys.stdin).read() if argv[2] == "-" else argv[2]
            try:
                event = json.loads(raw)
            except ValueError as exc:
                raise RecordError("event is not valid JSON (%s); pass one JSON object such as '{\"ev\":\"blocker\",\"summary\":\"...\"}'" % exc)
            append_event(argv[1], event)
            return 0
        if len(argv) == 2 and argv[0] == "compact":
            print(compact_run(argv[1]))
            return 0
        if len(argv) == 2 and argv[0] == "show":
            sys.stdout.write(show_run(argv[1]))
            return 0
        if argv and argv[0] == "export":
            ids, opts, i = [], {}, 1
            while i < len(argv):
                a = argv[i]
                if a in ("--strip-summaries", "--strip-paths", "--dry-run", "--no-gh"):
                    opts[a] = True
                elif a in ("--since", "--out"):
                    if i + 1 >= len(argv):
                        raise RecordError("%s needs a value; see usage" % a)
                    i += 1
                    opts[a] = argv[i]
                elif a.startswith("-"):
                    raise RecordError("unknown option %s; see usage (`temper_record.py` with no arguments)" % a)
                else:
                    ids.append(a)
                i += 1
            if ids and "--since" in opts:
                raise RecordError("pass run ids or --since, not both")
            prepared = export_prepare(ids, since=opts.get("--since"), strip_summaries=bool(opts.get("--strip-summaries")),
                                      strip_paths=bool(opts.get("--strip-paths")), out=opts.get("--out"),
                                      use_gh=not opts.get("--no-gh"))
            sys.stdout.write(prepared["preview"])  # RC6.1: show before writing
            sys.stdout.flush()
            if opts.get("--dry-run"):
                sys.stdout.write("Dry run: nothing written.\n")
            else:
                out = export_write(prepared)
                sys.stdout.write("Wrote %s (local file only; nothing was sent: send it yourself if you want to share it).\n" % out)
            return 0
        sys.stderr.write(usage + "\n")
        return 2
    except RecordError as exc:
        sys.stderr.write("temper_record: %s\n" % exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
