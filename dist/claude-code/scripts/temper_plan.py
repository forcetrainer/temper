#!/usr/bin/env python3
"""temper_plan: plan parser and lint (build#BU1).

Python 3 standard library only. Every error names its fix.

CLI:
  temper_plan.py lint <plan> [--changed-sections a#b,c#d ...] [--base REF]
"""

import argparse
import os
import re
import subprocess
import sys

REQUIRED = ("goal", "spec", "files", "tests", "acceptance", "tier", "depends")
TIERS = ("trivial", "standard", "complex")
TASK_RE = re.compile(r"^##\s+Task\s+(\d+)\s*[:.\-]?\s*(.*)$")
FIELD_RE = re.compile(r"^-\s+\*\*(Goal|Spec|Files|Tests|Test changes|Acceptance|Tier|Depends|Subset):\*\*\s*(.*)$")
TC_LINE_RE = re.compile(r"^\s*(?:[-*]\s+)?(delete|rewrite)\s*:(.*)$", re.I)
SPEC_REF_RE = re.compile(r"\[([A-Za-z0-9_-]+#[A-Za-z0-9_.-]+)\]")
DECISIONS_RE = re.compile(r"^##\s+Decisions made while planning\s*$", re.I)
CHAIN_LINE_RE = re.compile(r"^-\s+\*\*Chain:\*\*\s*(\S.*)$")
DEPENDS_RE = re.compile(r"^(none|\d+(?:\s*[,\s]\s*\d+)*)\s*\.?$", re.I)

class PlanError(Exception):
    pass


def _task_template():
    return {"id": None, "title": "", "goal": "", "spec_refs": [], "files": [],
            "tests": "", "acceptance": [], "unfenced_acceptance": False,
            "tier": None, "tier_reason": "", "depends": [], "depends_raw": "",
            "missing": [], "bad_tier": None,
            "unclosed_fence": False, "depends_error": None,
            "test_changes": {"delete": [], "rewrite": []}, "test_changes_errors": [],
            "subset": ""}


def parse(plan_path):
    """Parse a plan file into a list of task dicts, in file order."""
    try:
        with open(plan_path, encoding="utf-8") as f:
            lines = f.read().split("\n")
    except OSError as e:
        raise PlanError("cannot read plan %r (%s); pass the path to a plan under docs/temper/plans/" % (plan_path, e))
    raw = []  # (task, {field: [lines]})
    cur = None
    field = None
    in_fence = False
    for line in lines:
        m = TASK_RE.match(line)
        if m:
            # a task header always starts a new task, even inside an unclosed fence
            if in_fence and cur is not None:
                cur[0]["unclosed_fence"] = True
            in_fence = False
            cur = (_task_template(), {})
            cur[0]["id"] = int(m.group(1))
            cur[0]["title"] = m.group(2).strip()
            raw.append(cur)
            field = None
            continue
        if not in_fence and (line.startswith("## ") or line.startswith("# ")):
            cur = None
            field = None
            continue
        if cur is None:
            continue
        if line.strip().startswith("```"):
            in_fence = not in_fence
        if not in_fence:
            fm = FIELD_RE.match(line)
            if fm:
                field = fm.group(1).lower()
                cur[1][field] = [fm.group(2)]
                continue
        if field is not None:
            cur[1].setdefault(field, []).append(line)
    if in_fence and cur is not None:
        cur[0]["unclosed_fence"] = True
    tasks = []
    for t, fields in raw:
        _fill(t, fields)
        tasks.append(t)
    return tasks


