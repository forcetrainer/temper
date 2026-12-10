#!/usr/bin/env python3
"""temper run records: create runs and append validated events (records RC2-RC4).

Usage:
  temper_record.py new <slug>                   create a run, print its id
  temper_record.py append <run id> <event-json>  validate and append one event
                                                 (use - to read the JSON from stdin)

Records live at the main checkout root (resolved from `git rev-parse
--git-common-dir`), never inside a linked worktree:
  <root>/.temper/runs/<run id>/live.jsonl

Python 3 standard library only.
"""

import json
import math
import os
import re
import secrets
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

def main_root(cwd=None):
    """The main checkout root, even when cwd is inside a linked worktree."""
    cwd = os.path.abspath(cwd or os.getcwd())
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
    except OSError:
        raise RecordError("git is not installed or not on PATH; install git")
    if proc.returncode != 0:
        raise RecordError("%s is not inside a git repository; run from the project (git init if it has none)" % cwd)
    def git(*args):
        return subprocess.run(["git", *args], cwd=cwd, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)

    common = os.path.realpath(os.path.join(cwd, proc.stdout.strip()))
    gitdir = git("rev-parse", "--git-dir")
    top = git("rev-parse", "--show-toplevel")
    # In the main worktree (any layout: submodule, --separate-git-dir) the
    # git dir is the common dir, and the toplevel is the root.
    if gitdir.returncode == 0 and top.returncode == 0 and \
            os.path.realpath(os.path.join(cwd, gitdir.stdout.strip())) == common:
        return top.stdout.strip()
    # In a linked worktree: the usual layout is <root>/.git ...
    if os.path.basename(common) == ".git":
        return os.path.dirname(common)
    # ... otherwise (submodules etc.) the first `worktree list` entry is the main one.
    wl = git("worktree", "list", "--porcelain")
    first = wl.stdout.split("\n", 1)[0] if wl.returncode == 0 else ""
    if first.startswith("worktree "):
        return first[len("worktree "):]
    return os.path.dirname(common)


def runs_dir(cwd=None):
    return os.path.join(main_root(cwd), ".temper", "runs")


def run_dir(run_id, cwd=None):
    if not (isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id)):
        raise RecordError(
            "run id %r is not <yyyymmdd>-<slug>-<4 hex>; use the id printed by `temper_record.py new <slug>`" % run_id
        )
    return os.path.join(runs_dir(cwd), run_id)


def live_path(run_id, cwd=None):
    return os.path.join(run_dir(run_id, cwd), "live.jsonl")


# --- commands ----------------------------------------------------------------

def slugify(text):
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:40].strip("-")
    if not slug:
        raise RecordError("slug %r has no letters or digits; pass a short name such as `add-login`" % text)
    return slug


def new_run(slug, cwd=None, now=None):
    """Create a run folder and return its id."""
    now = time.time() if now is None else now
    base = runs_dir(cwd)
    for _ in range(100):
        run_id = "%s-%s-%s" % (time.strftime("%Y%m%d", time.localtime(now)), slugify(slug), secrets.token_hex(2))
        path = os.path.join(base, run_id)
        try:
            os.makedirs(path)
        except FileExistsError:
            continue
        with open(os.path.join(path, "start"), "w", encoding="utf-8") as fh:
            fh.write("%.3f\n" % now)
        return run_id
    raise RecordError("could not allocate a unique run id; retry `temper_record.py new`")


def _elapsed(path, now=None):
    try:
        with open(os.path.join(path, "start"), encoding="utf-8") as fh:
            start = float(fh.read().strip())
    except (OSError, ValueError):
        raise RecordError("run folder %s has no readable 'start' file; create runs with `temper_record.py new <slug>`" % path)
    return round(max(0.0, (time.time() if now is None else now) - start), 3)


def append_event(run_id, event, cwd=None, now=None):
    """Validate and append one event; returns the event as written.

    `v` defaults to the current schema version and `t` to seconds since the
    run started when the caller leaves them out.
    """
    path = run_dir(run_id, cwd)
    if not os.path.isdir(path):
        raise RecordError("no run %s under %s; create it with `temper_record.py new <slug>`" % (run_id, runs_dir(cwd)))
    if not isinstance(event, dict):
        raise RecordError("event must be a JSON object; pass {\"ev\": ..., \"t\": ...}")
    event = dict(event)
    event.setdefault("v", SCHEMA_VERSION)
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
    fd = os.open(os.path.join(path, "live.jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    locked = False
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        elif msvcrt is not None:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                locked = True
            except OSError:
                pass  # best effort: the single O_APPEND write is still used
        view = memoryview(data)
        while view:  # a single write normally; loop only on a short write
            view = view[os.write(fd, view):]
    finally:
        if locked:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)
    return event


def main(argv=None, stdin=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    usage = "usage: temper_record.py new <slug> | append <run id> <event-json | ->"
    try:
        if len(argv) == 2 and argv[0] == "new":
            print(new_run(argv[1]))
            return 0
        if len(argv) == 3 and argv[0] == "append":
            raw = (stdin or sys.stdin).read() if argv[2] == "-" else argv[2]
            try:
                event = json.loads(raw)
            except ValueError as exc:
                raise RecordError("event is not valid JSON (%s); pass one JSON object such as '{\"ev\":\"blocker\",\"summary\":\"...\"}'" % exc)
            append_event(argv[1], event)
            return 0
        sys.stderr.write(usage + "\n")
        return 2
    except RecordError as exc:
        sys.stderr.write("temper_record: %s\n" % exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
