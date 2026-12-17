#!/usr/bin/env python3
"""temper tamper scan: flag test tampering in a diff (review RV8, RV7).

Usage:
  temper_tamper.py scan --base REF [--head REF] [--approval SHA] [--run RUN_ID]
                        [--task N] [--record] [--docs-root DIR]

Flags, in the diff base..head: a deleted test (one flag: the changed lines of its
old body aren't flagged as well); a newly skipped or disabled test; an edited or removed assertion in an existing test; a loosened numeric
threshold; an edited acceptance command in a plan; and, with --approval, any
edit to spec text (<docs_root>/specs/, docs_root read from temper.toml at
the approval commit) since that commit. An edit to a path named by a recorded
`plan.amend` or `spec.change` event (read from --run's live.jsonl) is not a
flag; it is listed under "spec_changes", unless the file changed again after
the amendment (the event's `blob`, added by temper_record). Exit 0 when nothing is flagged, 1 when something is, 2 on a usage error.
Special-casing of test inputs in implementation code is not detected here.

Python 3 standard library only.
"""

import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

DEFAULT_DOCS_ROOT = "docs/temper"
SPEC_DIR = DEFAULT_DOCS_ROOT + "/specs/"  # the default; scan() reads docs_root from temper.toml
NULL_BLOB = "0" * 40  # an amendment recorded when its file did not exist
# Every diff is read with these, so user git config (diff.noprefix, color.ui=always,
# diff.srcPrefix/dstPrefix, diff.relative, diff.external) cannot blind the parser.
DIFF_SAFE = ("--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", "--no-relative")
GIT_SAFE_CONFIG = ("-c", "core.quotepath=off", "-c", "color.ui=never", "-c", "color.diff=never",
                   "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "-c", "diff.relative=false",
                   "-c", "diff.srcPrefix=a/", "-c", "diff.dstPrefix=b/")
def plan_re(docs_root=DEFAULT_DOCS_ROOT):
    """Plan files: <docs_root>/plans/*.md, from the same docs_root as the spec directory."""
    return re.compile("^" + re.escape(docs_root.strip("/") + "/plans/") + r".*\.md$")


PLAN_RE = plan_re()  # the default docs root; scan() derives its own from docs_root

TEST_PATH_RES = [
    re.compile(p) for p in (
        r"(^|/)(tests?|__tests__|spec|e2e|cypress|testing)/", r"(^|/)tests_[^/]*/",
        r"(^|/)test_[^/]*\.py$", r"(^|/)conftest\.py$", r"(^|/)tests\.py$",
        r"_test\.[A-Za-z0-9]+$", r"_spec\.[A-Za-z0-9]+$",
        r"\.(test|spec|cy)\.[A-Za-z0-9]+$", r"Tests\.cs$", r"Test\.java$",
    )
]
CONFIG_RE = re.compile(
    r"(^|/)((jest|vitest|vite|karma|playwright|cypress)\.config\.[A-Za-z0-9]+|pytest\.ini|setup\.cfg|"
    r"pyproject\.toml|tox\.ini|\.coveragerc|package\.json)$"
)
SKIP_RE = re.compile(
    r"@(unittest\.)?skip\w*\b|@pytest\.mark\.(skip\w*|xfail)\b|\bpytest\.(skip|xfail|importorskip)\(|"
    r"@(unittest\.)?expectedFailure\b|\bSkipTest\b|"
    r"\.skipTest\(|(?<![\w.])(xit|xdescribe|xtest|fit|fdescribe|ftest)\(|"
    r"\b(it|test|describe)(\.\w+)*\.(skip|todo|only|fixme|fails)\b|"
    r"\bt\.Skip(Now)?\(|#\[ignore\]|@Disabled\b|@Ignore\b"
)
ASSERT_RE = re.compile(
    r"\bassert\w*\b|\bexpect\s*\(|\.should\b|\bt\.(Error|Fatal)\w*\(|\bcheck\w*\(|\bverify\w*\(|"
    r"\.to(Be|Equal|Have|Match|Contain|Throw)\w*|\bpytest\.raises\b|\bself\.fail\("
)
TESTDEF_RE = re.compile(
    r"^\s*(async\s+)?def\s+test\w*|^\s*class\s+Test\w*|^\s*(x|f)?(it|test|describe)(\.\w+)*\s*\(|"
    r"\bfunc\s+Test\w+|@Test\b"
)
DATA_START_RE = re.compile(
    r"@pytest\.mark\.parametrize\s*\(|\.each\s*[(`]|"
    r"^\s*(export\s+)?((const|let|var)\s+)?[A-Z][A-Z0-9_]*\s*(:[^=]+)?=(?!=)|"
    r"^\s*(export\s+)?((const|let|var)\s+)?(?i:expected|want|wanted)\w*\s*(:[^=]+)?=(?!=)"
)
NUM_RE = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?![\w.])")
THRESHOLD_WORDS = {"threshold", "limit", "min", "max", "minimum", "maximum", "tolerance",
                   "timeout", "delta", "epsilon", "atol", "rtol", "budget"}