def _fill(t, fields):
    for name in REQUIRED:
        if name not in fields or not "".join(fields[name]).strip():
            t["missing"].append(name)
    text = {k: "\n".join(v).strip() for k, v in fields.items()}
    t["goal"] = text.get("goal", "")
    t["tests"] = text.get("tests", "")
    t["subset"] = " ".join(text.get("subset", "").split())
    _fill_test_changes(t, fields.get("test changes", []))
    t["spec_refs"] = SPEC_REF_RE.findall(text.get("spec", ""))
    t["files"] = [f.strip() for f in re.findall(r"`([^`]+)`", text.get("files", "")) if f.strip()]
    if "files" in fields and "files" not in t["missing"] and not t["files"]:
        t["missing"].append("files")
    # acceptance: commands from fenced blocks only
    acc = fields.get("acceptance", [])
    in_fence = False
    cmds = []
    other = False
    for line in acc:
        s = line.strip()
        if s.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            if s:
                cmds.append(s)
        elif s:
            other = True
    t["acceptance"] = cmds
    t["unfenced_acceptance"] = other
    if in_fence:
        t["unclosed_fence"] = True
    # tier
    tier = text.get("tier", "")
    m = re.match(r"\**\s*([A-Za-z]+)\s*(.*)$", tier, re.S)
    if m:
        word = m.group(1).lower()
        if word in TIERS:
            t["tier"] = word
        else:
            t["bad_tier"] = m.group(1)
        reason = m.group(2).strip()
        reason = re.sub(r"^[\s(:,;—–-]+", "", reason)
        reason = re.sub(r"[\s)]+$", "", reason)
        t["tier_reason"] = reason
    # depends
    dep = text.get("depends", "").split("\n", 1)[0]
    t["depends_raw"] = dep
    if dep.strip():
        core = dep.split("(", 1)[0].strip().strip("`*").strip()
        if not DEPENDS_RE.match(core):
            t["depends_error"] = dep.strip()
        elif core.lower().rstrip(". ") != "none":
            t["depends"] = [int(x) for x in re.findall(r"\d+", core)]


def _split_entries(rest):
    """Split the text after `delete:` or `rewrite:` into backticked entries.
    Returns (entries, error or None). Entries are separated by commas; a comma or
    `::` inside the backticks belongs to the entry (a JavaScript test title)."""
    entries = []
    i, n = 0, len(rest)
    while i < n:
        while i < n and rest[i].isspace():
            i += 1
        if i >= n:
            break
        if rest[i] != "`":
            return entries, "entry %r is not in backticks" % rest[i:].split(",", 1)[0].strip()
        j = rest.find("`", i + 1)
        if j < 0:
            return entries, "a backtick is never closed"
        entries.append(rest[i + 1:j])
        i = j + 1
        while i < n and rest[i].isspace():
            i += 1
        if i < n:
            if rest[i] != ",":
                return entries, "entries must be separated by commas (found %r)" % rest[i:i + 20]
            i += 1
    return entries, None


def _fill_test_changes(t, lines):
    for line in lines:
        m = TC_LINE_RE.match(line)
        if not m:
            continue
        kind = m.group(1).lower()
        entries, err = _split_entries(m.group(2))
        t["test_changes"][kind].extend(entries)
        if err:
            t["test_changes_errors"].append("%s: %s" % (kind, err))


def split_entry(entry):
    """(file, name) of a Test changes entry; name is None for a bare file."""
    if "::" in entry:
        f, name = entry.split("::", 1)
        return f, name
    return entry, None


def declared(task):
    """A task's Test changes as ordered 'delete: <entry>' / 'rewrite: <entry>' strings."""
    tc = task.get("test_changes") or {}
    return ["%s: %s" % (kind, e) for kind in ("delete", "rewrite") for e in tc.get(kind, [])]


def diff_declared(old_tasks, new_tasks):
    """What `new_tasks` declares that `old_tasks` did not (BU1.6).

    Returns {"tests": ["task N delete: <entry>", ...], "subset": [task ids]}:
    the Test changes entries not in the old plan, and the tasks whose **Subset:**
    line the new plan adds or changes."""
    old = {t["id"]: t for t in old_tasks}
    tests, subset = [], []
    for t in new_tasks:
        o = old.get(t["id"])
        had = set(declared(o)) if o else set()
        for e in declared(t):
            if e not in had:
                tests.append("task %d %s" % (t["id"], e))
        if t.get("subset") and (o is None or o.get("subset") != t["subset"]):
            subset.append(t["id"])
    return {"tests": tests, "subset": subset}


def has_test_changes(task):
    tc = task.get("test_changes") or {}
    return bool(tc.get("delete") or tc.get("rewrite"))


def _find_cycle(tasks):
    graph = {t["id"]: [d for d in t["depends"]] for t in tasks}
    state = {}
    def visit(n, path):
        state[n] = 1
        for d in graph.get(n, []):
            if d not in graph:
                continue
            if state.get(d) == 1:
                return path[path.index(d):] + [d] if d in path else [d, n, d]
            if state.get(d) is None:
                c = visit(d, path + [d])
                if c:
                    return c
        state[n] = 2
        return None
    for n in graph:
        if state.get(n) is None:
            c = visit(n, [n])
            if c:
                return c
    return None


