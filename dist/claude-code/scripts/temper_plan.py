#!/usr/bin/env python3
"""temper_plan: plan lint and lane scheduler (build#BU1, build#BU5).

Python 3 standard library only. Every error names its fix.

CLI:
  temper_plan.py lint <plan> [--changed-sections a#b,c#d ...]
  temper_plan.py next <plan> --landed 1,2 --running 3 --lanes 3 [--hotspot GLOB ...]
"""

import argparse
import fnmatch
import os
import re
import sys

REQUIRED = ("goal", "spec", "files", "tests", "acceptance", "tier", "depends")
TIERS = ("trivial", "standard", "complex")
TASK_RE = re.compile(r"^##\s+Task\s+(\d+)\s*[:.\-]?\s*(.*)$")
FIELD_RE = re.compile(r"^-\s+\*\*(Goal|Spec|Files|Tests|Acceptance|Tier|Depends):\*\*\s*(.*)$")
SPEC_REF_RE = re.compile(r"\[([A-Za-z0-9_-]+#[A-Za-z0-9_.-]+)\]")
DECISIONS_RE = re.compile(r"^##\s+Decisions made while planning\s*$", re.I)
CHAIN_LINE_RE = re.compile(r"^-\s+\*\*Chain:\*\*\s*(\S.*)$")
DEPENDS_RE = re.compile(r"^(none|\d+(?:\s*[,\s]\s*\d+)*)\s*\.?$", re.I)

DEFAULT_HOTSPOTS = (
    "package-lock.json", "**/package-lock.json", "yarn.lock", "**/yarn.lock",
    "pnpm-lock.yaml", "**/pnpm-lock.yaml", "Cargo.lock", "**/Cargo.lock",
    "poetry.lock", "**/poetry.lock", "uv.lock", "**/uv.lock",
    "Gemfile.lock", "**/Gemfile.lock", "go.sum", "**/go.sum",
    "composer.lock", "**/composer.lock", "*.lock",
    "migrations/**", "**/migrations/**",
    "dist/**", "**/generated/**", "*.generated.*", "**/*.generated.*",
)


class PlanError(Exception):
    pass


def _task_template():
    return {"id": None, "title": "", "goal": "", "spec_refs": [], "files": [],
            "tests": "", "acceptance": [], "unfenced_acceptance": False,
            "tier": None, "tier_reason": "", "depends": [], "depends_raw": "",
            "missing": [], "bad_tier": None,
            "unclosed_fence": False, "depends_error": None}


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


def lint(tasks, plan_text="", changed_sections=None):
    """Return (errors, warnings) as lists of strings."""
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


# ---- scheduling -----------------------------------------------------------

def _norm(p):
    p = p.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _has_glob(p):
    return bool(re.search(r"[*?\[]", p))


def _segs(p):
    parts = [x for x in p.split("/") if x]
    if p.endswith("/"):
        parts.append("**")  # 'src/' means everything under src
    return parts


def _seg_match(a, b):
    ga, gb = _has_glob(a), _has_glob(b)
    if ga and gb:
        return True  # conservative
    if ga:
        return fnmatch.fnmatchcase(b, a)
    if gb:
        return fnmatch.fnmatchcase(a, b)
    return a == b


def _seg_overlap(sa, sb):
    """Could some path match both segment lists? '**' spans any segments;
    a path that ends where the other has only '**' left matches (dist vs dist/**)."""
    if not sa or not sb:
        rest = sa or sb
        return all(x == "**" for x in rest)
    if sa[0] == "**":
        return _seg_overlap(sa[1:], sb) or _seg_overlap(sa, sb[1:])
    if sb[0] == "**":
        return _seg_overlap(sa, sb[1:]) or _seg_overlap(sa[1:], sb)
    if not _seg_match(sa[0], sb[0]):
        return False
    return _seg_overlap(sa[1:], sb[1:])


def paths_overlap(a, b):
    """Glob-aware overlap of two declared file patterns (segment-aware)."""
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return False
    if not _has_glob(a) and not _has_glob(b):
        da, db = a.rstrip("/") + "/", b.rstrip("/") + "/"
        return da.startswith(db) or db.startswith(da)  # directory contains file
    return _seg_overlap(_segs(a), _segs(b))


def _any_overlap(fa, fb):
    return any(paths_overlap(x, y) for x in fa for y in fb)