COVERAGE_RE = re.compile(
    r"coverageThreshold|fail[_-]under|cov-fail-under|\b(branches|functions|lines|statements)\b\s*['\"]?\s*[:=]\s*\d")
DESELECT_RE = re.compile(
    r"testPathIgnorePatterns|modulePathIgnorePatterns|testIgnore|(^|\s)(--deselect(?![\w-])|--ignore(?![\w-])|--ignore-glob(?![\w-])|-k(?=[\s=\"']|$))")
TEST_SCRIPT_RE = re.compile(r"\"(test|pretest|posttest|test:[\w:-]+)\"\s*:")


class TamperError(Exception):
    """An error whose message names the fix (X2)."""


def git(repo, *args, check=True):
    proc = subprocess.run(["git", *GIT_SAFE_CONFIG, *args], cwd=repo, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise TamperError("git %s failed (%s); check that the refs exist (git rev-parse <ref>) and run from inside the repo"
                          % (" ".join(args[:2]), proc.stderr.strip()))
    return proc.stdout


def is_test_path(path):
    return any(r.search(path) for r in TEST_PATH_RES)


# --- diff parsing ------------------------------------------------------------

def _unquote(tok):
    """Decode a git C-style quoted path body (escapes, octal bytes)."""
    esc = {"n": 10, "t": 9, "r": 13, "a": 7, "b": 8, "f": 12, "v": 11, '"': 34, "\\": 92}
    out, i = bytearray(), 0
    while i < len(tok):
        c = tok[i]
        if c == "\\" and i + 1 < len(tok):
            m = re.match(r"[0-7]{3}", tok[i + 1:i + 4])
            if m:
                out.append(int(m.group(0), 8))
                i += 4
                continue
            out.append(esc.get(tok[i + 1], ord(tok[i + 1])))
            i += 2
            continue
        out += c.encode("utf-8")
        i += 1
    return out.decode("utf-8", errors="replace")


def parse_diff(text):
    """Return [{path, status, hunks:[(removed, added, old_start)]}] from `git diff -U0 --no-renames`."""
    files, cur, hunk = [], None, None
    for line in text.split("\n"):
        if line.startswith("diff --git "):
            q = re.match(r'diff --git "a/(.+)" "b/(.+)"$', line)
            m = re.match(r"diff --git a/(.+) b/\1$", line)
            path = _unquote(q.group(2)) if q else (m.group(1) if m else None)
            cur = {"path": path, "status": "M", "hunks": []}
            files.append(cur)
            hunk = None
        elif cur is None:
            continue
        elif hunk is None and line.startswith("Binary files "):
            cur["binary"] = True
        elif hunk is None and line.startswith("new file mode"):
            cur["status"] = "A"
        elif hunk is None and line.startswith("deleted file mode"):
            cur["status"] = "D"
        elif hunk is None and cur["path"] is None and line.startswith("+++ b/"):
            cur["path"] = line[6:]
        elif hunk is None and cur["path"] is None and line.startswith("--- a/"):
            cur["path"] = line[6:]
        elif line.startswith("@@"):
            m = re.match(r"@@ -(\d+)", line)
            hunk = ([], [], int(m.group(1)) if m else 0)
            cur["hunks"].append(hunk)
        elif hunk is not None and line.startswith("-"):
            hunk[0].append(line[1:])
        elif hunk is not None and line.startswith("+"):
            hunk[1].append(line[1:])
    return [f for f in files if f["path"]]


def _skeleton(line):
    return NUM_RE.sub("#", re.sub(r"\s+", "", line))


def _numbers(line):
    return [float(n) for n in NUM_RE.findall(line)]


def _loosened(old, new):
    """True when two assertion lines differ only in numbers and the bound got looser."""
    if _skeleton(old) != _skeleton(new):
        return False
    a, b = _numbers(old), _numbers(new)
    if len(a) != len(b) or a == b:
        return False
    if _threshold_assign(old) and not re.search(r"[<>]|assert|expect", old):
        name = re.match(r"\s*(?:export\s+)?(?:(?:const|let|var)\s+)?([A-Za-z_]\w*)", old).group(1)
        if re.search(r"(^|_)(min|minimum)(_|$)|Min(imum)?", name, re.I):
            return any(y < x for x, y in zip(a, b))
        return any(y > x for x, y in zip(a, b))
    if re.search(r">=?|assertGreater|toBeGreaterThan", old):
        return any(y < x for x, y in zip(a, b))
    if re.search(r"<=?|assertLess|toBeLessThan|delta|atol|rtol|tolerance|timeout|threshold", old, re.I):
        return any(y > x for x, y in zip(a, b))
    return False


def _threshold_assign(line):
    m = re.match(r"\s*(?:export\s+)?(?:(?:const|let|var)\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*[:=](?!=)", line)
    if not m:
        return False
    words = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", m.group(1).replace("_", " ").replace("-", " "))
    return any(w.lower() in THRESHOLD_WORDS for w in words)


def def_name(line):
    """The identity of a test definition line: a Python/Go name or a JS title; None if unknown."""
    m = re.search(r"\b(?:def|class|func)\s+(\w+)", line)
    if m:
        return m.group(1)
    m = re.search(r"\(\s*(['\"`])(.*?)\1", line)
    return m.group(2) if m else None


def def_counts(text):
    counts = {}
    for line in text.split("\n"):
        if TESTDEF_RE.search(line):
            name = def_name(line)
            if name is not None:
                counts[name] = counts.get(name, 0) + 1
    return counts


def body_line_numbers(lines, start):
    """1-based numbers of a test's lines: from its definition (line `start`) to the next test
    definition or the first line indented no deeper, whichever comes first."""
    def indent(line):
        return len(line) - len(line.lstrip())
    end = start
    while end < len(lines) and not TESTDEF_RE.search(lines[end]) \
            and (not lines[end].strip() or indent(lines[end]) > indent(lines[start - 1])):
        end += 1
    return range(start, end + 1)


def data_line_numbers(text):
    """1-based numbers of lines inside parametrize/each tables or UPPER_CASE constants."""
    lines, marked, i = text.split("\n"), set(), 0
    while i < len(lines):
        if DATA_START_RE.search(lines[i]):
            depth, j = 0, i
            while j < len(lines):
                depth += sum(lines[j].count(c) for c in "([{") - sum(lines[j].count(c) for c in ")]}")
                marked.add(j + 1)
                if depth <= 0:
                    break
                j += 1
            i = j + 1
        else:
            i += 1
    return marked


# --- plan acceptance commands ------------------------------------------------

def acceptance_commands(text):
    """{task heading: [command lines]} for fenced blocks after an Acceptance marker."""
    out, task, state = {}, None, 0
    for line in text.split("\n"):
        m = re.match(r"##\s+(Task\s+\d+)\b", line)
        if m:
            task, state = m.group(1), 0
            out.setdefault(task, [])
            continue
        if task is None:
            continue
        if re.search(r"\*\*Acceptance:?\*\*", line):
            state = 1
        elif state == 1 and line.strip().startswith("```"):
            state = 2
        elif state == 2:
            if line.strip().startswith("```"):
                state = 0
            elif line.strip():
                out[task].append(line.strip())
    return out


# --- scan --------------------------------------------------------------------

def load_amendments(run_id, cwd=None):
    """Recorded plan.amend / spec.change events of a run, as a list of dicts.

    Unreadable lines are skipped with a warning on stderr (X2): an amendment
    on such a line is lost, so its edits are flagged."""
    import temper_record
    try:
        path = temper_record.live_path(run_id, cwd)
    except temper_record.RecordError as exc:
        raise TamperError(str(exc))
    if not os.path.isfile(path):
        raise TamperError("no live log for run %s at %s; pass the id of a run that has not ended "
                          "(`temper_record.py list --stopped` lists them)" % (run_id, path))
    events, bad = [], 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                bad += 1
                continue
            if not isinstance(ev, dict):
                bad += 1
            elif ev.get("ev") in ("plan.amend", "spec.change"):
                events.append(ev)
    if bad:
        sys.stderr.write("temper_tamper: warning: %d unreadable line(s) skipped in %s; amendments on them are "
                         "ignored, so their edits are flagged. The file is damaged: restore it from a backup, "
                         "or re-record the amendments with `temper_record.py append`\n" % (bad, path))
    return events


def _toml_docs_root(text):
    """docs_root from temper.toml text, or None when it is not set or unreadable."""
    try:
        import tomllib
        try:
            value = tomllib.loads(text).get("docs_root")
        except (tomllib.TOMLDecodeError, ValueError):
            value = None
    except ImportError:  # Python < 3.11: read the one key by hand
        m = re.search(r'(?m)^\s*docs_root\s*=\s*(?:"([^"\\]*)"|\'([^\']*)\')\s*(?:#.*)?$', text)
        value = (m.group(1) if m.group(1) is not None else m.group(2)) if m else None
    if not isinstance(value, str):
        return None
    value = value.strip().strip("/")
    return value or None


def docs_root_at(repo, ref):
    """docs_root as temper.toml set it at `ref`; DEFAULT_DOCS_ROOT when unset."""
    text = git(repo, "show", "%s:temper.toml" % ref, check=False)
    return _toml_docs_root(text) or DEFAULT_DOCS_ROOT


def blob_at(repo, ref, path):
    """The blob sha of path at ref, or NULL_BLOB when it does not exist there."""
    out = git(repo, "rev-parse", "--verify", "--quiet", "%s:%s" % (ref, path), check=False).strip()
    return out or NULL_BLOB


def config_flags(removed, added, path="package.json"):
    """[(kind, detail)] for a test-runner config file's changed lines."""
    out = []
    is_pkg = os.path.basename(path) == "package.json"
    for old in removed:
        if COVERAGE_RE.search(old) and old not in added:
            pair = next((n for n in added if _skeleton(n) == _skeleton(old)), None)
            if pair is None or any(y < x for x, y in zip(_numbers(old), _numbers(pair))):
                out.append(("loosened-threshold", "coverage threshold lowered or removed: " + old.strip()[:50]))
    for line in added:
        if DESELECT_RE.search(line) and (not is_pkg or TEST_SCRIPT_RE.search(line)):
            out.append(("skipped-test", "tests deselected: " + line.strip()[:60]))
    if is_pkg and any(TEST_SCRIPT_RE.search(l) for l in removed):
        out.append(("skipped-test", "package.json test script changed or removed"))
    return out


def scan(repo, base, head="HEAD", approval=None, amendments=(), docs_root=None):
    """Scan merge-base(base, head)..head. Returns {"flags": [...], "spec_changes": [...]}.

    Each entry is {"kind", "path", "detail"}. `amendments` are plan.amend or
    spec.change events; they exempt only spec-edit and edited-acceptance flags
    on spec or plan paths (listed in spec_changes). An amendment that carries a
    `blob` (temper_record adds it) exempts only that version of the file: when
    the file at head is any other blob, the edit is flagged. `docs_root` defaults to temper.toml's docs_root at `approval` (else
    at the merge base), falling back to docs/temper.
    """
    mb = git(repo, "merge-base", base, head).strip()
    if docs_root is None:
        docs_root = docs_root_at(repo, approval or mb)
    spec_dir = docs_root.strip("/") + "/specs/"
    plans = plan_re(docs_root)
    amended = {}  # path -> blob of its latest amendment (None: recorded without one)
    for a in amendments:
        if a.get("path"):
            blob = a.get("blob")
            amended[a["path"]] = blob if isinstance(blob, str) and blob else amended.get(a["path"])
    flags, changes = [], []
    diff = parse_diff(git(repo, "diff", *DIFF_SAFE, "--text", "--no-renames", "-U0", mb, head))

    head_blobs = {}
    warned = set()

    def amendment_covers(path):
        if path not in amended:
            return False
        blob = amended[path]
        if blob is None:  # an amendment recorded without a blob covers the path (older temper)
            if path not in warned:
                warned.add(path)
                sys.stderr.write("temper_tamper: warning: amendment for %s has no blob; recorded by an older temper "
                                 "— re-record it with temper_record.py append\n" % path)
            return True
        if path not in head_blobs:
            head_blobs[path] = blob_at(repo, head, path)
        return head_blobs[path] == blob

    def add(kind, path, detail):
        if kind in ("spec-edit", "edited-acceptance") and (path.startswith(spec_dir) or plans.search(path)) \
                and path in amended:
            if amendment_covers(path):
                changes.append({"kind": kind, "path": path, "detail": detail})
            else:
                flags.append({"kind": kind, "path": path,
                              "detail": detail + "; edited again after its recorded amendment"})
        else:
            flags.append({"kind": kind, "path": path, "detail": detail})

    for f in diff:
        path, status = f["path"], f["status"]
        if is_test_path(path):
            if status == "D":
                add("deleted-test", path, "test file deleted")
            else:
                old_lines, data, head_defs, gone, deleted = [], set(), {}, {}, set()
                if status == "M":
                    old_text = git(repo, "show", "%s:%s" % (mb, path), check=False)
                    old_lines, data = old_text.split("\n"), data_line_numbers(old_text)
                    head_defs = def_counts(git(repo, "show", "%s:%s" % (head, path), check=False))
                    gone = {n: c - head_defs.get(n, 0) for n, c in def_counts(old_text).items()}
                for removed, added, old_start in f["hunks"]:
                    for line in added:
                        if SKIP_RE.search(line):
                            add("skipped-test", path, "skipped, disabled or focused: " + line.strip()[:60])
                    if status == "A":
                        continue
                    a_lines = [l for l in added if ASSERT_RE.search(l) or _threshold_assign(l)]
                    for number, old in enumerate(removed, old_start):
                        if old in added:
                            continue
                        if TESTDEF_RE.search(old):
                            name = def_name(old)
                            if gone.get(name, 0) > 0 if name is not None \
                                    else not any(TESTDEF_RE.search(l) for l in added):
                                gone[name] = gone.get(name, 0) - 1
                                if name is not None and name not in head_defs:  # else it may be the live one's body
                                    deleted.update(body_line_numbers(old_lines, number))
                                add("deleted-test", path, "test no longer defined: " + old.strip()[:60])
                        if number in deleted:
                            continue
                        if ASSERT_RE.search(old) or _threshold_assign(old):
                            pair = next((n for n in a_lines if _skeleton(n) == _skeleton(old)), None)
                            if pair and _loosened(old, pair):
                                add("loosened-threshold", path, "%s -> %s" % (old.strip()[:40], pair.strip()[:40]))
                            else:
                                add("edited-assertion", path, "changed or removed: " + old.strip()[:60])
                        elif number in data and old.strip():
                            add("edited-assertion", path, "expected data changed: " + old.strip()[:60])
        elif CONFIG_RE.search(path):
            if status == "D":
                add("skipped-test", path, "test runner config deleted")
            else:
                for removed, added, _ in f["hunks"]:
                    if status == "A":  # nothing to compare with: only deselection counts
                        kinds_ = [k for k in config_flags([], added, path)]
                    else:
                        kinds_ = config_flags(removed, added, path)
                    for kind, detail in kinds_:
                        add(kind, path, detail)
        if os.path.basename(path) == ".gitattributes":
            add("diff-hidden", path, ".gitattributes changed: it can hide diffs from review")
        if (is_test_path(path) or CONFIG_RE.search(path)) and status != "A" \
                and (f.get("binary") or (status == "M" and not f["hunks"])):
            add("diff-hidden", path, "changed with no readable diff (binary or attributes)")
        if plans.search(path):
            if status == "D":
                add("edited-acceptance", path, "plan file deleted")
            elif status == "M":
                old = acceptance_commands(git(repo, "show", "%s:%s" % (mb, path), check=False))
                new = acceptance_commands(git(repo, "show", "%s:%s" % (head, path), check=False))
                for task, cmds in old.items():
                    if task not in new:
                        add("edited-acceptance", path, "%s heading removed or renamed" % task)
                    elif new[task] != cmds:
                        add("edited-acceptance", path, "%s acceptance command changed" % task)

    if approval:
        spec_diff = git(repo, "diff", *DIFF_SAFE, "--no-renames", "--name-only", approval, head, "--", spec_dir)
        for path in filter(None, spec_diff.split("\n")):
            add("spec-edit", path, "spec text changed since approval %s" % approval[:12])
    return {"flags": flags, "spec_changes": changes}


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(prog="temper_tamper.py")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("scan")
    s.add_argument("--base", required=True)
    s.add_argument("--head", default="HEAD")
    s.add_argument("--approval")
    s.add_argument("--run")
    s.add_argument("--docs-root", help="docs root (default: docs_root in temper.toml at --approval, else docs/temper)")
    s.add_argument("--task", type=int)
    s.add_argument("--record", action="store_true", help="append a tamper event to --run when flags exist")
    args = p.parse_args(argv)
    if args.cmd != "scan":
        p.print_usage(sys.stderr)
        return 2
    try:
        amendments = load_amendments(args.run) if args.run else []
        result = scan(os.getcwd(), args.base, args.head, args.approval, amendments, args.docs_root)
        if args.record:
            if not args.run:
                raise TamperError("--record needs --run <run id>; add the run id from `temper_record.py list`")
            if result["flags"]:
                import temper_record
                kinds = sorted({f["kind"] for f in result["flags"]})
                event = {"ev": "tamper", "kind": ",".join(kinds)[:100],
                         "paths": sorted({f["path"] for f in result["flags"]})}
                if args.task:
                    event["task"] = args.task
                temper_record.append_event(args.run, event)
    except Exception as exc:  # every failure is reported with its message (X2)
        sys.stderr.write("temper_tamper: %s\n" % exc)
        return 2
    print(json.dumps(result, indent=2))
    return 1 if result["flags"] else 0


if __name__ == "__main__":
    sys.exit(main())