def _claims(changed, ref):
    return changed == ref or changed.startswith(ref + ".")


def _chain_reason(plan_text):
    """True if the Decisions section has a '- **Chain:** <reason>' line."""
    in_sec = False
    for line in plan_text.split("\n"):
        if line.startswith("## "):
            in_sec = bool(DECISIONS_RE.match(line.rstrip()))
            continue
        if in_sec and CHAIN_LINE_RE.match(line.strip()):
            return True
    return False


def lint(tasks, plan_text="", changed_sections=None, test_command="", exists=None):
    """Return (errors, warnings) as lists of strings.

    test_command: the project's test command from temper.toml; a task whose
    Acceptance leaves it out and has no **Subset:** reason gets a warning (BU1.2).
    With none configured there is no such warning.
    exists: optional callable (file, name or None) -> bool saying whether a
    declared test file or test exists at the run's base; a miss is a warning
    (an earlier task may create it)."""
    errors, warnings = [], []
    if not tasks:
        errors.append("no tasks found; add sections headed '## Task <n>: <title>' (see docs/temper/plans/2026-12-10-temper-v1.md)")
        return errors, warnings
    ids = [t["id"] for t in tasks]
    seen = set()
    for i in ids:
        if i in seen:
            errors.append("Task %d: number used more than once; renumber one of them" % i)
        seen.add(i)
    for t in tasks:
        n = t["id"]
        for name in t["missing"]:
            errors.append("Task %d: missing field '%s'; add a '- **%s:**' line" % (n, name.capitalize(), name.capitalize()))
        if t["unclosed_fence"]:
            errors.append("Task %d: a ``` code fence is never closed; add the closing ``` line" % n)
        if "acceptance" not in t["missing"] and not t["acceptance"] and not t["unfenced_acceptance"]:
            errors.append("Task %d: Acceptance has no commands; put at least one command in the fenced block" % n)
        if "spec" not in t["missing"] and not t["spec_refs"]:
            errors.append("Task %d: Spec has no [spec#section] reference; name the sections it delivers, e.g. [build#BU1]" % n)
        if t["depends_error"]:
            errors.append("Task %d: Depends must be task numbers like '1, 2' or 'none' (got %r); fix the list" % (n, t["depends_error"]))
        if "acceptance" not in t["missing"] and t["unfenced_acceptance"]:
            errors.append("Task %d: Acceptance must be commands in a fenced code block, one per line; wrap them in ``` fences" % n)
        if "tier" not in t["missing"]:
            if t["bad_tier"]:
                errors.append("Task %d: unknown tier '%s'; use trivial, standard or complex" % (n, t["bad_tier"]))
            elif t["tier"] == "complex" and not t["tier_reason"]:
                errors.append("Task %d: complex tier needs a stated reason; write '- **Tier:** complex (<why>)'" % n)
        for err in t["test_changes_errors"]:
            errors.append("Task %d: Test changes %s; write each entry in backticks, separated by commas, "
                          "like - delete: `tests/a.py::test_x`, `tests/b.py`" % (n, err))
        for entry in t["test_changes"]["delete"] + t["test_changes"]["rewrite"]:
            if not entry.strip():
                errors.append("Task %d: Test changes has an empty entry; remove it or write `file::name`" % n)
        for entry in t["test_changes"]["rewrite"]:
            f, name = split_entry(entry)
            if name is None and entry.strip():
                errors.append("Task %d: Test changes rewrite: entry `%s` is a bare file; write `%s::<test name>` "
                              "(only delete: takes a bare file)" % (n, entry, entry))
        for entry in t["test_changes"]["delete"] + t["test_changes"]["rewrite"]:
            f, name = split_entry(entry)
            if name is not None and (not f.strip() or not name.strip()):
                errors.append("Task %d: Test changes entry `%s` needs both a file and a name; write `file::name`"
                              % (n, entry))
            elif exists is not None and entry.strip() and not exists(f, name):
                warnings.append("Task %d: Test changes entry `%s` does not exist at the run's base; "
                                "fix the entry, or ignore this if an earlier task creates it" % (n, entry))
        if test_command and "acceptance" not in t["missing"] and not t["subset"]:
            norm = " ".join(test_command.split())
            if not any(" ".join(c.split()) == norm for c in t["acceptance"]):
                warnings.append("Task %d: Acceptance leaves out the test command `%s` and has no **Subset:** line; "
                                "add the command, or add '- **Subset:** <why a subset is enough>'" % (n, test_command))
        for d in t["depends"]:
            if d not in seen and d not in ids:
                errors.append("Task %d: Depends names unknown task %d; fix the number or add the task" % (n, d))
            elif d == n:
                errors.append("Task %d: depends on itself; remove it from Depends" % n)
    cyc = _find_cycle(tasks)
    if cyc:
        errors.append("Depends has a cycle (%s); remove one dependency" % " -> ".join(str(c) for c in cyc))
    # pure chain
    if len(tasks) >= 2:
        chain = not tasks[0]["depends"] and all(
            tasks[i]["depends"] == [tasks[i - 1]["id"]] for i in range(1, len(tasks)))
        if chain and not _chain_reason(plan_text):
            warnings.append("every task depends on exactly the previous one, so nothing can run in parallel; "
                            "drop unneeded Depends, or state why with a line like 'Chain: <reason>'")
    if changed_sections:
        claimed = [r for t in tasks for r in t["spec_refs"]]
        for c in changed_sections:
            if not any(_claims(c, r) for r in claimed):
                errors.append("changed spec section [%s] is claimed by no task; add it to a task's Spec field" % c)
    return errors, warnings