def _glob_segs(h, e):
    """Segment glob h (with '**') against literal path segments e."""
    if not h:
        return not e
    if h[0] == "**":
        return _glob_segs(h[1:], e) or (bool(e) and _glob_segs(h, e[1:]))
    return bool(e) and fnmatch.fnmatchcase(e[0], h[0]) and _glob_segs(h[1:], e[1:])


def _entry_touches(entry, hotspot):
    """Stricter than lane overlap: an entry touches a hotspot only if it names a
    path the hotspot matches, or the hotspot's literal segments lie under the
    entry. A '**' in the hotspot never stands in for the entry's unknown contents."""
    d = _segs(_norm(entry))
    while d and d[-1] == "**":
        d.pop()
    h = _segs(_norm(hotspot))
    if not d:
        return True  # the entry is the whole tree
    if not any(_has_glob(x) for x in d) and _glob_segs(h, d):
        return True
    if len(d) > len(h):
        return False
    for x, y in zip(d, h):
        if y == "**":
            return False
        if _has_glob(y):
            if x != y:
                return False
        elif not _seg_match(x, y):
            return False
    return True


def touches_hotspot(task, hotspots):
    return any(_entry_touches(f, h) for f in task["files"] for h in hotspots)


def schedule(tasks, landed, running, lanes, hotspots=()):
    """Return task ids that may start now, in plan order (build#BU5.2).

    A hotspot task starts only when nothing is running, and nothing else
    starts while it runs."""
    by_id = {t["id"]: t for t in tasks}
    landed, running = set(landed), set(running)
    for i in list(landed) + list(running):
        if i not in by_id:
            raise PlanError("unknown task %s in landed/running; use task numbers from the plan" % i)
    if lanes < 1:
        raise PlanError("lanes must be at least 1; pass --lanes 1 for serial")
    hs = list(DEFAULT_HOTSPOTS) + list(hotspots)
    if any(touches_hotspot(by_id[i], hs) for i in running):
        return []
    slots = lanes - len(running)
    if slots <= 0:
        return []
    if lanes == 1:
        for t in tasks:  # strictly ascending plan order: only the first unlanded task
            if t["id"] in landed:
                continue
            ok = not running and all(d in landed for d in t["depends"])
            return [t["id"]] if ok else []
        return []
    active = [by_id[i]["files"] for i in running]
    out = []
    for t in tasks:
        if slots <= 0:
            break
        if t["id"] in landed or t["id"] in running:
            continue
        if not all(d in landed for d in t["depends"]):
            continue
        if touches_hotspot(t, hs):
            if not running and not out:
                return [t["id"]]
            continue
        if any(_any_overlap(t["files"], f) for f in active):
            continue
        out.append(t["id"])
        active.append(t["files"])
        slots -= 1
    return out


# ---- CLI ------------------------------------------------------------------

def _ids(s):
    return [int(x) for x in re.split(r"[,\s]+", s.strip()) if x] if s else []


def main(argv=None):
    ap = argparse.ArgumentParser(prog="temper_plan.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("lint")
    pl.add_argument("plan")
    pl.add_argument("--changed-sections", default="", help="comma-separated spec#section ids that must each be claimed by a task")
    pn = sub.add_parser("next")
    pn.add_argument("plan")
    pn.add_argument("--landed", default="")
    pn.add_argument("--running", default="")
    pn.add_argument("--lanes", type=int, default=3)
    pn.add_argument("--hotspot", action="append", default=[])
    args = ap.parse_args(argv)
    try:
        tasks = parse(args.plan)
        if args.cmd == "lint":
            with open(args.plan, encoding="utf-8") as f:
                text = f.read()
            changed = [c for c in re.split(r"[,\s]+", args.changed_sections) if c]
            errors, warnings = lint(tasks, text, changed)
            for w in warnings:
                print("warning: " + w)
            for e in errors:
                print("error: " + e)
            if errors:
                return 1
            print("ok: %d tasks" % len(tasks))
            return 0
        for i in schedule(tasks, _ids(args.landed), _ids(args.running), args.lanes, args.hotspot):
            print(i)
        return 0
    except PlanError as e:
        print("error: %s" % e, file=sys.stderr)
        return 2
    except ValueError as e:
        print("error: %s; pass comma-separated task numbers like 1,2" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