# ---- checks against the run's base ------------------------------------------


def _git_show(repo, base, path):
    proc = subprocess.run(["git", "show", "%s:%s" % (base, path)], cwd=repo, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE)
    return proc.stdout.decode("utf-8", "replace") if proc.returncode == 0 else None


def base_exists(repo, base):
    """A callable (file, name) -> bool: does the test file (and test) exist at `base`?
    Names are checked as the tamper scan names them, in Python, JavaScript and Go
    files; in other files only the file is checked."""
    import temper_tamper
    cache = {}

    def exists(f, name):
        if f not in cache:
            cache[f] = _git_show(repo, base, f)
        text = cache[f]
        if text is None:
            return False
        if name is None or not f.endswith((".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go")):
            return True
        return name in temper_tamper.def_counts(text)
    return exists


def config_test_command(repo, base=None):
    """test_command from temper.toml at `base` (or the working tree); "" when there is none."""
    raw = _git_show(repo, base, "temper.toml") if base else None
    if raw is None and not base:
        try:
            with open(os.path.join(repo, "temper.toml"), encoding="utf-8") as fh:
                raw = fh.read()
        except OSError:
            raw = None
    if raw is None:
        return ""
    try:
        import tomllib
        value = tomllib.loads(raw).get("test_command", "")
    except (ImportError, ValueError):
        return ""
    return value if isinstance(value, str) else ""


# ---- CLI ------------------------------------------------------------------


def main(argv=None):
    ap = argparse.ArgumentParser(prog="temper_plan.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("lint")
    pl.add_argument("plan")
    pl.add_argument("--changed-sections", default="", help="comma-separated spec#section ids that must each be claimed by a task")
    pl.add_argument("--base", default="", help="the run's base commit: warn on declared tests missing there and read "
                    "test_command from temper.toml at it (default: temper.toml in the working tree)")
    args = ap.parse_args(argv)
    try:
        tasks = parse(args.plan)
        if args.cmd == "lint":
            with open(args.plan, encoding="utf-8") as f:
                text = f.read()
            changed = [c for c in re.split(r"[,\s]+", args.changed_sections) if c]
            repo = os.path.dirname(os.path.abspath(args.plan))
            top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=repo, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
            repo = top.stdout.strip() if top.returncode == 0 and top.stdout.strip() else repo
            exists = base_exists(repo, args.base) if args.base else None
            errors, warnings = lint(tasks, text, changed, config_test_command(repo, args.base or None), exists)
            for w in warnings:
                print("warning: " + w)
            for e in errors:
                print("error: " + e)
            if errors:
                return 1
            print("ok: %d tasks" % len(tasks))
            return 0
    except PlanError as e:
        print("error: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
